#!/usr/bin/env python3
"""Decision logic for the release-record workflow. Nothing here writes to GitHub.

Three questions, kept out of the YAML so they can be tested offline:

1. classify(tag) - which module, which language line, which version, and whether the
   version is a pre-release (the hyphen inside a tag like ``catalog-v0.4.0`` is part of
   the line name, not a pre-release marker).
2. gate(module, version, lines) - are the artifacts this record would advertise actually
   resolvable? A tag existing does not mean Maven, PyPI and the Go proxy served it, and
   the publish jobs run in parallel with any recording job. Every verdict needs two
   independent readings: the exact-version URL *and* an unfiltered summary (Maven
   ``maven-metadata.xml``, the PyPI package JSON, the Go proxy ``@v/list``). Verdicts:

     available     both readings agree that the version is there
     unavailable   both agree it is not: the exact URL answered a real HTTP error code
                   (not a failed connection) and the unfiltered summary omits the version
     conflict      the two readings disagree
     unverifiable  a probe could not be performed (DNS/connect/TLS failure, HTTP 0)
     yanked        the version is there but withdrawn

   Anything but ``available`` blocks the record. A failed probe is reported as
   unverifiable, never as "not published".
3. plan(...) - create or edit the release object, whether it may hold the "Latest" slot,
   and why. Backfilling never promotes Latest; an explicit promotion is refused when the
   current Latest is a newer stable version.

Usage:
  release_record.py classify --tag catalog-v0.4.0
  release_record.py state   --tag catalog-v0.4.0 --out /tmp/state.json
  release_record.py gate    --module catalog --version 0.4.0 --lines java,python --out /tmp/gate.json
  release_record.py floor   --module catalog --out /tmp/floor.json
  release_record.py notes   --tag catalog-v0.4.0 --lines java,python --out /tmp/release-notes.md
  release_record.py plan    --tag catalog-v0.4.0 --gate-json /tmp/gate.json \
                            --state-json /tmp/state.json --floor-json /tmp/floor.json

Only a confirmed 404 is read as "does not exist": a 403 (a step that forgot the token),
a rate limit, a 5xx, a dead connection or an unparsable body stops the run instead of
silently producing exists=false and an empty Latest.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request

MAVEN_BASE = "https://repo1.maven.org/maven2"
PYPI_BASE = "https://pypi.org/pypi"
GOPROXY_BASE = "https://proxy.golang.org"
GO_MODULE_ROOT = "github.com/aliyun/aliyun-odps-openapi-sdk"

LINES = {
    "catalog": {
        "java": {
            "coordinate": "com.aliyun.odps:catalog-api",
            "artifact_id": "catalog-api",
            "group_path": "com/aliyun/odps",
        },
        "python": {"coordinate": "pyodps_catalog", "package": "pyodps_catalog"},
        "go": {"coordinate": GO_MODULE_ROOT + "/catalog-api/go", "suffix": "catalog-api/go"},
    },
    "common": {
        "java": {
            "coordinate": "com.aliyun.odps:openapi",
            "artifact_id": "openapi",
            "group_path": "com/aliyun/odps",
        },
        "python": {"coordinate": "maxcompute_tea_openapi", "package": "maxcompute_tea_openapi"},
        "go": {"coordinate": GO_MODULE_ROOT + "/common/go", "suffix": "common/go"},
    },
}

# Longest line prefixes first: "catalog-py-v" must be tested before "catalog-v".
TAG_PREFIXES = [
    ("catalog-api/go/v", "catalog", "go"),
    ("common/go/v", "common", "go"),
    ("catalog-py-v", "catalog", "python"),
    ("common-py-v", "common", "python"),
    ("catalog-v", "catalog", "java"),
    ("common-v", "common", "java"),
]


def classify(tag: str) -> dict:
    """Return module/line/version/prerelease/primary for a release tag."""
    for prefix, module, line in TAG_PREFIXES:
        if tag.startswith(prefix):
            version = tag[len(prefix):]
            if not version:
                raise ValueError(f"tag {tag!r} has no version after the line prefix")
            prerelease = "-" in version
            return {
                "tag": tag,
                "module": module,
                "line": line,
                "version": version,
                "prerelease": prerelease,
                # The Java-line tag carries the record for its module's version (RELEASING.md 3).
                "primary": line == "java",
                # Only the product line may own the repository-wide Latest slot: the
                # common line's versions (1.3.x) are numerically higher than catalog's
                # (0.4.x), so letting it promote would pin Latest to the shared runtime.
                "latest_owner": module == "catalog" and line == "java",
                "flat": tag.replace("/", "-"),
            }
    raise ValueError(f"unsupported tag {tag!r}: expected one of {[p for p, _, _ in TAG_PREFIXES]}")


def release_of(metadata_body: str) -> str:
    """The <release> field of a maven-metadata.xml, unfiltered source of truth."""
    match = re.search(r"<release>([^<]*)</release>", metadata_body or "")
    return match.group(1).strip() if match else ""


def normalize_version(value: str) -> str:
    """Strip an optional leading v and keep only recognisable X.Y[.Z...] forms.

    Registry fields disagree on the prefix (Go proxy says ``v0.5.0``, Maven says
    ``0.5.0``); dropping the v-prefixed one silently removed a floor and let an
    older version take Latest. That is exactly the bug this function prevents.
    """
    name = (value or "").strip()
    if name[:1] in ("v", "V"):
        name = name[1:]
    return name if re.match(r"^\d+\.\d+", name) else ""


def version_of(tag: str) -> str:
    """Strip the line prefix from a known tag; fall back to a leading "v"."""
    for prefix, _, _ in TAG_PREFIXES:
        if tag.startswith(prefix):
            return tag[len(prefix):]
    return tag[1:] if tag[:1] in ("v", "V") else tag


def semver_key(version: str) -> tuple:
    """Sortable key for a version. Release > any pre-release of the same core."""
    core, _, pre = version.partition("-")
    parts = []
    for chunk in core.split("."):
        parts.append(int(chunk) if chunk.isdigit() else 0)
    while len(parts) < 3:
        parts.append(0)
    return (tuple(parts[:3]), 0 if pre else 1, pre)


def http_get(url: str, timeout: int = 30, method: str = "GET", headers=None):
    """Return (status, body). Network only; tests inject their own fetcher.

    Status 0 is reserved for "the probe could not be performed" (DNS, connect, TLS,
    timeout). 403 / 429 / 5xx are returned as-is so callers can tell a refused read
    apart from a missing artifact.
    """
    request = urllib.request.Request(url, method=method, headers={
        "User-Agent": "release-record-gate/1",
        **(headers or {}),
    })
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            # A ranged HEAD probe needs a few bytes; listing endpoints need the whole
            # document. 4 MiB is above the largest PyPI package JSON seen here, and a
            # body that still comes back unparsable is reported as unreadable, never as
            # "the version does not exist".
            return response.status, response.read(4 * 1024 * 1024).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, ""
    except (OSError, urllib.error.URLError) as exc:
        return 0, f"transport-error: {exc}"


def _maven_urls(module: str, version: str) -> dict:
    spec = LINES[module]["java"]
    group, artifact = spec["group_path"], spec["artifact_id"]
    exact = f"{MAVEN_BASE}/{group}/{artifact}/{version}/{artifact}-{version}.jar"
    metadata = f"{MAVEN_BASE}/{group}/{artifact}/maven-metadata.xml"
    return {"exact": exact, "summary": metadata, "coordinate": spec["coordinate"]}


def _pypi_urls(module: str, version: str) -> dict:
    spec = LINES[module]["python"]
    package = spec["package"]
    return {
        "exact": f"{PYPI_BASE}/{package}/{version}/json",
        "summary": f"{PYPI_BASE}/{package}/json",
        "coordinate": package,
        # A JSON 200 only says the release record exists; the claim on a release page
        # is "this version can be installed", so a real distribution file is probed too.
        "download": "first-usable-file",
    }


def _goproxy_urls(module: str, version: str) -> dict:
    spec = LINES[module]["go"]
    path = f"{GO_MODULE_ROOT}/{spec['suffix']}"
    return {
        "exact": f"{GOPROXY_BASE}/{path}/@v/v{version}.info",
        "summary": f"{GOPROXY_BASE}/{path}/@v/list",
        "latest": f"{GOPROXY_BASE}/{path}/@latest",
        "coordinate": path,
        # "downloadable module", not "the tag was indexed": the .mod and the module
        # zip are probed as well.
        "mod": f"{GOPROXY_BASE}/{path}/@v/v{version}.mod",
        "zip": f"{GOPROXY_BASE}/{path}/@v/v{version}.zip",
    }


def urls_for(line: str, module: str, version: str) -> dict:
    if line == "java":
        return _maven_urls(module, version)
    if line == "python":
        return _pypi_urls(module, version)
    if line == "go":
        return _goproxy_urls(module, version)
    raise ValueError(f"unknown line {line!r}")


def classify_status(code: int) -> str:
    """ok / absent / transport / refused - absence and a refused read are different things."""
    if code in (200, 206):
        return "ok"
    if code in (404, 410, 451):
        return "absent"
    if code == 0:
        return "transport"
    return "refused"


def probe_download(fetch, url: str) -> int:
    """Return the status of a real download probe: HEAD, ranged GET if HEAD is refused.

    0 means the probe could not be performed; callers must not read that as absence.
    """
    status, _ = fetch(url, method="HEAD")
    if status in (200, 206):
        return status
    if status in (405, 501) or status >= 400:
        status2, _ = fetch(url, method="GET", headers={"Range": "bytes=0-0"})
        return status2
    return status


def _maven_verdict(fetch, urls, version):
    exact_status, exact_body = fetch(urls["exact"])
    summary_status, summary_body = fetch(urls["summary"])
    body = summary_body or ""
    parse_error = classify_status(summary_status) == "ok" and "<metadata" not in body
    listed = bool(re.search(rf"<version>{re.escape(version)}</version>", body))
    listed = listed or version == release_of(body)
    release = (re.search(r"<release>([^<]*)</release>", summary_body or "") or [None, "NA"])[1]
    latest = (re.search(r"<latest>([^<]*)</latest>", summary_body or "") or [None, "NA"])[1]
    summary = f"release={release} latest={latest} version_listed={listed}"
    if parse_error:
        summary += " parse=failed"
    statuses = {"exact": exact_status, "summary": summary_status}
    extra = {"probe_errors": _probe_errors((urls["exact"], exact_status, exact_body),
                                           (urls["summary"], summary_status, summary_body)),
             "registry_release": release, "statuses": statuses,
             "summary_parse_error": parse_error}
    return exact_status, listed, summary, extra, summary_status


def _pypi_verdict(fetch, urls, version):
    exact_status, exact_body = fetch(urls["exact"])
    summary_status, summary_body = fetch(urls["summary"])  # noqa: F841
    try:
        data = json.loads(summary_body or "{}")
        summary_parse_error = False
    except json.JSONDecodeError:
        data, summary_parse_error = {}, True
    releases = data.get("releases") or {}
    listed = version in releases
    info_version = "NA" if summary_parse_error else (data.get("info") or {}).get("version", "NA")
    yanked_reasons = sorted({f.get("yanked_reason") or "yanked"
                             for f in (releases.get(version) or []) if f.get("yanked")})
    files, parse_error = [], False
    if exact_status in (200, 206):
        try:
            files = (json.loads(exact_body or "{}").get("urls")) or []
        except json.JSONDecodeError:
            parse_error = True
    elif classify_status(exact_status) == "absent":
        files = [f for f in (releases.get(version) or []) if isinstance(f, dict)]
    if files and all(f.get("yanked") for f in files):
        yanked_reasons = sorted({f.get("yanked_reason") or "yanked" for f in files})
    usable = [f for f in files if not f.get("yanked") and f.get("url")]
    download_status = 0
    if usable:
        # "at least one installable distribution", not "the JSON answered".
        download_status = min((probe_download(fetch, f["url"]) for f in usable),
                              key=lambda c: (classify_status(c) != "ok",))
    elif parse_error:
        download_status = 0
    summary = (f"info.version={info_version} version_listed={listed} "
               f"distributions={len(usable)} download={'-' if not usable else download_status}")
    if parse_error or summary_parse_error:
        summary += " parse=failed"
    errors = _probe_errors((urls["exact"], exact_status, exact_body),
                           (urls["summary"], summary_status, summary_body))
    extra = {"yanked": bool(yanked_reasons) and not usable,
             "yanked_reason": ";".join(yanked_reasons),
             "probe_errors": _probe_errors((urls["exact"], exact_status, exact_body),
                                           (urls["summary"], summary_status, summary_body)),
             "registry_release": info_version,
             "statuses": {"exact": exact_status, "summary": summary_status,
                          "download": download_status if usable else None},
             "parse_error": parse_error or summary_parse_error,
             "summary_parse_error": summary_parse_error,
             "distributions": len(usable),
             "no_distribution": bool(usable) is False and not parse_error
                                    and classify_status(exact_status) == "ok"}
    return exact_status, listed, summary, extra, summary_status


def _goproxy_verdict(fetch, urls, version):
    exact_status, exact_body = fetch(urls["exact"])
    summary_status, summary_body = fetch(urls["summary"])
    entries = [normalize_version(x) for x in re.split(r"\s+", (summary_body or "").strip()) if x]
    entries = [x for x in entries if x]
    listed = version in entries
    latest_status, latest_body = fetch(urls["latest"])
    latest = "NA"
    if classify_status(latest_status) == "ok":
        try:
            latest = normalize_version(json.loads(latest_body or "{}").get("Version", "")) or "NA"
        except json.JSONDecodeError:
            latest = "NA"
    mod_status = fetch(urls["mod"])[0]
    zip_status = probe_download(fetch, urls["zip"])
    summary = (f"@latest={latest} version_listed={listed} mod={mod_status} "
               f"zip={zip_status} latest_read={classify_status(latest_status)}")
    extra = {"probe_errors": _probe_errors((urls["exact"], exact_status, exact_body),
                                           (urls["summary"], summary_status, summary_body),
                                           (urls["mod"], mod_status, ""),
                                           (urls["zip"], zip_status, "")),
             "registry_release": latest,
             "statuses": {"exact": exact_status, "summary": summary_status,
                          "mod": mod_status, "zip": zip_status, "latest": latest_status},
             "latest_readable": classify_status(latest_status) in ("ok", "absent")}
    return exact_status, listed, summary, extra, summary_status


VERDICT_READERS = {"java": _maven_verdict, "python": _pypi_verdict, "go": _goproxy_verdict}


def _probe_errors(*probes) -> str:
    """Transport failures are HTTP status 0 in this module; keep their text for the log."""
    parts = []
    for url, status, body in probes:
        if status == 0:
            detail = (body or "").strip()[:120] or "no response"
            parts.append(f"{url} -> {detail}")
    return "; ".join(parts)


def check_line(fetch, line: str, module: str, version: str) -> dict:
    """One advertised line, judged from independent readings that never mix up
    "absent", "read refused" and "could not be performed"."""
    urls = urls_for(line, module, version)
    exact_status, listed, summary, extra, summary_status = VERDICT_READERS[line](fetch, urls, version)
    # The registry's own "newest" field feeds the promotion floor elsewhere; a refused
    # read of it must not decide whether *this* version is downloadable.
    statuses = {k: v for k, v in (extra.get("statuses") or {}).items()
                if v is not None and k != "latest"}
    kinds = {k: classify_status(v) for k, v in statuses.items()}
    probe_errors = extra.get("probe_errors", "")
    refused = sorted(k for k, v in kinds.items() if v == "refused")
    missing = sorted(k for k, v in kinds.items() if v == "transport")
    resolvable = exact_status in (200, 206)
    if missing:
        verdict = "unverifiable"
        reason = f"probe could not be performed ({', '.join(missing)}), so absence is not claimed: {probe_errors}"
    elif refused:
        verdict = "unreadable"
        reason = (f"a read was refused or failed server-side ({', '.join(f'{k}={statuses[k]}' for k in refused)}); "
                  "this is not evidence the artifact is missing - fix the read (token, rate limit) and re-run")
    elif extra.get("parse_error") or extra.get("summary_parse_error"):
        verdict = "unreadable"
        reason = ("a listing body came back unparsable (truncated, HTML error page or "
                  "rate-limit page); refusing to read that as the version being absent")
    elif extra.get("yanked"):
        verdict = "yanked"
        reason = f"all files for this version are yanked ({extra.get('yanked_reason', 'yanked')})"
    elif extra.get("no_distribution"):
        verdict = "unavailable"
        reason = ("the release record exists but carries no installable distribution file "
                  f"({summary})")
    elif resolvable and [k for k, v in kinds.items() if v == "absent" and k != "exact"]:
        missing_files = sorted(k for k, v in kinds.items() if v == "absent" and k != "exact")
        verdict = "unavailable"
        reason = (f"the version is listed but these download endpoints answered HTTP 404: "
                  f"{', '.join(missing_files)} ({summary})")
    elif resolvable and not listed:
        verdict = "conflict"
        reason = "exact artifact is served but the unfiltered summary does not list the version"
    elif (not resolvable) and listed:
        verdict = "conflict"
        reason = "the unfiltered summary lists the version but the exact artifact is not served"
    elif resolvable and all(v == "ok" for v in kinds.values()):
        verdict = "available"
        reason = "exact artifact, download endpoints and the unfiltered summary all agree"
    else:
        verdict = "unavailable"
        reason = f"exact artifact is HTTP {exact_status} and the summary does not list the version ({summary})"
    return {
        "line": line,
        "module": module,
        "version": version,
        "coordinate": urls["coordinate"],
        "exact_url": urls["exact"],
        "exact_status": exact_status,
        "summary_url": urls["summary"],
        "summary_status": summary_status,
        "probe_errors": probe_errors,
        "summary": summary,
        "registry_release": extra.get("registry_release", ""),
        "statuses": statuses,
        "verdict": verdict,
        "reason": reason,
    }


def parse_lines(spec: str) -> list:
    """Reject empty or unknown coordinate lists. `--lines ','` must not mean 'check nothing'."""
    known = set(LINES["catalog"]) | set(LINES["common"])
    items = [x.strip().lower() for x in (spec or "").split(",")]
    items = [x for x in items if x]
    if not items:
        raise ValueError(f"lines must name at least one coordinate, got {spec!r}")
    unknown = [x for x in items if x not in known]
    if unknown:
        raise ValueError(f"unknown line(s) {unknown}; expected a subset of {sorted(known)}")
    out = []
    for x in items:
        if x not in out:
            out.append(x)
    return out


def gate(fetch, module: str, version: str, lines) -> dict:
    """Advertised lines must all be available; anything else fails closed."""
    if not lines:
        raise ValueError("lines must name at least one coordinate")
    unknown = [x for x in lines if x not in LINES[module]]
    if unknown:
        raise ValueError(f"line(s) {unknown} are not coordinates of module {module!r}")
    checks = [check_line(fetch, line, module, version) for line in lines]
    blocking = [c for c in checks if c["verdict"] != "available"]
    return {
        "module": module,
        "version": version,
        "lines": list(lines),
        "ok": not blocking,
        "checks": checks,
        "blocking": [f"{c['line']}:{c['verdict']}" for c in blocking],
        # Informational only. The promotion decision uses registry_floor(), which reads
        # every registry of the module regardless of how narrow `lines` was made.
        "newest_stable": "",
    }


def registry_floor(fetch, module: str) -> dict:
    """The newest *stable* version each registry of this module names.

    Kept separate from gate(): narrowing `lines` may be legitimate for a partial
    backfill, but it must never narrow the floor that decides whether this version is
    allowed to hold Latest. A read that was refused or impossible makes the floor
    unreadable, and an unreadable floor means "do not promote".
    """
    values, problems = {}, []
    java = LINES[module]["java"]
    maven_url = f"{MAVEN_BASE}/{java['group_path']}/{java['artifact_id']}/maven-metadata.xml"
    status, body = fetch(maven_url)
    kind = classify_status(status)
    if kind == "ok":
        if "<metadata" not in (body or ""):
            problems.append("maven-metadata=unparsable")
        else:
            name = normalize_version(release_of(body))
            if name and "-" not in name:
                values["maven"] = name
    elif kind != "absent":
        problems.append(f"maven-metadata={status or 'transport'}")

    package = LINES[module]["python"]["package"]
    pypi_url = f"{PYPI_BASE}/{package}/json"
    status, body = fetch(pypi_url)
    kind = classify_status(status)
    if kind == "ok":
        try:
            info_version = (json.loads(body or "{}").get("info") or {}).get("version", "")
        except json.JSONDecodeError:
            info_version = ""
            problems.append("pypi-json=unparsable")
        name = normalize_version(info_version)
        if info_version and not name:
            problems.append("pypi-json=unparsable-version")
        elif name and "-" not in name:
            values["pypi"] = name
    elif kind != "absent":
        problems.append(f"pypi-json={status or 'transport'}")

    go_path = f"{GO_MODULE_ROOT}/{LINES[module]['go']['suffix']}"
    latest_url = f"{GOPROXY_BASE}/{go_path}/@latest"
    status, body = fetch(latest_url)
    kind = classify_status(status)
    if kind == "ok":
        try:
            raw = json.loads(body or "{}").get("Version", "")
        except json.JSONDecodeError:
            raw = ""
            problems.append("goproxy-latest=unparsable")
        name = normalize_version(raw)
        if raw and not name:
            problems.append("goproxy-latest=unparsable-version")
        elif name and "-" not in name:
            values["goproxy"] = name
    elif kind != "absent":
        problems.append(f"goproxy-latest={status or 'transport'}")

    newest = max(values.items(), key=lambda kv: semver_key(kv[1]))[1] if values else ""
    return {
        "module": module,
        "readable": not problems,
        "newest_stable": newest,
        "sources": values,
        "problems": problems,
    }


def plan(info: dict, gate_result: dict, promote_latest: bool, state: dict,
         floor: dict = None) -> dict:
    """Decide the gh release invocation and how the Latest slot is treated.

    Four outcomes for the slot:
      promote  -> --latest=true
      demote   -> --latest=false   (pre-release or not the product line: it must leave the slot)
      keep     -> edit omits --latest; create passes --latest=false
                  (an explicit false on an edit would *write* make_latest=false to the API,
                   which is not the same as leaving the slot alone)
      skip     -> the gate refused, nothing runs
    """
    reasons = []
    tag, version, prerelease = info["tag"], info["version"], info["prerelease"]
    if not gate_result.get("ok"):
        reasons.append("artifact gate failed for: " + ", ".join(gate_result.get("blocking", [])))
        return {"action": "skip", "prerelease": prerelease, "latest": "skip",
                "reasons": reasons, "gh_args": []}

    release_exists = bool(state.get("release_exists"))
    action = "edit" if release_exists else "create"
    gh_args = ["release", action, tag, "--title", tag]
    if release_exists:
        gh_args += ["--prerelease=" + ("true" if prerelease else "false")]
    else:
        gh_args += ["--verify-tag"]
        if prerelease:
            gh_args += ["--prerelease=true"]

    if prerelease:
        decision = "demote"
        reasons.append("pre-release version must not hold Latest (RELEASING.md 6)")
    elif not info["latest_owner"]:
        decision = "demote"
        reasons.append("not the product line tag: it must not hold Latest (RELEASING.md 3 and 6)")
    elif not promote_latest:
        decision = "keep"
        reasons.append("backfill default: the Latest slot is left as it is")
    else:
        floors = []
        unreadable = []
        current = (state.get("current_latest") or "").strip()
        if state.get("current_latest_known"):
            if current:
                floors.append(("current Latest", normalize_version(version_of(current))))
        else:
            unreadable.append("the repository's current Latest could not be read")
        newest = (floor or {}).get("newest_stable") or ""
        if floor is None or not floor.get("readable", False):
            unreadable.append("the registry newest stable version could not be read"
                              + (f" ({', '.join(floor.get('problems', []))})" if floor else ""))
        elif newest:
            floors.append(("registry newest", normalize_version(newest)))
        if unreadable:
            decision = "keep"
            for problem in unreadable:
                reasons.append(f"promotion refused: {problem}; refusing to guess a floor")
        else:
            target_key = semver_key(version)
            blockers = [f"{label} {value}" for label, value in floors
                        if value and target_key < semver_key(value)]
            if blockers:
                decision = "keep"
                reasons.append("promotion refused: target " + version + " is older than "
                               + ", ".join(blockers))
            else:
                decision = "promote"
                reasons.append("promotion allowed ("
                               + (", ".join(f"{label} {value}" for label, value in floors)
                                  or "no version floor reported") + ")")

    if decision == "promote":
        gh_args += ["--latest=true"]
    elif decision == "demote":
        gh_args += ["--latest=false"]
    elif action == "create":
        gh_args += ["--latest=false"]
    # decision == "keep" on an existing record: the --latest argument is omitted on purpose.
    return {"action": action, "prerelease": prerelease, "latest": decision,
            "reasons": reasons, "gh_args": gh_args}


def advertised_lines(info: dict, body: str) -> list:
    """Which language lines a notes body actually claims, by coordinate string."""
    found = []
    for line, spec in LINES[info["module"]].items():
        coord = spec.get("coordinate", "")
        if coord and coord in body:
            found.append(line)
    return found


def notes_body(info: dict, tag: str, notes_dir: str = "release-notes",
               repo: str = "aliyun/aliyun-odps-openapi-sdk",
               branch: str = "develop", lines=None) -> dict:
    """Prepared file when present (leading note stripped), placeholder otherwise.

    The body may only advertise coordinates the gate confirmed: a three-language note
    cannot ride a Go-only gate check.
    """
    path = f"{notes_dir}/{info['flat']}.md"
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        if text.startswith("<!--"):
            _, _, rest = text.partition("-->")
            text = rest.lstrip("\n")
        if lines is not None:
            claimed = advertised_lines(info, text)
            extra = [line for line in claimed if line not in lines]
            if extra:
                raise ValueError(
                    f"{path} advertises {extra} but only {lines} were checked; "
                    "either gate those lines too or use a body that matches the scope")
        return {"source": "prepared", "path": path, "body": text,
                "advertised": advertised_lines(info, text)}
    if lines:
        rows = [f"- [{LINES[info['module']][line]['coordinate']}](https://github.com/{repo}"
                f"/blob/{branch}/{'catalog-api' if info['module'] == 'catalog' else 'common'}/CHANGELOG.md)"
                for line in lines]
    else:
        rows = [f"- {info['module']}/CHANGELOG.md"]
    body = (
        f"## {tag}\n\n"
        "Recorded after the artifact gate confirmed the advertised coordinates resolve.\n\n"
        f"No prepared notes file was found at {notes_dir}/{info['flat']}.md. Changes are listed in:\n"
        + "\n".join(rows) + "\n"
    )
    return {"source": "generated", "path": "", "body": body,
            "advertised": list(lines or [])}


API_BASE = "https://api.github.com"


def api_get(path: str, timeout: int = 30):
    """Authenticated GitHub read. Never called by the unit tests (they inject a reader)."""
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    headers = {"User-Agent": "release-record-state/1", "Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    request = urllib.request.Request(API_BASE + path, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read(8192).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, ""
    except (OSError, urllib.error.URLError) as exc:
        return 0, f"transport-error: {exc}"


def read_state(api, repo: str, tag: str) -> dict:
    """Does this tag already have a release object, and what holds Latest?

    Only a confirmed 404 counts as absent. A 403 (a step without a token lands here),
    a rate limit, a 5xx, a dead connection or an unparsable body marks the state
    unreadable so the workflow stops instead of planning an edit as if it were a create.
    """
    problems = []
    status, _ = api(f"/repos/{repo}/releases/tags/{tag}")
    kind = classify_status(status)
    if kind == "ok":
        exists, exists_known = True, True
    elif kind == "absent":
        exists, exists_known = False, True
    else:
        exists, exists_known = False, False
        problems.append(f"release lookup for {tag} returned {status or 'transport failure'}")

    status2, body2 = api(f"/repos/{repo}/releases/latest")
    kind2 = classify_status(status2)
    if kind2 == "ok":
        try:
            current = (json.loads(body2 or "{}").get("tag_name") or "").strip()
        except json.JSONDecodeError:
            current = ""
        current_known = bool(current)
        if not current_known:
            problems.append("the latest release response carried no tag_name")
    elif kind2 == "absent":
        current, current_known = "", True          # repository has no release objects yet
    else:
        current, current_known = "", False
        problems.append(f"latest lookup returned {status2 or 'transport failure'}")

    return {"ok": not problems, "release_exists": exists,
            "release_exists_known": exists_known, "current_latest": current,
            "current_latest_known": current_known,
            "lookup_statuses": {"release": status, "latest": status2},
            "problems": problems}


def _emit(pairs) -> None:
    """Append key=value to GITHUB_OUTPUT when the workflow set one."""
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        for key, value in pairs:
            handle.write(f"{key}={value}\n")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    p_classify = commands.add_parser("classify")
    p_classify.add_argument("--tag", required=True)

    p_state = commands.add_parser("state")
    p_state.add_argument("--tag", required=True)
    p_state.add_argument("--repo", default="aliyun/aliyun-odps-openapi-sdk")
    p_state.add_argument("--out", default="")

    p_floor = commands.add_parser("floor")
    p_floor.add_argument("--module", required=True, choices=sorted(LINES))
    p_floor.add_argument("--out", default="")

    p_gate = commands.add_parser("gate")
    p_gate.add_argument("--module", required=True, choices=sorted(LINES))
    p_gate.add_argument("--version", required=True)
    p_gate.add_argument("--lines", default="java,python,go")
    p_gate.add_argument("--out", default="")
    p_gate.add_argument("--report-only", action="store_true")

    p_notes = commands.add_parser("notes")
    p_notes.add_argument("--tag", required=True)
    p_notes.add_argument("--notes-dir", default="release-notes")
    p_notes.add_argument("--repo", default="aliyun/aliyun-odps-openapi-sdk")
    p_notes.add_argument("--branch", default="develop")
    p_notes.add_argument("--out", default="")
    p_notes.add_argument("--lines", default="")

    p_plan = commands.add_parser("plan")
    p_plan.add_argument("--tag", required=True)
    p_plan.add_argument("--promote-latest", action="store_true")
    p_plan.add_argument("--gate-json", default="")
    p_plan.add_argument("--state-json", default="")
    p_plan.add_argument("--floor-json", default="")
    args = parser.parse_args(argv)

    if args.command == "classify":
        info = classify(args.tag)
        print(json.dumps(info))
        _emit([(k, ("true" if v else "false") if isinstance(v, bool) else v)
               for k, v in info.items()])
        return 0

    if args.command == "state":
        result = read_state(api_get, args.repo, args.tag)
        print(json.dumps(result, indent=1))
        if args.out:
            with open(args.out, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(result))
        _emit([("release_exists", "true" if result["release_exists"] else "false"),
               ("current_latest", result["current_latest"]),
               ("current_latest_known", "true" if result["current_latest_known"] else "false")])
        if not result["ok"]:
            for problem in result["problems"]:
                print(f"[state] {problem}", file=sys.stderr)
            return 4
        return 0

    if args.command == "floor":
        result = registry_floor(http_get, args.module)
        print(json.dumps(result, indent=1))
        if args.out:
            with open(args.out, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(result))
        _emit([("floor_newest", result["newest_stable"]),
               ("floor_readable", "true" if result["readable"] else "false")])
        for problem in result["problems"]:
            print(f"[floor] {problem}", file=sys.stderr)
        return 0

    if args.command == "gate":
        try:
            lines = parse_lines(args.lines)
        except ValueError as exc:
            print(f"[gate] {exc}", file=sys.stderr)
            return 2
        result = gate(http_get, args.module, args.version, lines)
        print(json.dumps(result, indent=1))
        if args.out:
            with open(args.out, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(result))
        for check in result["checks"]:
            print(f"[gate] {check['line']:6s} {check['verdict']:12s} {check['coordinate']} "
                  f"exact={check['exact_status']} {check['summary']} :: {check['reason']}",
                  file=sys.stderr)
        _emit([("gate", "ok" if result["ok"] else "fail"),
               ("blocking", ",".join(result["blocking"]))])
        if args.report_only:
            return 0
        return 0 if result["ok"] else 2

    if args.command == "notes":
        info = classify(args.tag)
        try:
            lines = parse_lines(args.lines) if args.lines else None
        except ValueError as exc:
            print(f"[notes] {exc}", file=sys.stderr)
            return 2
        try:
            result = notes_body(info, args.tag, args.notes_dir, args.repo, args.branch, lines)
        except ValueError as exc:
            print(f"[notes] {exc}", file=sys.stderr)
            return 5
        if args.out:
            with open(args.out, "w", encoding="utf-8") as handle:
                handle.write(result["body"])
        print(json.dumps({"source": result["source"], "path": result["path"],
                          "advertised": result["advertised"],
                          "body_bytes": len(result["body"])}))
        _emit([("notes_source", result["source"])])
        return 0

    if args.command == "plan":
        info = classify(args.tag)
        def _load(path):
            if not path:
                return None
            with open(path, encoding="utf-8") as handle:
                return json.load(handle)
        gate_result = _load(args.gate_json) or {"ok": False, "blocking": ["gate-json-missing"]}
        state = _load(args.state_json) or {"ok": False, "release_exists_known": False,
                                           "current_latest_known": False}
        floor = _load(args.floor_json)
        if not state.get("release_exists_known") or not state.get("ok"):
            print(json.dumps({"action": "skip", "prerelease": info["prerelease"],
                              "latest": "skip", "reasons": ["state was not read cleanly: "
                              + ", ".join(state.get("problems", ["state-json-missing"]))],
                              "gh_args": []}, indent=1))
            _emit([("action", "skip"), ("latest", "skip"), ("gh_args", "")])
            return 4
        result = plan(info, gate_result, args.promote_latest, state, floor)
        print(json.dumps(result, indent=1))
        for reason in result["reasons"]:
            print(f"[plan] {reason}", file=sys.stderr)
        _emit([("action", result["action"]), ("latest", result["latest"]),
               ("gh_args", " ".join(result["gh_args"]))])
        return 0 if result["action"] != "skip" else 3

    return 2


if __name__ == "__main__":
    sys.exit(main())
