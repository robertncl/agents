#!/usr/bin/env python3
"""Resolve dependency versions subject to a publication cooloff window.

The point: a package version published minutes ago has had no time to be
noticed, reported, or yanked. Most registry-level supply chain attacks are
caught within hours. Refusing to adopt anything younger than N hours (default
24) removes the window the attacker is counting on.

Subcommands
  pkg           newest version of a registry package that clears the cooloff
  action        newest release tag of a GitHub Action, resolved to a commit SHA
  scan-deps     every dependency and workflow `uses:` in a tree, as batch specs
  batch         resolve many specs concurrently (args, spec files, or stdin)
  check-age     is each exact name@version (a lockfile entry) past the window?
  pin-actions   rewrite workflow `uses:` lines from saved `batch` rows
  scan-actions  report every `uses:` in .github/workflows and its pin state

Every command exits non-zero if nothing clears the cooloff, so it is safe to
use in `set -e` scripts.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import email.utils
import http.client
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

UA = "cooloff-dependency-updater/1.0 (+https://github.com/robertncl/agents)"
DEFAULT_HOURS = 24
ECOSYSTEMS = ("npm", "pypi", "crates", "rubygems", "go", "maven", "nuget")

# Packages whose newest major clears the cooloff window fine but is known to
# break the toolchain that consumes it -- the registry has no way to signal
# that, so it has to be held here by hand. Keyed "ecosystem:name" -> highest
# major version still safe to propose. Remove the entry once the blocking
# tool ships support for the newer major.
VERSION_CEILING = {
    # A ceiling is a claim about a *toolchain*, not about a package. It only
    # holds where the thing that breaks is actually installed -- so each entry
    # names the packages whose presence makes it apply. A repo that uses
    # TypeScript without the Angular CLI or vue-tsc is not affected by the
    # Angular CLI's peer pin, and must not be pushed backwards on its account.
    "npm:typescript": {
        "max_major": 6,
        # @angular-devkit/build-angular (through at least 22.1.7) pins a
        # peerDependency of typescript ">=6.0 <6.1", and vue-tsc 3.3.11
        # (latest) throws ERR_PACKAGE_PATH_NOT_EXPORTED against TS7's
        # restructured ./lib/tsc export -- confirmed breaking angular#55 and
        # vue-demo#74 on 2026-09-04.
        # eslint-config-next depends on typescript-eslint, which pins its own
        # peerDependency of typescript ">=4.8.4 <6.1.0" -- so any Next.js repo
        # hits the same wall even with no Angular or Vue tooling at all.
        # Confirmed breaking nextjs's `npm run lint` (TypeError in
        # typescript-eslint's internal Cjs handling) on 2026-09-16, caught
        # only because the sweep still ran `npm run lint` after a build that
        # passed clean.
        "when_present": ["@angular-devkit/build-angular", "vue-tsc", "eslint-config-next"],
        "reason": "@angular-devkit/build-angular pins typescript >=6.0 <6.1; "
                  "vue-tsc 3.3.11 fails on TS7's restructured ./lib/tsc export; "
                  "typescript-eslint (via eslint-config-next) pins "
                  "typescript >=4.8.4 <6.1.0",
    },
    "npm:jasmine-core": {
        "max_major": 6,
        # zone.js's jasmine-patch breaks under jasmine-core 7 ("Cannot assign
        # to read only property 'describe'") -- confirmed breaking hrms#73 on
        # 2026-09-04.
        "when_present": ["zone.js"],
        "reason": "zone.js jasmine-patch breaks under jasmine-core 7 "
                  "(\"Cannot assign to read only property 'describe'\")",
    },
}


def ceiling_for(ecosystem, name, context_names=None):
    """The ceiling in force for one package, plus why it did or didn't apply.

    `context_names` is every package name resolved alongside this one -- the
    repo's actual dependency set. With no context (a bare `pkg` call) the
    ceiling is applied anyway: erring toward the conservative pin is safe,
    erring the other way reintroduces a known-broken upgrade.
    """
    entry = VERSION_CEILING.get(f"{ecosystem}:{name}")
    if not entry:
        return None
    triggers = entry.get("when_present") or []
    if not triggers:
        return {"max_major": entry["max_major"], "reason": entry.get("reason"),
                "applied": True, "context": "unconditional"}
    if context_names is None:
        return {"max_major": entry["max_major"], "reason": entry.get("reason"),
                "applied": True, "context": "assumed", "triggers": triggers}
    hit = sorted(set(triggers) & set(context_names))
    if hit:
        return {"max_major": entry["max_major"], "reason": entry.get("reason"),
                "applied": True, "context": "matched", "matched": hit,
                "triggers": triggers}
    return {"max_major": entry["max_major"], "reason": entry.get("reason"),
            "applied": False, "context": "not_present", "triggers": triggers}


# --------------------------------------------------------------------------
# version comparison
# --------------------------------------------------------------------------

_VERSION_RE = re.compile(
    r"^[vV]?(\d+(?:\.\d+)*)(?:[-._]?([0-9A-Za-z][0-9A-Za-z.\-]*))?(?:\+[0-9A-Za-z.\-]+)?$"
)
_PRERELEASE_WORDS = ("alpha", "beta", "rc", "dev", "pre", "canary", "next", "nightly", "snapshot")
# PEP 440 spells prereleases as bare letters -- 2.14.0a1, 2.0.0b2, 1.5c3 -- which
# no keyword above would catch. Without this, an alpha reads as stable and
# slips into a sweep that was supposed to exclude prereleases.
# Maven spells milestones and candidate releases `-M2` / `-CR1`
# (spring-boot 4.2.0-M2, junit 5.13.0-M3); without them a milestone read as
# the newest stable release.
_PRERELEASE_RE = re.compile(r"^[._-]?(?:a|b|c|rc|cr|m|alpha|beta|pre|preview|dev|milestone)[._-]?\d*$", re.I)


def parse_version(raw: str):
    """Return (release_tuple, is_stable, prerelease_key) or None if unparseable."""
    m = _VERSION_RE.match(raw.strip())
    if not m:
        return None
    release = tuple(int(p) for p in m.group(1).split("."))
    suffix = m.group(2)
    if suffix is None:
        return (release, 1, ())
    low = suffix.lower()
    # A trailing suffix is only a prerelease if it looks like one. Things like
    # `1.0.0.Final` or `2.0.0-RELEASE` are stable despite having a suffix.
    if any(w in low for w in _PRERELEASE_WORDS) or _PRERELEASE_RE.match(low):
        return (release, 0, _suffix_key(suffix))
    return (release, 1, _suffix_key(suffix))


def _suffix_key(suffix: str):
    parts = re.split(r"[.\-_]", suffix)
    key = []
    for p in parts:
        if p.isdigit():
            key.append((1, int(p), ""))
        else:
            key.append((0, 0, p.lower()))
    return tuple(key)


def sort_key(raw: str):
    parsed = parse_version(raw)
    if parsed is None:
        return ((-1,), 0, ())
    # Pad release tuples so 1.2 and 1.2.0 compare equal-ish and 1.10 > 1.9.
    release, stable, pre = parsed
    padded = release + (0,) * (6 - len(release)) if len(release) < 6 else release
    return (padded, stable, pre)


_RANGE_OPS_RE = re.compile(r"^[\s^~><=!]+")


def strip_range_ops(raw: str):
    """Drop a leading range operator (^1.2.3, >=1.2.3) from a pin."""
    return _RANGE_OPS_RE.sub("", raw.strip()) if raw else raw


def same_version(a, b) -> bool:
    """Version equality across ecosystems that spell the same version differently.

    Go pins carry a `v` prefix and so do the versions the proxy returns, npm
    pins carry range operators and its registry versions do not. Comparing the
    raw strings made every Go module look permanently out of date. parse_version
    already treats `v5.3.2` and `5.3.2` alike, so compare through it.
    """
    if a is None or b is None:
        return False
    ca, cb = strip_range_ops(a), strip_range_ops(b)
    if parse_version(ca) is None or parse_version(cb) is None:
        return ca == cb
    return sort_key(ca) == sort_key(cb)


def major_of(raw: str):
    parsed = parse_version(raw)
    return parsed[0][0] if parsed else None


def is_stable(raw: str) -> bool:
    parsed = parse_version(raw)
    return bool(parsed and parsed[1] == 1)


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def now() -> datetime:
    return datetime.now(timezone.utc)


def parse_ts(value: str) -> datetime | None:
    if not value:
        return None
    v = value.strip().replace("Z", "+00:00")
    # Trim fractional seconds beyond microseconds, which fromisoformat rejects.
    v = re.sub(r"(\.\d{6})\d+", r"\1", v)
    try:
        dt = datetime.fromisoformat(v)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def age_hours(dt: datetime) -> float:
    return (now() - dt).total_seconds() / 3600.0


# A single batch run routinely asks for the same registry document more than
# once -- the same package pinned in two manifests, or the same action used in
# five workflows. Caching by URL keeps that to one request. Entries are held
# for the life of the process only, so nothing goes stale across runs.
_CACHE: dict[str, object] = {}
_CACHE_LOCK = threading.Lock()


def _cached(url: str, produce):
    with _CACHE_LOCK:
        if url in _CACHE:
            hit = _CACHE[url]
            if isinstance(hit, Exception):
                raise hit
            return hit
    try:
        value = produce()
    except (urllib.error.URLError, RuntimeError) as e:
        # Cache the failure too: re-requesting a 404'd package once per
        # manifest that mentions it is pure latency.
        with _CACHE_LOCK:
            _CACHE[url] = e
        raise
    with _CACHE_LOCK:
        _CACHE[url] = value
    return value


# A dropped connection or a truncated body is not an answer. nextjs's sweep
# lost eslint-config-next to `IncompleteRead` on a 7 MB packument and had to
# re-query it by hand; one retry absorbs that. A 4xx is an answer -- never
# retried.
_TRANSIENT = (TimeoutError, ConnectionError, http.client.IncompleteRead,
              http.client.RemoteDisconnected)


def _read(req, timeout: float = 30, attempts: int = 2) -> bytes:
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            if (e.code < 500 and e.code != 429) or attempt == attempts:
                raise
        except (urllib.error.URLError, *_TRANSIENT):
            if attempt == attempts:
                raise
        time.sleep(1.5 * attempt)


def fetch_json(url: str, accept: str = "application/json", timeout: float = 30,
               attempts: int = 2):
    def go():
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": accept})
        return json.loads(_read(req, timeout, attempts).decode("utf-8"))

    return _cached(url, go)


def fetch_text(url: str) -> str:
    def go():
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        return _read(req).decode("utf-8")

    return _cached("text:" + url, go)


class ResolveError(Exception):
    """A single spec could not be resolved. Fatal for `pkg`/`action`, but only
    one row of the report for `batch`."""

    def __init__(self, msg, held_back=None):
        super().__init__(msg)
        self.held_back = held_back or []


def die(msg: str, code: int = 1):
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(code)


# --------------------------------------------------------------------------
# registry adapters -> list of (version, published_datetime)
# --------------------------------------------------------------------------


def npm_cap_at_latest(candidates, dist_tags):
    """Drop versions newer than the `latest` dist-tag.

    A version number alone does not say whether npm considers it released.
    Expo publishes the next SDK's modules as plain `58.0.7` under the `next`
    tag while `latest` still points at 57.x, so a stable-looking number is
    really a preview. Picking it put pokedev on SDK 58 modules against an
    SDK 57 `expo`. `latest` is what `npm install <pkg>` installs, so nothing
    above it counts as released. A `latest` tag we cannot parse, or one
    that is itself a prerelease, caps nothing.
    """
    latest = (dist_tags or {}).get("latest")
    if not latest or parse_version(latest) is None or not is_stable(latest):
        return candidates
    cap = sort_key(latest)
    return [(v, ts) for v, ts in candidates
            if parse_version(v) is None or sort_key(v) <= cap]


def versions_npm(name: str, allow_prerelease: bool = False):
    url = f"https://registry.npmjs.org/{urllib.parse.quote(name, safe='@')}"
    data = fetch_json(url)
    times = data.get("time", {})
    versions_meta = data.get("versions") or {}
    # A package can carry a blanket deprecation notice on every version (e.g.
    # a soft "use the new package name" migration notice) rather than a
    # per-version "this release is broken" warning. Filtering those out
    # entirely would silently steer resolution toward a stale, older release
    # instead of the actual latest -- a downgrade, not a safety measure. Only
    # treat `deprecated` as exclusionary when it's marking specific versions
    # as bad against a backdrop of non-deprecated ones.
    all_deprecated = bool(versions_meta) and all(
        isinstance(meta, dict) and meta.get("deprecated") for meta in versions_meta.values()
    )
    # A narrower version of the same trap: a maintainer can also deprecate a
    # package wholesale starting at its current major ("use @angular/build
    # instead") without retroactively flagging older majors. That leaves the
    # newest major all-deprecated while history isn't, so the check above
    # never fires -- and per-version filtering then walks straight past the
    # deprecation boundary into a stale, no-longer-maintained major. Extend
    # the same escape hatch to "every version of the newest major present".
    stable_majors = [major_of(v) for v in versions_meta if parse_version(v) is not None and is_stable(v)]
    newest_major = max(stable_majors) if stable_majors else None
    newest_major_all_deprecated = newest_major is not None and all(
        isinstance(meta, dict) and meta.get("deprecated")
        for ver, meta in versions_meta.items()
        if major_of(ver) == newest_major and is_stable(ver)
    )
    out = []
    for ver, meta in versions_meta.items():
        deprecated = isinstance(meta, dict) and meta.get("deprecated")
        protected = all_deprecated or (newest_major_all_deprecated and major_of(ver) == newest_major)
        if deprecated and not protected:
            continue
        ts = parse_ts(times.get(ver, ""))
        if ts:
            out.append((ver, ts))
    if not allow_prerelease:
        out = npm_cap_at_latest(out, data.get("dist-tags"))
    return out


def versions_pypi(name: str):
    data = fetch_json(f"https://pypi.org/pypi/{urllib.parse.quote(name)}/json")
    out = []
    for ver, files in (data.get("releases") or {}).items():
        stamps = [parse_ts(f.get("upload_time_iso_8601", "")) for f in files or []]
        stamps = [s for s in stamps if s]
        if not stamps:
            continue
        if all(f.get("yanked") for f in files):
            continue
        out.append((ver, min(stamps)))
    return out


def versions_crates(name: str):
    data = fetch_json(f"https://crates.io/api/v1/crates/{urllib.parse.quote(name)}/versions")
    out = []
    for v in data.get("versions") or []:
        if v.get("yanked"):
            continue
        ts = parse_ts(v.get("created_at", ""))
        if ts:
            out.append((v["num"], ts))
    return out


def versions_rubygems(name: str):
    data = fetch_json(f"https://rubygems.org/api/v1/versions/{urllib.parse.quote(name)}.json")
    out = []
    for v in data:
        ts = parse_ts(v.get("created_at", ""))
        if ts:
            out.append((v["number"], ts))
    return out


def _go_escape(path: str) -> str:
    return re.sub(r"([A-Z])", lambda m: "!" + m.group(1).lower(), path)


def versions_go(name: str, probe: int = 20):
    base = f"https://proxy.golang.org/{_go_escape(name)}"
    listing = fetch_text(f"{base}/@v/list")
    listed = [v for v in (l.strip() for l in listing.splitlines()) if v]
    # The proxy has no bulk date endpoint -- one request per version. Only the
    # newest handful can ever win selection, so sort first and probe the top
    # slice instead of walking the entire release history.
    listed = [v for v in listed if parse_version(v) is not None]
    listed.sort(key=sort_key, reverse=True)
    out = []
    for ver in listed[:probe]:
        try:
            info = fetch_json(f"{base}/@v/{_go_escape(ver)}.info")
        except urllib.error.HTTPError:
            continue
        ts = parse_ts(info.get("Time", ""))
        if ts:
            out.append((ver, ts))
    return out


def versions_maven(name: str, probe: int = 15):
    """Versions maven-metadata.xml lists, dated by the search index or the POM.

    The repository's maven-metadata.xml is what Maven itself resolves against,
    so it decides which versions exist. search.maven.org only supplies dates
    cheaply, and its index lags by months: on 2026-10-14 it topped out at
    spotless-maven-plugin 2.44.5 and sofaboot-dependencies 4.4.1 while 3.10.4
    and 4.6.0 were live. Trusting it whenever it answered made payment's
    current pins read as `ahead` -- and whether a run saw the truth at all
    depended on the search call timing out. Versions the index is missing
    are dated from their POM's Last-Modified, newest first.
    """
    if ":" not in name:
        die("maven packages must be given as group:artifact")
    group, artifact = name.split(":", 1)
    dated = _maven_index_dates(group, artifact)
    # No fallback to the index alone if this fails: a row that errors is
    # honest, a stale index answer is the `ahead` this replaced.
    listed = _maven_metadata_versions(group, artifact)
    missing = sorted((v for v in listed if v not in dated), key=sort_key, reverse=True)
    # Stable releases first, so a run of fresh milestones cannot use up the
    # budget. Then the newest few on every other major line: with the index
    # down, a --same-major lookup on an old line (a Dependabot floor on 2.x
    # while 3.x ships) would otherwise find nothing dated at all.
    stable = [v for v in missing if is_stable(v)]
    picks = stable[:probe]
    covered = {major_of(v) for v in picks}
    older = {}
    for v in stable[probe:]:
        if major_of(v) not in covered and len(older.setdefault(major_of(v), [])) < 3:
            older[major_of(v)].append(v)
    picks += [v for line in older.values() for v in line]
    picks += [v for v in missing if not is_stable(v)][:5]
    for v in picks:
        ts = _maven_pom_date(group, artifact, v)
        if ts:
            dated[v] = ts
    return list(dated.items())


def _maven_index_dates(group, artifact):
    q = urllib.parse.quote(f'g:"{group}" AND a:"{artifact}"')
    out = {}
    try:
        # Short and single-shot: the index only fills in dates, and
        # versions_maven's POM probe covers anything it cannot answer.
        data = fetch_json(
            f"https://search.maven.org/solrsearch/select?q={q}&core=gav&rows=200&wt=json",
            timeout=15, attempts=1,
        )
    except (urllib.error.URLError, ValueError, *_TRANSIENT):
        return out
    for doc in (data or {}).get("response", {}).get("docs") or []:
        ts = doc.get("timestamp")
        if ts and doc.get("v"):
            out[doc["v"]] = datetime.fromtimestamp(ts / 1000, tz=timezone.utc)
    return out


def _maven_base(group, artifact):
    return f"https://repo1.maven.org/maven2/{group.replace('.', '/')}/{artifact}"


def _maven_metadata_versions(group, artifact):
    xml = fetch_text(f"{_maven_base(group, artifact)}/maven-metadata.xml")
    return [v for v in re.findall(r"<version>([^<]+)</version>", xml)
            if parse_version(v) is not None]


def _maven_pom_date(group, artifact, version):
    base = _maven_base(group, artifact)
    req = urllib.request.Request(f"{base}/{version}/{artifact}-{version}.pom", method="HEAD",
                                 headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            lm = resp.headers.get("Last-Modified")
    except (urllib.error.URLError, *_TRANSIENT):
        return None
    return email.utils.parsedate_to_datetime(lm).astimezone(timezone.utc) if lm else None


def versions_nuget(name: str):
    lower = urllib.parse.quote(name.lower())
    data = fetch_json(f"https://api.nuget.org/v3/registration5-semver1/{lower}/index.json")
    out = []
    for page in data.get("items") or []:
        items = page.get("items")
        if items is None:
            items = (fetch_json(page["@id"]) or {}).get("items") or []
        for it in items:
            entry = it.get("catalogEntry") or {}
            ver = entry.get("version")
            ts = parse_ts(entry.get("published", ""))
            # NuGet marks unlisted packages with the year 1900.
            if ver and ts and ts.year > 1900:
                out.append((ver, ts))
    return out


FETCHERS = {
    "npm": versions_npm,
    "pypi": versions_pypi,
    "crates": versions_crates,
    "rubygems": versions_rubygems,
    "go": versions_go,
    "maven": versions_maven,
    "nuget": versions_nuget,
}



# --------------------------------------------------------------------------
# npm semver ranges (enough of the grammar to police peer constraints)
# --------------------------------------------------------------------------

# We only need to answer one question: does the version we are about to write
# satisfy a peer range some *other* package already declares? A wrong "no"
# would hold back a legitimate upgrade, so every unparseable range is treated
# as satisfied and reported rather than enforced.

_CMP_RE = re.compile(r"^(>=|<=|>|<|=|\^|~)?\s*v?(.+)$")


def _release(raw: str):
    parsed = parse_version(raw)
    return parsed[0] if parsed else None


def _pad(rel, n=3):
    return tuple(rel) + (0,) * (n - len(rel)) if len(rel) < n else tuple(rel)


def _upper_bound(op: str, rel):
    """Exclusive upper bound implied by ^ and ~."""
    rel = _pad(rel)
    if op == "^":
        # ^0.2.3 := >=0.2.3 <0.3.0; ^0.0.3 := >=0.0.3 <0.0.4; else next major.
        if rel[0] != 0:
            return (rel[0] + 1, 0, 0)
        if rel[1] != 0:
            return (0, rel[1] + 1, 0)
        return (0, 0, rel[2] + 1)
    # ~1.2.3 := >=1.2.3 <1.3.0; ~1.2 := >=1.2.0 <1.3.0; ~1 := >=1.0.0 <2.0.0
    return (rel[0], rel[1] + 1, 0)


def _satisfies_simple(ver_rel, clause: str):
    clause = clause.strip()
    if clause in ("", "*", "x", "X", "latest"):
        return True
    m = _CMP_RE.match(clause)
    if not m:
        return None
    op, raw = m.group(1) or "=", m.group(2).strip()
    if raw in ("*", "x", "X"):
        return True
    # A wildcard inside the version (1.2.x) is a range on the fixed prefix.
    if re.search(r"[xX*]", raw):
        prefix = [p for p in re.split(r"\.", raw) if not re.match(r"^[xX*]$", p)]
        try:
            fixed = tuple(int(p) for p in prefix)
        except ValueError:
            return None
        return _pad(ver_rel)[: len(fixed)] == fixed
    rel = _release(raw)
    if rel is None:
        return None
    a, b = _pad(ver_rel), _pad(rel)
    if op in ("^", "~"):
        return b <= a < _upper_bound(op, rel)
    if op == "=":
        return a == b
    if op == ">=":
        return a >= b
    if op == ">":
        return a > b
    if op == "<=":
        return a <= b
    if op == "<":
        return a < b
    return None


def npm_range_satisfies(version: str, spec: str):
    """True / False / None (range not understood -- caller must not enforce)."""
    ver_rel = _release(version)
    if ver_rel is None or spec is None:
        return None
    spec = spec.strip()
    if spec.startswith(("workspace:", "npm:", "file:", "link:", "git", "http")):
        return None
    unknown = False
    for alt in spec.split("||"):
        alt = alt.strip()
        if " - " in alt:  # hyphen range: 1.2.3 - 2.3.4
            lo, _, hi = alt.partition(" - ")
            lo_r, hi_r = _release(lo.strip()), _release(hi.strip())
            if lo_r is None or hi_r is None:
                unknown = True
                continue
            if _pad(lo_r) <= _pad(ver_rel) <= _pad(hi_r):
                return True
            continue
        results = [_satisfies_simple(ver_rel, c) for c in alt.split() if c.strip()]
        if not results:
            return True
        if None in results:
            unknown = True
            continue
        if all(results):
            return True
    return None if unknown else False


def npm_peer_deps(name: str, version: str):
    """peerDependencies declared by one published npm version."""
    url = f"https://registry.npmjs.org/{urllib.parse.quote(name, safe='@')}"
    data = fetch_json(url)
    meta = (data.get("versions") or {}).get(version) or {}
    peers = meta.get("peerDependencies") or {}
    optional = ((meta.get("peerDependenciesMeta") or {}))
    return {
        k: v for k, v in peers.items()
        if not (isinstance(optional.get(k), dict) and optional[k].get("optional"))
    }

# --------------------------------------------------------------------------
# selection
# --------------------------------------------------------------------------


def select(candidates, hours, allow_prerelease, same_major_as=None, max_major=None):
    """Newest candidate clearing the cooloff. Returns (chosen, skipped, considered)."""
    considered = []
    for ver, ts in candidates:
        if parse_version(ver) is None:
            continue
        if not allow_prerelease and not is_stable(ver):
            continue
        if same_major_as is not None and major_of(ver) != same_major_as:
            continue
        if max_major is not None and (major_of(ver) or 0) > max_major:
            continue
        considered.append((ver, ts))
    considered.sort(key=lambda p: sort_key(p[0]), reverse=True)

    skipped = []
    for ver, ts in considered:
        age = age_hours(ts)
        if age < hours:
            skipped.append({"version": ver, "published": ts.isoformat(),
                            "age_hours": round(age, 2), "hours_short": round(hours - age, 2)})
            continue
        return (
            {"version": ver, "published": ts.isoformat(), "age_hours": round(age, 2)},
            skipped,
            considered,
        )
    return (None, skipped, considered)


# --------------------------------------------------------------------------
# github actions
# --------------------------------------------------------------------------


_GH_TRANSIENT = re.compile(r"error connecting|timed? ?out|HTTP 5\d\d|connection reset", re.I)


def gh_api(path: str, paginate: bool = False):
    def go():
        cmd = ["gh", "api", path]
        if paginate:
            cmd.insert(2, "--paginate")
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0 and _GH_TRANSIENT.search(proc.stderr):
            time.sleep(1.5)  # a dropped connection or a 504 is not an answer
            proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip() or f"gh api {path} failed")
        text = proc.stdout.strip()
        if not text:
            return None
        # --paginate concatenates JSON arrays; stitch them back together.
        if paginate and "][" in text:
            text = text.replace("][", ",")
        return json.loads(text)

    # Repos repeat across workflows; the tag/release listing is the expensive
    # call, so cache it rather than re-shelling out to `gh` for every `uses:`.
    return _cached(f"gh:{'paginate:' if paginate else ''}{path}", go)


def action_tag_dates(repo: str):
    """Map tag -> most conservative (latest) known publication timestamp."""
    dates: dict[str, datetime] = {}

    try:
        releases = gh_api(f"repos/{repo}/releases?per_page=100", paginate=True) or []
    except RuntimeError:
        releases = []
    for rel in releases:
        if rel.get("draft"):
            continue
        ts = parse_ts(rel.get("published_at") or rel.get("created_at") or "")
        tag = rel.get("tag_name")
        if tag and ts:
            dates[tag] = ts

    tags = gh_api(f"repos/{repo}/tags?per_page=100", paginate=True) or []
    return dates, [t["name"] for t in tags]


def resolve_commit(repo: str, tag: str):
    """Return (sha, conservative_date) for a tag, dereferencing annotated tags."""
    commit = gh_api(f"repos/{repo}/commits/{urllib.parse.quote(tag)}")
    sha = commit["sha"]
    committed = parse_ts(commit["commit"]["committer"]["date"]) or now()

    dates = [committed]
    # An annotated tag carries its own creation date, which is the moment the
    # release actually became reachable. A tag can point at an old commit, so
    # take the latest signal, never the earliest.
    try:
        ref = gh_api(f"repos/{repo}/git/ref/tags/{urllib.parse.quote(tag)}")
        obj = (ref or {}).get("object") or {}
        if obj.get("type") == "tag":
            tag_obj = gh_api(f"repos/{repo}/git/tags/{obj['sha']}")
            ts = parse_ts(((tag_obj or {}).get("tagger") or {}).get("date", ""))
            if ts:
                dates.append(ts)
    except RuntimeError:
        pass
    return sha, max(dates)


def resolve_action(ref, hours, allow_prerelease=False, same_major_only=False, max_probe=10):
    repo, _, current = ref.partition("@")
    parts = repo.strip("/").split("/")
    if len(parts) < 2:
        raise ResolveError("action must be given as owner/repo[/subdir][@ref]")
    repo = "/".join(parts[:2])

    release_dates, tags = action_tag_dates(repo)
    same_major = major_of(current) if same_major_only and current else None

    usable = []
    for t in tags:
        if parse_version(t) is None:
            continue
        if not allow_prerelease and not is_stable(t):
            continue
        if same_major is not None and major_of(t) != same_major:
            continue
        # Skip floating major/minor aliases (v4, v4.2) when a full version
        # exists -- they move, which defeats the point of pinning to a SHA.
        usable.append(t)
    if not usable:
        raise ResolveError(f"no usable version tags found for {repo}")

    specific = [t for t in usable if len(parse_version(t)[0]) >= 3]
    usable = specific or usable
    usable.sort(key=sort_key, reverse=True)

    skipped = []
    for tag in usable[:max_probe]:
        sha, tag_date = resolve_commit(repo, tag)
        published = max([tag_date] + ([release_dates[tag]] if tag in release_dates else []))
        age = age_hours(published)
        if age < hours:
            skipped.append({"tag": tag, "version": tag, "published": published.isoformat(),
                            "age_hours": round(age, 2), "hours_short": round(hours - age, 2)})
            continue
        return {
            "kind": "action",
            "repo": repo,
            "current": current or None,
            "tag": tag,
            "sha": sha,
            "published": published.isoformat(),
            "age_hours": round(age, 2),
            "cooloff_hours": hours,
            "uses": f"{ref.split('@')[0]}@{sha} # {tag}",
            # `current` is a tag (either the unpinned ref, or the tag comment
            # scan-deps recovers for an already-pinned action) -- compare it
            # against the resolved tag, not the resolved SHA, or an
            # already-current pin always looks "changed".
            "changed": current != tag,
            "skipped_too_new": skipped,
        }
    raise ResolveError(
        f"no release of {repo} is older than {hours}h "
        f"(checked {len(usable[:max_probe])} tags, newest held back: "
        f"{', '.join(s['tag'] for s in skipped) or 'none'})",
        held_back=skipped,
    )


def cmd_action(args):
    try:
        result = resolve_action(
            args.ref, args.hours, args.allow_prerelease, args.same_major, args.max_probe
        )
    except ResolveError as e:
        die(str(e))
    emit(result, args.json, lambda r: r["uses"])


# --------------------------------------------------------------------------
# workflow scanning
# --------------------------------------------------------------------------

_USES_RE = re.compile(r"^\s*(?:-\s*)?uses:\s*['\"]?([^'\"#\s]+)['\"]?\s*(#.*)?$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def collect_uses(root: str):
    wf_dir = os.path.join(root, ".github", "workflows")
    targets = []
    for base in (wf_dir, os.path.join(root, ".github", "actions")):
        for dirpath, _, files in os.walk(base):
            for f in files:
                if f.endswith((".yml", ".yaml")):
                    targets.append(os.path.join(dirpath, f))

    findings = []
    for path in sorted(targets):
        with open(path, encoding="utf-8", errors="replace") as fh:
            for lineno, line in enumerate(fh, 1):
                m = _USES_RE.match(line.rstrip("\n"))
                if not m:
                    continue
                uses = m.group(1)
                if uses.startswith(("./", "docker://")):
                    continue
                _, _, ref = uses.partition("@")
                findings.append(
                    {
                        "file": os.path.relpath(path, root),
                        "line": lineno,
                        "uses": uses,
                        "ref": ref or None,
                        "pinned": bool(ref and _SHA_RE.match(ref)),
                        "comment": (m.group(2) or "").lstrip("# ").strip() or None,
                    }
                )
    return findings


def cmd_scan_actions(args):
    root = os.path.abspath(args.dir)
    findings = collect_uses(root)

    if args.json:
        print(json.dumps(findings, indent=2))
        return
    if not findings:
        print("no external action references found")
        return
    unpinned = [f for f in findings if not f["pinned"]]
    for f in findings:
        mark = "OK  " if f["pinned"] else "PIN!"
        note = f"  ({f['comment']})" if f["comment"] else ""
        print(f"{mark} {f['file']}:{f['line']}  {f['uses']}{note}")
    print(f"\n{len(findings)} references, {len(unpinned)} not pinned to a SHA")
    if unpinned:
        sys.exit(2)


_USES_PREFIX_RE = re.compile(r"^(\s*(?:-\s*)?uses:\s*)")
_PINNABLE = ("update", "current", "resolved")


def _action_repo(uses: str) -> str:
    return "/".join(uses.split("@")[0].strip("/").split("/")[:2]).lower()


def _major_jump(current, new) -> bool:
    cur, nxt = major_of(current or ""), major_of(new or "")
    return cur is not None and nxt is not None and nxt > cur


def plan_pins(root: str, rows, skip_majors: bool = False):
    """Decide the rewrite for every `uses:` line from already-resolved batch rows.

    Sweeps used to spend a Read plus one Edit per `uses:` line, across every
    workflow, to apply decisions `batch` had already made. This applies them
    in one pass. It never resolves anything itself.

    Returns (changes, mismatches, left_alone). A line already pinned with the
    resolved tag in its comment but a *different* SHA is a mismatch: the tag
    moved, which is a compromise signal, not an update. With `skip_majors`,
    a line whose rewrite would cross a major version is returned in
    `left_alone` with `major_to` set: a routine sweep must not carry a major.
    If the row also carries a `same_major` fallback (the newest release on
    the line's current major, which `batch` resolves for every major-only
    action update), the line is still pinned to that fallback. Otherwise a
    floating `@v4` with only a v7 available stayed a mutable tag forever:
    iac-test and PDFlib, 2026-12-20.
    """
    by_repo = {}
    for r in rows:
        if (r.get("kind") == "action" and r.get("sha") and r.get("tag")
                and r.get("status") in _PINNABLE):
            by_repo[r["repo"].lower()] = r

    changes, mismatches, left_alone = [], [], []
    for f in collect_uses(root):
        row = by_repo.get(_action_repo(f["uses"]))
        if not row:
            if not f["pinned"]:
                left_alone.append(f)
            continue
        path_part, _, ref = f["uses"].partition("@")
        if f["pinned"] and f["comment"] == row["tag"]:
            if ref != row["sha"]:
                mismatches.append({**f, "expected_sha": row["sha"], "tag": row["tag"]})
            continue
        if skip_majors and _major_jump(f["comment"] if f["pinned"] else ref, row["tag"]):
            left_alone.append({**f, "major_to": row["tag"]})
            fb = row.get("same_major") or {}
            if not (fb.get("sha") and fb.get("tag")):
                continue
            if f["pinned"] and f["comment"] == fb["tag"]:
                if ref != fb["sha"]:
                    mismatches.append({**f, "expected_sha": fb["sha"], "tag": fb["tag"]})
                continue
            changes.append({**f, "new": f"{path_part}@{fb['sha']} # {fb['tag']}"})
            continue
        changes.append({**f, "new": f"{path_part}@{row['sha']} # {row['tag']}"})
    return changes, mismatches, left_alone


def apply_pins(root: str, changes):
    by_file = {}
    for c in changes:
        by_file.setdefault(c["file"], {})[c["line"]] = c["new"]
    for rel, lines in by_file.items():
        path = os.path.join(root, rel)
        with open(path, encoding="utf-8") as fh:
            text = fh.readlines()
        for lineno, new in lines.items():
            old = text[lineno - 1]
            m = _USES_PREFIX_RE.match(old)
            if not m:  # file changed between scan and write
                raise RuntimeError(f"{rel}:{lineno} no longer a `uses:` line")
            eol = "\r\n" if old.endswith("\r\n") else "\n"
            text[lineno - 1] = f"{m.group(1)}{new}{eol}"
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.writelines(text)


def cmd_pin_actions(args):
    root = os.path.abspath(args.dir)
    src = sys.stdin if args.results == "-" else open(args.results, encoding="utf-8")
    with src:
        rows = json.load(src)
    changes, mismatches, left_alone = plan_pins(root, rows, skip_majors=args.skip_majors)

    for c in changes:
        old = c["uses"] + (f" # {c['comment']}" if c["comment"] else "")
        print(f"{c['file']}:{c['line']}  {old}  ->  {c['new']}")
    for f in left_alone:
        if f.get("major_to"):
            old = f["uses"] + (f" # {f['comment']}" if f["comment"] else "")
            print(f"note: major bump left for its own PR: {f['file']}:{f['line']}  "
                  f"{old}  ->  {f['major_to']}", file=sys.stderr)
            continue
        print(f"note: left unpinned (no pinnable batch row -- held back or errored?): "
              f"{f['file']}:{f['line']}  {f['uses']}", file=sys.stderr)
    if mismatches:
        for mm in mismatches:
            print(f"MISMATCH {mm['file']}:{mm['line']}  {mm['uses']} # {mm['tag']}  "
                  f"but {mm['tag']} resolves to {mm['expected_sha']}", file=sys.stderr)
        # Fail closed: a moved tag means stop and report, not a partial rewrite.
        die("tag/SHA mismatch -- nothing written; report it, do not re-pin", code=4)
    if not args.dry_run:
        apply_pins(root, changes)
    verb = "would rewrite" if args.dry_run else "rewrote"
    print(f"\n{verb} {len(changes)} `uses:` lines in "
          f"{len({c['file'] for c in changes})} files", file=sys.stderr)


# --------------------------------------------------------------------------
# package command
# --------------------------------------------------------------------------


def emit(result, as_json, plain):
    if as_json:
        print(json.dumps(result, indent=2))
    else:
        print(plain(result))


def resolve_pkg(ecosystem, name, current=None, hours=DEFAULT_HOURS,
                allow_prerelease=False, same_major_only=False,
                context_names=None):
    fetcher = FETCHERS[ecosystem]
    try:
        if ecosystem == "npm":
            candidates = fetcher(name, allow_prerelease=allow_prerelease)
        else:
            candidates = fetcher(name)
    except urllib.error.HTTPError as e:
        raise ResolveError(f"{ecosystem}:{name}: HTTP {e.code}")
    except urllib.error.URLError as e:
        raise ResolveError(f"{ecosystem}:{name}: {e.reason}")
    except SystemExit as e:  # maven's group:artifact guard
        raise ResolveError(f"{ecosystem}:{name}: bad package spec") from e
    if not candidates:
        raise ResolveError(f"no published versions found for {ecosystem}:{name}")

    date_stamped = []
    if ecosystem == "maven":
        # Maven only: npm's caniuse-lite really is versioned 1.0.30001829.
        candidates, date_stamped = drop_date_stamped(candidates, current)

    same_major = major_of(current) if same_major_only and current else None
    ceiling = ceiling_for(ecosystem, name, context_names)
    max_major = ceiling["max_major"] if ceiling and ceiling["applied"] else None
    chosen, skipped, considered = select(candidates, hours, allow_prerelease, same_major, max_major)
    if not chosen:
        head = ", ".join(s["version"] for s in skipped[:5]) or "none"
        more = f" (+{len(skipped) - 5} older)" if len(skipped) > 5 else ""
        raise ResolveError(
            f"{name}: no version older than {hours}h (held back: {head}{more})",
            held_back=skipped,
        )

    return {
        "kind": "pkg",
        "ecosystem": ecosystem,
        "name": name,
        "current": current,
        "target": chosen["version"],
        "published": chosen["published"],
        "age_hours": chosen["age_hours"],
        "cooloff_hours": hours,
        "changed": bool(current) and not same_version(current, chosen["version"]),
        "skipped_too_new": skipped,
        "versions_considered": len(considered),
        # Only a ceiling that actually constrained selection belongs on the
        # row. An inert one (its trigger packages absent) still read as "held
        # back at major 6" in WorldCup's and bun-app's reports, for repos
        # already on TypeScript 7.
        "ceiling": ceiling if ceiling and ceiling["applied"] else None,
        **({"date_stamped_ignored": date_stamped[:5]} if date_stamped else {}),
    }


_DATE_STAMP = 10_000_000  # an 8-digit component: 20030203, 20241001


def _has_date_stamp(raw):
    parsed = parse_version(strip_range_ops(raw)) if raw else None
    return bool(parsed) and any(p >= _DATE_STAMP for p in parsed[0])


def drop_date_stamped(candidates, current):
    """Drop versions carrying a yyyymmdd release component, unless the pin does.

    Maven Central keeps ancient date-stamped uploads that sort above every
    real release: commons-io `20030203.000550` (a 2003 snapshot) and
    registry-client-all `6.5.6.20241001` both came back as the update for
    payment's 2.22.0 and 6.5.6 pins on 2026-11-29. A project that really
    versions by date keeps the stamp in its pin, so that pin exempts itself.
    If every version is stamped, nothing is dropped.
    """
    if current and _has_date_stamp(current):
        return candidates, []
    keep = [c for c in candidates if not _has_date_stamp(c[0])]
    if not keep:
        return candidates, []
    dropped = sorted((c[0] for c in candidates if _has_date_stamp(c[0])),
                     key=sort_key, reverse=True)
    return keep, dropped


def cmd_pkg(args):
    try:
        result = resolve_pkg(
            args.ecosystem, args.name, args.current, args.hours,
            args.allow_prerelease, args.same_major,
        )
    except ResolveError as e:
        die(str(e))
    emit(result, args.json, lambda r: r["target"])


# --------------------------------------------------------------------------
# manifest discovery
# --------------------------------------------------------------------------

# Values that name a version we can resolve, versus values that point somewhere
# else entirely (a path, a git URL, a workspace sibling). The latter have no
# registry publication date, so there is nothing to cool off.
_UNRESOLVABLE = ("file:", "link:", "workspace:", "git+", "git:", "http:", "https:",
                 "portal:", "patch:", "npm:", "catalog:")
# `.claude` holds agent worktrees (`.claude/worktrees/<name>/`), full copies of
# the repo at some older commit: scanning them fed pokedev's 2026-10-18 sweep
# stale manifests and wrong rows for packages the tracked tree no longer has.
_SKIP_DIRS = {".git", "node_modules", "vendor", "target", "dist", "build",
              ".venv", "venv", "__pycache__", ".tox", ".mypy_cache", ".claude"}


def _walk(root: str):
    for dirpath, dirnames, files in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        for f in files:
            yield dirpath, f


def _rel(root, path):
    return os.path.relpath(path, root)


def _clean_version(raw):
    """Strip range operators to get something usable as `current`."""
    if not raw:
        return None
    raw = str(raw).strip()
    if not raw or raw in ("*", "latest", "x") or raw.startswith(_UNRESOLVABLE):
        return None
    m = re.search(r"\d[\w.\-+]*", raw)
    return m.group(0) if m else None


def _load_toml(path):
    try:
        import tomllib
    except ModuleNotFoundError:  # Python 3.10
        return None
    try:
        with open(path, "rb") as fh:
            return tomllib.load(fh)
    except Exception:
        return None


def _deps_package_json(path, root, out, notes):
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception as e:
        notes.append(f"{_rel(root, path)}: unreadable ({e})")
        return
    for section in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies"):
        for name, spec in (data.get(section) or {}).items():
            if isinstance(spec, str) and spec.startswith(_UNRESOLVABLE):
                continue
            out.append({"ecosystem": "npm", "name": name,
                        "current": _clean_version(spec), "file": _rel(root, path)})


def _deps_requirements(path, root, out, notes):
    # For pip-compile projects, requirements.txt is auto-generated with all transitive
    # dependencies. If a requirements.in source exists, scan that instead so we only
    # resolve direct dependencies; pip-compile will handle transitive ones. If no .in
    # exists, fall back to the .txt file (e.g., non-compiled pip requirements).
    #
    # The .in only names the packages. What is installed is the .txt lock, so
    # `current` comes from the lock whenever it pins the package. crypto-bot's
    # requirements.in lists a bare `PyYAML`; the scan reported it `resolved`
    # with nothing to compare, while requirements.txt locked pyyaml==6.0.3
    # against a published 6.0.4 -- the 2026-11-29 sweep called the repo current.
    locked, lock_rel = {}, None
    if path.endswith(".txt"):
        # Check if a corresponding .in file exists in the same directory
        in_path = path[:-4] + ".in"
        if os.path.exists(in_path):
            locked, lock_rel = _requirements_pins(path), _rel(root, path)
            path = in_path  # Scan the .in file instead of the .txt

    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.split("#", 1)[0].strip()
            if not line or line.startswith("-") or "://" in line:
                continue
            m = re.match(r"^([A-Za-z0-9._-]+)\s*(?:\[[^\]]*\])?\s*(.*)$", line)
            if not m:
                continue
            dep = {"ecosystem": "pypi", "name": m.group(1),
                   "current": _clean_version(m.group(2)), "file": _rel(root, path)}
            pin = locked.get(_pep503(m.group(1)))
            if pin:
                dep["current"], dep["locked_in"] = pin, lock_rel
            out.append(dep)


def _pep503(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def _requirements_pins(path):
    """`name==version` pins of a compiled requirements lock, by PEP 503 name."""
    pins = {}
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            m = re.match(r"^([A-Za-z0-9._-]+)\s*(?:\[[^\]]*\])?\s*==\s*([^\s;\\]+)", line)
            if m:
                pins[_pep503(m.group(1))] = m.group(2)
    return pins


def _deps_pyproject(path, root, out, notes):
    data = _load_toml(path)
    if data is None:
        notes.append(f"{_rel(root, path)}: needs Python 3.11+ (tomllib) to parse — check by hand")
        return
    specs = list((data.get("project") or {}).get("dependencies") or [])
    for group in ((data.get("project") or {}).get("optional-dependencies") or {}).values():
        specs.extend(group or [])
    for spec in specs:
        m = re.match(r"^([A-Za-z0-9._-]+)\s*(?:\[[^\]]*\])?\s*(.*)$", str(spec).strip())
        if m:
            out.append({"ecosystem": "pypi", "name": m.group(1),
                        "current": _clean_version(m.group(2)), "file": _rel(root, path)})
    poetry = ((data.get("tool") or {}).get("poetry") or {})
    for section in ("dependencies", "dev-dependencies"):
        for name, spec in (poetry.get(section) or {}).items():
            if name.lower() == "python":
                continue
            if isinstance(spec, dict):
                spec = spec.get("version")
            out.append({"ecosystem": "pypi", "name": name,
                        "current": _clean_version(spec), "file": _rel(root, path)})


def _deps_cargo(path, root, out, notes):
    data = _load_toml(path)
    if data is None:
        notes.append(f"{_rel(root, path)}: needs Python 3.11+ (tomllib) to parse — check by hand")
        return
    for section in ("dependencies", "dev-dependencies", "build-dependencies"):
        for name, spec in (data.get(section) or {}).items():
            if isinstance(spec, dict):
                if spec.get("path") or spec.get("git"):
                    continue
                spec = spec.get("version")
            out.append({"ecosystem": "crates", "name": name,
                        "current": _clean_version(spec), "file": _rel(root, path)})


def _deps_gomod(path, root, out, notes):
    text = open(path, encoding="utf-8", errors="replace").read()
    # Both `require (...)` blocks and single-line `require x v1.2.3`.
    for m in re.finditer(r"^\s*(?:require\s+)?([\w.\-]+\.[\w.\-/~]+)\s+(v[\w.\-+]+)", text, re.M):
        if "// indirect" in text[m.start():text.find("\n", m.end()) + 1]:
            continue
        out.append({"ecosystem": "go", "name": m.group(1),
                    "current": m.group(2), "file": _rel(root, path)})


def _deps_gemfile(path, root, out, notes):
    text = open(path, encoding="utf-8", errors="replace").read()
    for m in re.finditer(r"^\s*gem\s+['\"]([^'\"]+)['\"]\s*(?:,\s*['\"]([^'\"]+)['\"])?", text, re.M):
        out.append({"ecosystem": "rubygems", "name": m.group(1),
                    "current": _clean_version(m.group(2)), "file": _rel(root, path)})


def _deps_csproj(path, root, out, notes):
    text = open(path, encoding="utf-8", errors="replace").read()
    for tag in re.findall(r"<PackageReference\b[^>]*>", text):
        name = re.search(r"Include=\"([^\"]+)\"", tag)
        # Version can also be a child element or come from central package
        # management; a missing one just means we resolve without a baseline.
        version = re.search(r"Version=\"([^\"]+)\"", tag)
        if name:
            out.append({"ecosystem": "nuget", "name": name.group(1),
                        "current": _clean_version(version.group(1) if version else None),
                        "file": _rel(root, path)})


_POM_PROP_RE = re.compile(r"^\$\{([^}]+)\}$")


def _deps_pom(path, root, out, notes):
    """Dependencies, plugins and the parent POM, with `${prop}` versions
    resolved from this file's own <properties>.

    Real POMs keep most pins in properties (`<seata.version>2.6.0`), and a
    SOFABoot/Spring Boot project's biggest pin is its <parent>. Scanning
    only literal <dependency> versions left payment with nothing to resolve.
    """
    text = open(path, encoding="utf-8", errors="replace").read()
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    props = {}
    for block in re.findall(r"<properties>(.*?)</properties>", text, re.S):
        for k, v in re.findall(r"<([A-Za-z0-9_.\-]+)>([^<]*)</\1>", block):
            props[k] = v.strip()

    def emit(block, default_group=None):
        g = re.search(r"<groupId>([^<]+)</groupId>", block)
        a = re.search(r"<artifactId>([^<]+)</artifactId>", block)
        v = re.search(r"<version>([^<]+)</version>", block)
        group = g.group(1).strip() if g else default_group
        if not (group and a):
            return
        name = f"{group}:{a.group(1).strip()}"
        version = v.group(1).strip() if v else None
        if not version:
            # Managed by the parent/BOM: there is no pin here to update, and
            # proposing Central's newest is how the wrong line gets pinned
            # (payment's rpc-sofa-boot-starter resolves to a Spring Boot 2
            # 6.0.4 that breaks the build).
            return
        m = _POM_PROP_RE.match(version or "")
        if m:
            key = m.group(1)
            if key in ("project.version", "project.parent.version"):
                return  # a module of this build, not a published artifact
            if key not in props:
                notes.append(f"{_rel(root, path)}: {name} version is a property "
                             f"({version}) not defined in this pom -- check by hand")
                return
            version = props[key]
        if version and ("${" in version or version.endswith("-SNAPSHOT")):
            return  # unresolvable indirection, or an unpublished local build
        out.append({"ecosystem": "maven", "name": name,
                    "current": _clean_version(version), "file": _rel(root, path)})

    for block in re.findall(r"<parent>(.*?)</parent>", text, re.S):
        emit(block)
    for block in re.findall(r"<dependency>(.*?)</dependency>", text, re.S):
        emit(block)
    for block in re.findall(r"<plugin>(.*?)</plugin>", text, re.S):
        # A plugin nests <dependencies> of its own; those were picked up
        # above, so read the plugin's coordinates from outside that block.
        head = re.sub(r"<dependencies>.*?</dependencies>", "", block, flags=re.S)
        head = re.sub(r"<configuration>.*?</configuration>", "", head, flags=re.S)
        emit(head, default_group="org.apache.maven.plugins")


_MANIFESTS = [
    (lambda f: f == "package.json", _deps_package_json),
    (lambda f: f.startswith("requirements") and f.endswith(".txt"), _deps_requirements),
    (lambda f: f == "pyproject.toml", _deps_pyproject),
    (lambda f: f == "Cargo.toml", _deps_cargo),
    (lambda f: f == "go.mod", _deps_gomod),
    (lambda f: f in ("Gemfile", "gems.rb"), _deps_gemfile),
    (lambda f: f.endswith((".csproj", ".fsproj", ".vbproj")), _deps_csproj),
    (lambda f: f == "pom.xml", _deps_pom),
]


def scan_deps(root: str, include_actions: bool = True):
    """Every resolvable dependency in the tree, deduplicated."""
    found, notes = [], []
    for dirpath, fname in _walk(root):
        for matches, parser in _MANIFESTS:
            if matches(fname):
                path = os.path.join(dirpath, fname)
                try:
                    parser(path, root, found, notes)
                except Exception as e:
                    notes.append(f"{_rel(root, path)}: parse failed ({e})")
                break

    if include_actions:
        for f in collect_uses(root):
            repo = "/".join(f["uses"].split("@")[0].strip("/").split("/")[:2])
            found.append({"ecosystem": "action", "name": repo,
                          "current": f["ref"], "file": f["file"], "line": f["line"],
                          "pinned": f["pinned"], "comment": f["comment"]})

    # The same package pinned in three manifests is one resolution, not three.
    seen, deduped = {}, []
    for d in found:
        # Actions already pinned to a SHA carry their tag in the comment; that
        # is the version to compare against, not the SHA.
        key = (d["ecosystem"], d["name"])
        if key in seen:
            seen[key]["files"].append(d.get("file"))
            continue
        entry = dict(d)
        entry["files"] = [d.get("file")]
        entry.pop("file", None)
        seen[key] = entry
        deduped.append(entry)
    return deduped, notes


def spec_of(dep):
    if dep["ecosystem"] == "action":
        cur = dep.get("comment") if dep.get("pinned") else dep.get("current")
        return f"action:{dep['name']}" + (f"@{cur}" if cur else "")
    cur = dep.get("current")
    return f"{dep['ecosystem']}:{dep['name']}" + (f"@{cur}" if cur else "")


def cmd_scan_deps(args):
    root = os.path.abspath(args.dir)
    deps, notes = scan_deps(root, include_actions=not args.no_actions)
    if args.json:
        print(json.dumps({"dependencies": deps, "notes": notes}, indent=2))
        return
    for d in deps:
        print(spec_of(d))
    for n in notes:
        print(f"note: {n}", file=sys.stderr)
    if not deps:
        print("no manifests with resolvable dependencies found", file=sys.stderr)


# --------------------------------------------------------------------------
# batch resolution
# --------------------------------------------------------------------------


def parse_spec(spec: str):
    """`npm:react@^18.2.0`, `pypi:requests`, `action:actions/checkout@v4`."""
    spec = spec.strip()
    eco, sep, rest = spec.partition(":")
    known = ", ".join(ECOSYSTEMS + ("action",))
    if not sep or not rest:
        raise ValueError(f"bad spec {spec!r} — expected ecosystem:name[@current], "
                         f"ecosystem one of {known} (e.g. npm:{spec})")
    if eco not in ECOSYSTEMS and eco != "action":
        raise ValueError(f"bad spec {spec!r} — unknown ecosystem {eco!r}, "
                         f"expected one of {known}")
    if eco == "action":
        return eco, rest, None
    name, at, current = rest.rpartition("@")
    if not at:
        return eco, rest, None
    return eco, name, current or None


def _is_backwards(current, target):
    """True when `target` is strictly older than the pinned `current`."""
    if not current or not target:
        return False
    cur = strip_range_ops(current)
    if parse_version(cur) is None or parse_version(target) is None:
        return False
    return sort_key(target) < sort_key(cur)


def _identity(spec):
    """The keys every batch row carries, whatever its kind or outcome.

    Sweeps read rows with one-liners like `r['name']`. Action rows had no
    `name` and error rows had nothing but `spec`, so those one-liners died
    with KeyError at the first such row -- 20 runs did. vue-demo's then
    filtered the actions out, and its PR skipped a scorecard-action bump the
    same sweep applied to angular and dinoquest.
    """
    try:
        eco, name, current = parse_spec(spec)
    except ValueError:
        return {"kind": None, "ecosystem": None, "name": spec, "current": None, "target": None}
    if eco == "action":
        path, _, ref = name.partition("@")
        return {"kind": "action", "ecosystem": "action",
                "name": "/".join(path.strip("/").split("/")[:2]),
                "current": ref or None, "target": None}
    return {"kind": "pkg", "ecosystem": eco, "name": name, "current": current, "target": None}


def resolve_spec(spec, hours, allow_prerelease, same_major, max_probe,
                 context_names=None):
    ident = _identity(spec)
    try:
        eco, name, current = parse_spec(spec)
    except ValueError as e:
        return {**ident, "spec": spec, "status": "error", "error": str(e)}
    try:
        if eco == "action":
            r = resolve_action(name, hours, allow_prerelease, same_major, max_probe)
        else:
            r = resolve_pkg(eco, name, current, hours, allow_prerelease, same_major,
                            context_names)
    except ResolveError as e:
        return {
            **ident,
            "spec": spec,
            "status": "held_back" if e.held_back else "error",
            "error": str(e),
            "skipped_too_new": e.held_back,
        }
    except Exception as e:  # one bad package must not sink the whole sweep
        return {**ident, "spec": spec, "status": "error", "error": f"{type(e).__name__}: {e}"}
    r["spec"] = spec
    if not r.get("current"):
        # Nothing to compare against (a floating `gem "puma"`, an unpinned
        # PackageReference). Report the resolved target, don't claim it matches.
        r["status"] = "resolved"
    elif r.get("changed") and _is_backwards(r.get("current"), r.get("target")):
        # The pinned version is newer than anything we are willing to select.
        # That is never an "update": applying it would be a downgrade. Say so
        # in the status so a sweep cannot mistake it for an upgrade to apply.
        ceiling = r.get("ceiling") or {}
        r["status"] = "above_ceiling" if ceiling.get("applied") else "ahead"
        r["changed"] = False
        r["downgrade_declined"] = {"from": r["current"], "to": r["target"],
                                   "to_age_hours": r.get("age_hours")}
        r["target"] = r["current"]
        # The age fields described the declined version. Left in place they
        # read as the pin's own age: pinia 4.1.0 showed "1585h old" while it
        # was two hours old.
        r["published"] = r["age_hours"] = None
    else:
        r["status"] = "update" if r.get("changed") else "current"
    if r.get("kind") == "action":
        # Added after the status is settled, so an action's status is decided
        # exactly as before; this only lets one reader handle both kinds.
        r.update(ecosystem="action", name=r["repo"], target=r["tag"])
        if (r["status"] == "update" and not same_major
                and _major_jump(r.get("current"), r["tag"])):
            # A routine sweep runs pin-actions --skip-majors, which drops a
            # major-only update. Resolve the newest release on the current
            # major too, so the line can still be SHA-pinned on its own line.
            try:
                fb = resolve_action(name, hours, allow_prerelease, True, max_probe)
                r["same_major"] = {k: fb[k] for k in ("tag", "sha", "published", "age_hours")}
            except ResolveError as e:
                r["same_major"] = {"error": str(e)}
    return r



def enforce_peer_coherence(results):
    """Hold back any npm bump that would violate a peer range in the same set.

    Packages resolve independently, but they do not install independently:
    npm refuses the whole tree if one package's chosen version falls outside
    a peerDependency range another package declares. A bump that cannot be
    installed is not an update -- it is a held-back one, and saying so here
    is what keeps a sweep from opening a red PR.

    Only ranges we fully understand are enforced; anything else is reported
    on the row and left alone.
    """
    by_name = {}
    for r in results:
        if r.get("ecosystem") == "npm" and r.get("name") and r.get("target"):
            by_name[r["name"]] = r
    if len(by_name) < 2:
        return results

    for requirer in list(by_name.values()):
        try:
            peers = npm_peer_deps(requirer["name"], requirer["target"])
        except Exception:
            continue  # a peer lookup must never sink the sweep
        for peer_name, rng in peers.items():
            target_row = by_name.get(peer_name)
            if target_row is None or not target_row.get("changed"):
                continue
            ok = npm_range_satisfies(target_row["target"], rng)
            conflict = {
                "required_by": requirer["name"],
                "required_by_version": requirer["target"],
                "range": rng,
                "offending_version": target_row["target"],
            }
            if ok is None:
                target_row.setdefault("peer_unverified", []).append(conflict)
                continue
            if ok:
                continue
            current = (target_row.get("current") or "").lstrip("^~>=<= v")
            reverts = bool(current) and npm_range_satisfies(current, rng) is True
            target_row["status"] = "peer_held"
            target_row["changed"] = False
            target_row.setdefault("peer_conflicts", []).append(conflict)
            target_row["error"] = (
                f"{peer_name}@{target_row['target']} violates peer "
                f"{rng!r} from {requirer['name']}@{requirer['target']}"
                + ("" if reverts else " (current pin does not satisfy it either)")
            )
            if reverts:
                target_row["target"] = current
    return results


def _read_specs(raw):
    """Specs from arguments, `-` (stdin), and files listing one per line."""
    specs, read_input = [], False
    for a in raw:
        if a == "-":
            specs += sys.stdin.read().splitlines()
            read_input = True
        elif ":" not in a and os.path.isfile(a):
            # `batch "$SCRATCH/transitive.txt"`: 29 past runs passed their spec
            # list as an argument, got back a single `bad spec` error row, and
            # spent another call re-running it through stdin.
            with open(a, encoding="utf-8") as fh:
                specs += fh.read().splitlines()
            read_input = True
        else:
            specs.append(a)
    return [s.strip() for s in specs], read_input


def _needs_attention(r):
    # A `current` row can still be hiding the most important line of a sweep
    # report: a newer release waiting out the window.
    return r["status"] != "current" or bool(r.get("skipped_too_new"))


def _held_note(r):
    held = r.get("skipped_too_new") or []
    if not held or r["status"] == "held_back":  # its error already lists them
        return ""

    def one(h):
        short = h.get("hours_short")
        return (h.get("version") or h.get("tag")) + (f" ({short:.1f}h short)" if short is not None else "")

    more = f" +{len(held) - 3} older" if len(held) > 3 else ""
    return "; held back: " + ", ".join(one(h) for h in held[:3]) + more


def _text_line(r, width):
    if r["status"] in ("update", "resolved"):
        target = f"{r['tag']} ({r['sha'][:12]}…)" if r.get("sha") else r.get("target")
        detail = f"-> {target}  [{r['age_hours']:.0f}h old]"
        if r["status"] == "resolved":
            detail += "  (no version pinned in source)"
    elif r["status"] == "current":
        detail = "up to date"
    elif r["status"] in ("above_ceiling", "ahead"):
        d = r.get("downgrade_declined") or {}
        why = (r.get("ceiling") or {}).get("reason")
        detail = (f"pinned at {d.get('from')}, newest selectable is "
                  f"{d.get('to')} -- keeping the pin, NOT a downgrade")
        if why:
            detail += f"  [ceiling: {why}]"
    else:  # peer_held, held_back, error
        detail = r["error"]
    return f"{r['status'].upper():<10} {r['spec']:<{width}}  {detail}{_held_note(r)}"


def cmd_batch(args):
    specs, read_input = _read_specs(list(args.specs) or ["-"])
    specs = [s for s in specs if s and not s.startswith("#")]
    if not specs:
        if read_input and args.specs:
            # `scan-deps | batch -` on a repo with no manifests: nothing to
            # resolve is a result ("current"), not a failure to go debug.
            if args.out:
                with open(args.out, "w", encoding="utf-8") as fh:
                    fh.write("[]\n")
            print("[]" if args.json else "nothing to resolve")
            return
        die("no specs given (pass them as arguments, a file of specs, or `-` for stdin)")

    # Registry calls are almost entirely network wait, so they overlap well.
    # Keep the pool modest: these are public registries and `gh` subprocesses.
    # The whole spec list is the repo's dependency set, which is exactly the
    # context a scoped version ceiling needs to decide whether it applies.
    context_names = set()
    for s in specs:
        try:
            eco, nm, _ = parse_spec(s)
        except ValueError:
            continue
        if eco != "action":
            context_names.add(nm)

    results = [None] * len(specs)
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
        futures = {
            pool.submit(resolve_spec, s, args.hours, args.allow_prerelease,
                        args.same_major, args.max_probe, context_names): i
            for i, s in enumerate(specs)
        }
        for fut in concurrent.futures.as_completed(futures):
            results[futures[fut]] = fut.result()

    enforce_peer_coherence(results)

    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(results, fh, indent=2)
            fh.write("\n")
    if args.json:
        print(json.dumps(results, indent=2))
    else:
        # With --out the file holds every row, so the screen only needs the
        # rows a sweep must act on or report -- the whole work list, readable,
        # with no script of the caller's own to get wrong.
        shown = [r for r in results if _needs_attention(r)] if args.out else results
        width = max((len(r["spec"]) for r in shown), default=0)
        for r in shown:
            print(_text_line(r, width))
        counts = {}
        for r in results:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        summary = ", ".join(f"{v} {k}" for k, v in sorted(counts.items()))
        if args.out:
            print(f"\n{summary} -- every row in {args.out}")
        else:
            print("\n" + summary, file=sys.stderr)

    if any(r["status"] == "error" for r in results):
        sys.exit(3)


# --------------------------------------------------------------------------
# exact-version age (lockfile entries)
# --------------------------------------------------------------------------


def exact_published(eco, name, version):
    """When exactly `name@version` was published, or None if it is not a
    listed release (yanked, deprecated, unpublished, or never existed)."""
    if eco == "action":
        repo = "/".join(name.strip("/").split("/")[:2])
        release_dates, tags = action_tag_dates(repo)
        if version not in tags:
            return None
        _, tag_date = resolve_commit(repo, version)
        return max([tag_date] + ([release_dates[version]] if version in release_dates else []))
    if eco == "go":
        # The proxy dates any version directly; versions_go only dates the newest.
        base = f"https://proxy.golang.org/{_go_escape(name)}"
        try:
            return parse_ts(fetch_json(f"{base}/@v/{_go_escape(version)}.info").get("Time", ""))
        except urllib.error.HTTPError:
            return None
    if eco == "maven":
        group, artifact = name.split(":", 1)
        for v, ts in _maven_index_dates(group, artifact).items():
            if same_version(v, version):
                return ts
        return _maven_pom_date(group, artifact, version)
    # No `latest` cap: a lockfile can legitimately hold a version above it.
    candidates = versions_npm(name, allow_prerelease=True) if eco == "npm" else FETCHERS[eco](name)
    for v, ts in candidates:
        if same_version(v, version):
            return ts
    return None


def check_age(spec, hours):
    row = {**_identity(spec), "spec": spec}
    try:
        eco, name, version = parse_spec(spec)
        if eco == "action":
            name, _, version = name.partition("@")
        if not version:
            raise ValueError("needs an exact version: ecosystem:name@version")
        ts = exact_published(eco, name, strip_range_ops(version))
    except Exception as e:  # one bad entry must not sink the check
        return {**row, "status": "error", "error": f"{type(e).__name__}: {e}"}
    if ts is None:
        return {**row, "status": "unknown",
                "error": "not a listed release -- yanked, deprecated, unpublished, or a typo"}
    age = age_hours(ts)
    row.update(published=ts.isoformat(), age_hours=round(age, 2))
    if age < hours:
        row.update(status="too_new", hours_short=round(hours - age, 2))
    else:
        row["status"] = "ok"
    return row


def cmd_check_age(args):
    """Is each exact version older than the window?

    The question a regenerated lockfile poses, and one `batch` cannot answer:
    `batch` reports the newest version that has cleared, so a locked version
    still inside the window came back `ahead` -- or `update`, when a newer
    release had already cleared -- and slipped past every sweep that checked
    its transitive entries for `held_back`.
    """
    specs, read_input = _read_specs(list(args.specs) or ["-"])
    specs = [s for s in specs if s and not s.startswith("#")]
    if not specs:
        if read_input and args.specs:
            print("[]" if args.json else "nothing to check")
            return
        die("no specs given (pass them as arguments, a file of specs, or `-` for stdin)")
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
        results = list(pool.map(lambda s: check_age(s, args.hours), specs))

    if args.json:
        print(json.dumps(results, indent=2))
    else:
        width = max(len(r["spec"]) for r in results)
        for r in results:
            if r["status"] == "ok":
                detail = f"{r['age_hours']:.0f}h old"
            elif r["status"] == "too_new":
                detail = (f"{r['age_hours']:.1f}h old -- {r['hours_short']:.1f}h short "
                          f"of the {args.hours:g}h window")
            else:
                detail = r["error"]
            print(f"{r['status'].upper():<8} {r['spec']:<{width}}  {detail}")
        counts = {}
        for r in results:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        print("\n" + ", ".join(f"{v} {k}" for k, v in sorted(counts.items())))

    if any(r["status"] == "too_new" for r in results):
        sys.exit(5)
    if any(r["status"] in ("unknown", "error") for r in results):
        sys.exit(3)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--hours", type=float, default=float(os.environ.get("COOLOFF_HOURS", DEFAULT_HOURS)),
                        help=f"minimum age in hours (default {DEFAULT_HOURS}, or $COOLOFF_HOURS)")
    common.add_argument("--allow-prerelease", action="store_true")
    common.add_argument("--same-major", action="store_true", help="do not cross a major version")
    common.add_argument("--json", action="store_true")

    sp = sub.add_parser("pkg", parents=[common], help="resolve a registry package version")
    sp.add_argument("--ecosystem", "-e", required=True, choices=ECOSYSTEMS)
    sp.add_argument("--name", "-n", required=True)
    sp.add_argument("--current", "-c", default=None)
    sp.set_defaults(func=cmd_pkg)

    sa = sub.add_parser("action", parents=[common], help="resolve a GitHub Action to a SHA")
    sa.add_argument("ref", help="owner/repo[@current-ref]")
    sa.add_argument("--max-probe", type=int, default=10, help="how many recent tags to inspect")
    sa.set_defaults(func=cmd_action)

    ss = sub.add_parser("scan-actions", help="report pin state of every workflow `uses:`")
    ss.add_argument("--dir", default=".")
    ss.add_argument("--json", action="store_true")
    ss.set_defaults(func=cmd_scan_actions)

    spn = sub.add_parser("pin-actions",
                         help="rewrite every workflow `uses:` from saved `batch` rows")
    spn.add_argument("results", help="`batch --out` (or --json) file, or `-` for stdin")
    spn.add_argument("--dir", default=".")
    spn.add_argument("--dry-run", action="store_true", help="print the rewrites, write nothing")
    spn.add_argument("--skip-majors", action="store_true",
                     help="leave rewrites that cross a major version alone, and list them")
    spn.set_defaults(func=cmd_pin_actions)

    sd = sub.add_parser("scan-deps", help="list every dependency in the tree as a batch spec")
    sd.add_argument("--dir", default=".")
    sd.add_argument("--no-actions", action="store_true", help="manifests only, skip workflow `uses:`")
    sd.add_argument("--json", action="store_true", help="full inventory with source files")
    sd.set_defaults(func=cmd_scan_deps)

    sb = sub.add_parser("batch", parents=[common],
                        help="resolve many specs concurrently (args, files, or stdin)")
    sb.add_argument("specs", nargs="*",
                    help="ecosystem:name[@current], a file of specs, or `-` for stdin")
    sb.add_argument("--out", metavar="FILE",
                    help="also write the JSON rows to FILE; print only rows that need attention")
    sb.add_argument("--jobs", "-j", type=int, default=8, help="concurrent resolutions (default 8)")
    sb.add_argument("--max-probe", type=int, default=10, help="tags to inspect per action")
    sb.set_defaults(func=cmd_batch)

    sc = sub.add_parser("check-age",
                        help="is each exact ecosystem:name@version older than the window? "
                             "(exit 5 if any is not)")
    sc.add_argument("specs", nargs="*",
                    help="ecosystem:name@version, a file of them, or `-` for stdin")
    sc.add_argument("--hours", type=float,
                    default=float(os.environ.get("COOLOFF_HOURS", DEFAULT_HOURS)),
                    help=f"minimum age in hours (default {DEFAULT_HOURS}, or $COOLOFF_HOURS)")
    sc.add_argument("--json", action="store_true")
    sc.add_argument("--jobs", "-j", type=int, default=8, help="concurrent lookups (default 8)")
    sc.set_defaults(func=cmd_check_age)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
