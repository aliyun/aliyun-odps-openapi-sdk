#!/usr/bin/env python3
"""Offline tests for release_record.py: no network, nothing is written to GitHub.

Kept next to the workflow so the `self-check` job runs them before any write step.
The cases marked (review) are the counter-examples the 11-27 review produced; they are
here so a regression cannot pass by reading an empty filter as "does not exist".
"""
import json
import os
import tempfile
import unittest

import release_record as rr

MAVEN, PYPI, GOPROXY = rr.MAVEN_BASE, rr.PYPI_BASE, rr.GOPROXY_BASE
API = rr.API_BASE
CAT = "com/aliyun/odps/catalog-api"
COM = "com/aliyun/odps/openapi"
GO_CATALOG = "github.com/aliyun/aliyun-odps-openapi-sdk/catalog-api/go"
GO_COMMON = "github.com/aliyun/aliyun-odps-openapi-sdk/common/go"


def maven_metadata(versions, release):
    body = f"<metadata><versioning><latest>{release}</latest><release>{release}</release><versions>"
    return body + "".join(f"<version>{v}</version>" for v in versions) + "</versions></versioning></metadata>"


def pypi_package(info_version, releases):
    """releases: {version: [(yanked, reason), ...]}"""
    return json.dumps({
        "info": {"version": info_version},
        "releases": {v: [{"yanked": y, "yanked_reason": r,
                          "url": f"https://files.pythonhosted.org/d/{v}/pkg-{v}.whl"}
                         for y, r in files]
                     for v, files in releases.items()},
    })


def pypi_version(files):
    return json.dumps({"urls": [{"yanked": y, "yanked_reason": r, "url": u}
                                for y, r, u in files]})


def goproxy_list(*versions):
    return "\n".join(versions)


class Fetch:
    """Stubbed registry reader. Unknown URL -> 404: a missing fixture is a missing artifact.

    Mirrors the real signature so probes (HEAD / ranged GET) are exercised too.
    """

    def __init__(self, pages, overrides=None):
        self.pages = dict(pages)
        self.overrides = dict(overrides or {})

    def __call__(self, url, timeout=30, method="GET", headers=None):
        if url in self.overrides:
            return self.overrides[url], ""
        if url not in self.pages:
            return 404, ""
        if method == "HEAD":
            return 200, ""
        return 200, self.pages[url]


class Api:
    """Stubbed GitHub API reader."""

    def __init__(self, codes, bodies=None):
        self.codes = dict(codes)
        self.bodies = dict(bodies or {})

    def __call__(self, path, timeout=30):
        code = self.codes.get(path, 404)
        return code, self.bodies.get(path, "")


def catalog_pages(version="0.4.0", newest="0.4.0", go_latest="v0.4.0", lines=("java", "python", "go")):
    """Everything advertised as published for one catalog version."""
    pages = {}
    if "java" in lines:
        pages[f"{MAVEN}/{CAT}/{version}/catalog-api-{version}.jar"] = ""
        pages[f"{MAVEN}/{CAT}/maven-metadata.xml"] = maven_metadata(
            sorted({version, newest}), newest)
    if "python" in lines:
        wheel = f"https://files.pythonhosted.org/d/{version}/pyodps_catalog-{version}-py3-none-any.whl"
        pages[f"{PYPI}/pyodps_catalog/{version}/json"] = pypi_version([(False, None, wheel)])
        pages[f"{PYPI}/pyodps_catalog/json"] = pypi_package(newest, {version: [(False, None)]})
        pages[wheel] = "binary"
    if "go" in lines:
        pages[f"{GOPROXY}/{GO_CATALOG}/@v/v{version}.info"] = json.dumps({"Version": f"v{version}"})
        pages[f"{GOPROXY}/{GO_CATALOG}/@v/v{version}.mod"] = "module " + GO_CATALOG + "\n"
        pages[f"{GOPROXY}/{GO_CATALOG}/@v/v{version}.zip"] = "zipstream"
        pages[f"{GOPROXY}/{GO_CATALOG}/@v/list"] = goproxy_list(*[f"v{v}" for v in sorted({version, newest})])
        pages[f"{GOPROXY}/{GO_CATALOG}/@latest"] = json.dumps({"Version": go_latest})
    return pages


class Classify(unittest.TestCase):
    def test_line_prefix_hyphen_is_not_a_prerelease(self):
        info = rr.classify("catalog-v0.4.0")
        self.assertEqual((info["module"], info["line"], info["version"]), ("catalog", "java", "0.4.0"))
        self.assertFalse(info["prerelease"])
        self.assertTrue(info["primary"])
        self.assertTrue(info["latest_owner"])

    def test_snapshot_suffix_is_a_prerelease(self):
        info = rr.classify("catalog-v0.5.0-SNAPSHOT")
        self.assertTrue(info["prerelease"])
        self.assertEqual(info["version"], "0.5.0-SNAPSHOT")

    def test_submodule_tags_are_not_carriers(self):
        for tag in ("catalog-api/go/v0.4.0", "common-py-v1.3.1", "catalog-py-v0.4.0"):
            info = rr.classify(tag)
            self.assertFalse(info["primary"], tag)
            self.assertFalse(info["latest_owner"], tag)

    def test_common_java_tag_carries_its_module_but_not_latest(self):
        info = rr.classify("common-v1.3.1")
        self.assertTrue(info["primary"])
        self.assertFalse(info["latest_owner"])

    def test_legacy_unprefixed_tag_is_rejected(self):
        with self.assertRaises(ValueError):
            rr.classify("v0.3.0-SNAPSHOT")

    def test_normalize_version_handles_both_prefix_styles(self):
        # review: the old regex dropped "v0.5.0" from the floor and let 0.4.0 promote.
        self.assertEqual(rr.normalize_version("v0.5.0"), "0.5.0")
        self.assertEqual(rr.normalize_version("0.5.0"), "0.5.0")
        self.assertEqual(rr.normalize_version("NA"), "")
        self.assertEqual(rr.normalize_version(""), "")
        self.assertEqual(rr.version_of("v0.3.0-SNAPSHOT"), "0.3.0-SNAPSHOT")


class Emits(unittest.TestCase):
    """The workflow consumes GITHUB_OUTPUT key=value pairs, so flags must be real flags."""

    def test_classify_emits_prerelease_false_for_a_stable_tag(self):
        # Caught while reading back this round's dry-run: the emit helper returned the
        # string "true" for a False boolean, so the step output would have lied.
        with tempfile.TemporaryDirectory() as td:
            out = os.path.join(td, "github_output")
            os.environ["GITHUB_OUTPUT"] = out
            try:
                self.assertEqual(rr.main(["classify", "--tag", "catalog-v0.4.0"]), 0)
                pairs = dict(line.strip().split("=", 1) for line in open(out, encoding="utf-8"))
            finally:
                del os.environ["GITHUB_OUTPUT"]
        self.assertEqual(pairs["prerelease"], "false")
        self.assertEqual(pairs["latest_owner"], "true")
        self.assertEqual(pairs["module"], "catalog")
        self.assertEqual(pairs["version"], "0.4.0")

    def test_classify_emits_prerelease_true_for_a_snapshot(self):
        with tempfile.TemporaryDirectory() as td:
            out = os.path.join(td, "github_output")
            os.environ["GITHUB_OUTPUT"] = out
            try:
                rr.main(["classify", "--tag", "catalog-v0.5.0-SNAPSHOT"])
                pairs = dict(line.strip().split("=", 1) for line in open(out, encoding="utf-8"))
            finally:
                del os.environ["GITHUB_OUTPUT"]
        self.assertEqual(pairs["prerelease"], "true")


class Lines(unittest.TestCase):
    def test_empty_and_unknown_are_rejected(self):
        # review: `--lines ','` used to yield checks=[] and exit 0.
        for spec in ("", ",", ",,", "  "):
            with self.assertRaises(ValueError, msg=spec):
                rr.parse_lines(spec)
        with self.assertRaises(ValueError):
            rr.parse_lines("java,rust")

    def test_duplicates_are_collapsed(self):
        self.assertEqual(rr.parse_lines("go, go,java"), ["go", "java"])

    def test_gate_refuses_empty_list(self):
        with self.assertRaises(ValueError):
            rr.gate(Fetch(catalog_pages()), "catalog", "0.4.0", [])


class Gate(unittest.TestCase):
    def test_all_three_lines_available(self):
        result = rr.gate(Fetch(catalog_pages()), "catalog", "0.4.0", ["java", "python", "go"])
        self.assertTrue(result["ok"], result["blocking"])
        self.assertEqual([c["verdict"] for c in result["checks"]], ["available"] * 3)

    def test_tag_exists_but_maven_publish_failed(self):
        # review case 1: tag present, artifact absent.
        pages = catalog_pages()
        pages.pop(f"{MAVEN}/{CAT}/0.4.0/catalog-api-0.4.0.jar")
        pages[f"{MAVEN}/{CAT}/maven-metadata.xml"] = maven_metadata(["0.3.1"], "0.3.1")
        result = rr.gate(Fetch(pages), "catalog", "0.4.0", ["java", "python", "go"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["blocking"], ["java:unavailable"])
        java = result["checks"][0]
        self.assertEqual(java["exact_status"], 404)          # a real HTTP answer
        self.assertIn("release=0.3.1", java["summary"])      # plus the unfiltered field

    def test_one_language_line_missing(self):
        pages = catalog_pages()
        pages.pop(f"{PYPI}/pyodps_catalog/0.4.0/json")
        pages[f"{PYPI}/pyodps_catalog/json"] = pypi_package("0.3.1", {"0.3.1": [(False, None)]})
        result = rr.gate(Fetch(pages), "catalog", "0.4.0", ["java", "python", "go"])
        self.assertEqual(result["blocking"], ["python:unavailable"])
        self.assertEqual([c["verdict"] for c in result["checks"]],
                         ["available", "unavailable", "available"])

    def test_conflict_is_not_reported_as_missing(self):
        pages = catalog_pages()
        pages.pop(f"{GOPROXY}/{GO_CATALOG}/@v/v0.4.0.info")
        result = rr.gate(Fetch(pages), "catalog", "0.4.0", ["java", "python", "go"])
        self.assertEqual(result["blocking"], ["go:conflict"])
        self.assertIn("unfiltered summary lists the version", result["checks"][2]["reason"])

    def test_yanked_version_is_not_advertisable(self):
        pages = catalog_pages()
        wheel = f"https://files.pythonhosted.org/d/0.4.0/pyodps_catalog-0.4.0-py3-none-any.whl"
        pages[f"{PYPI}/pyodps_catalog/0.4.0/json"] = pypi_version([(True, "Use 0.3.0 instead", wheel)])
        result = rr.gate(Fetch(pages), "catalog", "0.4.0", ["python"])
        self.assertEqual(result["blocking"], ["python:yanked"])

    def test_probe_failure_is_not_reported_as_missing(self):
        # This box hits it for real: proxy.golang.org is unreachable.
        broken = f"{GOPROXY}/{GO_CATALOG}/@v/v0.4.0.info"
        pages = catalog_pages()
        del pages[broken]
        result = rr.gate(Fetch(pages, {broken: 0}), "catalog", "0.4.0", ["go"])
        self.assertEqual(result["blocking"], ["go:unverifiable"])
        self.assertIn("absence is not claimed", result["checks"][0]["reason"])
        self.assertNotIn("not published", json.dumps(result))

    def test_refused_read_is_not_reported_as_absent(self):
        # review case 1: a 403 must stop the run, not read as "no release"/"no artifact".
        result = rr.gate(Fetch(catalog_pages("0.3.1"), {f"{MAVEN}/{CAT}/0.3.1/catalog-api-0.3.1.jar": 403}),
                         "catalog", "0.3.1", ["java"])
        self.assertEqual(result["blocking"], ["java:unreadable"])
        self.assertIn("not evidence the artifact is missing", result["checks"][0]["reason"])

    def test_pypi_needs_a_usable_distribution(self):
        # review case 2: JSON 200 alone is not "installable".
        pages = catalog_pages()
        pages[f"{PYPI}/pyodps_catalog/0.4.0/json"] = json.dumps({"urls": []})
        result = rr.gate(Fetch(pages), "catalog", "0.4.0", ["python"])
        self.assertEqual(result["blocking"], ["python:unavailable"])

    def test_pypi_unparsable_body_is_unreadable(self):
        pages = catalog_pages()
        pages[f"{PYPI}/pyodps_catalog/0.4.0/json"] = "<html>rate limited</html>"
        result = rr.gate(Fetch(pages), "catalog", "0.4.0", ["python"])
        self.assertEqual(result["blocking"], ["python:unreadable"])

    def test_go_module_download_is_checked_not_only_the_tag(self):
        # review case 2: `.info` alone proves indexing, not download.
        refused = f"{GOPROXY}/{GO_CATALOG}/@v/v0.4.0.zip"
        pages = catalog_pages()
        del pages[refused]
        result = rr.gate(Fetch(pages, {refused: 403}), "catalog", "0.4.0", ["go"])
        self.assertEqual(result["blocking"], ["go:unreadable"])
        pages2 = catalog_pages()
        del pages2[refused]
        result2 = rr.gate(Fetch(pages2), "catalog", "0.4.0", ["go"])
        self.assertEqual(result2["blocking"], ["go:unavailable"])

    def test_go_mod_endpoint_also_required(self):
        pages = catalog_pages()
        del pages[f"{GOPROXY}/{GO_CATALOG}/@v/v0.4.0.mod"]
        result = rr.gate(Fetch(pages), "catalog", "0.4.0", ["go"])
        self.assertEqual(result["blocking"], ["go:unavailable"])

    def test_common_1_3_2_is_go_only(self):
        pages = {
            f"{GOPROXY}/{GO_COMMON}/@v/v1.3.2.info": "",
            f"{GOPROXY}/{GO_COMMON}/@v/v1.3.2.mod": "module " + GO_COMMON + "\n",
            f"{GOPROXY}/{GO_COMMON}/@v/v1.3.2.zip": "zip",
            f"{GOPROXY}/{GO_COMMON}/@v/list": goproxy_list("v1.3.0", "v1.3.1", "v1.3.2"),
            f"{GOPROXY}/{GO_COMMON}/@latest": json.dumps({"Version": "v1.3.2"}),
            f"{MAVEN}/{COM}/maven-metadata.xml": maven_metadata(["1.3.0", "1.3.1"], "1.3.1"),
            f"{PYPI}/maxcompute_tea_openapi/json": pypi_package("1.3.1", {"1.3.1": [(False, None)]}),
        }
        full = rr.gate(Fetch(pages), "common", "1.3.2", ["java", "python", "go"])
        self.assertEqual(full["blocking"], ["java:unavailable", "python:unavailable"])
        self.assertTrue(rr.gate(Fetch(pages), "common", "1.3.2", ["go"])["ok"])


    def test_unparsable_listing_is_not_read_as_absent(self):
        # Live case from 12-03: a truncated body used to make the unfiltered summary
        # look like it did not list the version (conflict). An unreadable listing is not
        # evidence about existence.
        pages = catalog_pages()
        pages[f"{MAVEN}/{CAT}/maven-metadata.xml"] = "<html>502 bad gateway</html>"
        result = rr.gate(Fetch(pages), "catalog", "0.4.0", ["java"])
        self.assertEqual(result["blocking"], ["java:unreadable"])
        self.assertIn("unparsable", result["checks"][0]["reason"])
        html_pages = catalog_pages()
        html_pages[f"{PYPI}/pyodps_catalog/json"] = "<html>rate limited</html>"
        result2 = rr.gate(Fetch(html_pages), "catalog", "0.4.0", ["python"])
        self.assertEqual(result2["blocking"], ["python:unreadable"])

    def test_floor_reports_unparsable_maven_metadata(self):
        pages = catalog_pages()
        pages[f"{MAVEN}/{CAT}/maven-metadata.xml"] = "<html>502</html>"
        floor = rr.registry_floor(Fetch(pages), "catalog")
        self.assertFalse(floor["readable"])
        self.assertIn("maven-metadata=unparsable", floor["problems"])


class Floor(unittest.TestCase):
    def test_v_prefixed_goproxy_latest_still_sets_the_floor(self):
        # review case 3: stub returns @latest = v0.5.0 while 0.4.0 is being recorded.
        pages = catalog_pages(go_latest="v0.5.0", newest="0.4.0")
        floor = rr.registry_floor(Fetch(pages), "catalog")
        self.assertTrue(floor["readable"], floor["problems"])
        self.assertEqual(floor["newest_stable"], "0.5.0")
        self.assertIn("goproxy", floor["sources"])
        result = rr.plan(rr.classify("catalog-v0.4.0"), {"ok": True, "blocking": []}, True,
                         {"release_exists": False, "current_latest": "v0.3.0-SNAPSHOT",
                          "current_latest_known": True}, floor)
        self.assertEqual(result["latest"], "keep")
        self.assertTrue(any("older than" in reason for reason in result["reasons"]))
        self.assertIn("--latest=false", result["gh_args"])   # create: slot must not be grabbed

    def test_unreadable_floor_refuses_promotion(self):
        # review case 3: a 503 on @latest used to be silently dropped.
        pages = catalog_pages()
        broken = f"{GOPROXY}/{GO_CATALOG}/@latest"
        del pages[broken]
        floor = rr.registry_floor(Fetch(pages, {broken: 503}), "catalog")
        self.assertFalse(floor["readable"])
        self.assertIn("goproxy-latest=503", floor["problems"])
        result = rr.plan(rr.classify("catalog-v0.4.0"), {"ok": True, "blocking": []}, True,
                         {"release_exists": False, "current_latest": "v0.3.0-SNAPSHOT",
                          "current_latest_known": True}, floor)
        self.assertEqual(result["latest"], "keep")
        self.assertTrue(any("could not be read" in reason for reason in result["reasons"]))

    def test_absent_endpoints_are_a_readable_empty_floor(self):
        floor = rr.registry_floor(Fetch({}), "catalog")   # every endpoint 404
        self.assertTrue(floor["readable"], floor["problems"])
        self.assertEqual(floor["newest_stable"], "")

    def test_floor_ignores_the_narrow_lines_scope(self):
        # review case 2: narrowing `lines` must not narrow the promotion floor.
        pages = catalog_pages(go_latest="v0.5.0")
        gate_go_only = rr.gate(Fetch(pages), "catalog", "0.4.0", ["go"])
        self.assertTrue(gate_go_only["ok"])
        floor = rr.registry_floor(Fetch(pages), "catalog")
        self.assertEqual(floor["newest_stable"], "0.5.0")


class State(unittest.TestCase):
    def test_confirmed_404s_mean_absent_and_no_release_objects(self):
        state = rr.read_state(Api({"/repos/x/y/releases/tags/catalog-v0.4.0": 404,
                                   "/repos/x/y/releases/latest": 404}), "x/y", "catalog-v0.4.0")
        self.assertTrue(state["ok"], state["problems"])
        self.assertFalse(state["release_exists"])
        self.assertEqual(state["current_latest"], "")
        self.assertTrue(state["current_latest_known"])

    def test_release_object_found(self):
        path = "/repos/x/y/releases/tags/catalog-v0.4.0"
        state = rr.read_state(Api({path: 200, "/repos/x/y/releases/latest": 200},
                                  {"/repos/x/y/releases/latest": json.dumps({"tag_name": "catalog-v0.4.0"})}),
                              "x/y", "catalog-v0.4.0")
        self.assertTrue(state["ok"])
        self.assertTrue(state["release_exists"])
        self.assertEqual(state["current_latest"], "catalog-v0.4.0")

    def test_forbidden_read_stops_instead_of_reporting_absent(self):
        # review case 1: without GH_TOKEN both lookups answer 403; the old step returned
        # exists=false and an empty Latest and carried on.
        state = rr.read_state(Api({"/repos/x/y/releases/tags/catalog-v0.4.0": 403,
                                   "/repos/x/y/releases/latest": 403}), "x/y", "catalog-v0.4.0")
        self.assertFalse(state["ok"])
        self.assertFalse(state["release_exists_known"])
        self.assertFalse(state["current_latest_known"])
        self.assertEqual(len(state["problems"]), 2)

    def test_rate_limited_latest_stops(self):
        state = rr.read_state(Api({"/repos/x/y/releases/tags/catalog-v0.4.0": 404,
                                   "/repos/x/y/releases/latest": 429}), "x/y", "catalog-v0.4.0")
        self.assertFalse(state["ok"])
        self.assertIn("429", state["problems"][0])

    def test_unparsable_latest_stops(self):
        state = rr.read_state(Api({"/repos/x/y/releases/tags/catalog-v0.4.0": 404,
                                   "/repos/x/y/releases/latest": 200},
                                  {"/repos/x/y/releases/latest": "not json"}), "x/y", "catalog-v0.4.0")
        self.assertFalse(state["ok"])

    def test_plan_will_not_run_on_unreadable_state(self):
        with tempfile.TemporaryDirectory() as td:
            gate_path, state_path = os.path.join(td, "g.json"), os.path.join(td, "s.json")
            open(gate_path, "w").write(json.dumps({"ok": True, "blocking": []}))
            open(state_path, "w").write(json.dumps({"ok": False, "release_exists_known": False,
                                                    "current_latest_known": False,
                                                    "problems": ["release lookup 403"]}))
            code = rr.main(["plan", "--tag", "catalog-v0.4.0", "--gate-json", gate_path,
                            "--state-json", state_path])
            self.assertEqual(code, 4)


class Plan(unittest.TestCase):
    OK_GATE = {"ok": True, "blocking": []}
    BAD_GATE = {"ok": False, "blocking": ["java:unavailable"]}
    KNOWN = {"release_exists": False, "current_latest": "v0.3.0-SNAPSHOT", "current_latest_known": True}
    FLOOR_040 = {"readable": True, "newest_stable": "0.4.0", "sources": {"maven": "0.4.0"}, "problems": []}

    def test_gate_failure_writes_nothing(self):
        result = rr.plan(rr.classify("catalog-v0.4.0"), self.BAD_GATE, True, self.KNOWN, self.FLOOR_040)
        self.assertEqual(result["action"], "skip")
        self.assertEqual(result["gh_args"], [])

    def test_newer_version_promotes_on_create(self):
        result = rr.plan(rr.classify("catalog-v0.4.0"), self.OK_GATE, True, self.KNOWN, self.FLOOR_040)
        self.assertEqual(result["latest"], "promote")
        self.assertIn("--latest=true", result["gh_args"])
        self.assertIn("--verify-tag", result["gh_args"])

    def test_backfill_default_omits_latest_on_edit(self):
        # review case 3: --latest=false on an edit *writes* make_latest=false; an edit
        # that must not touch the slot omits the parameter.
        state = {"release_exists": True, "current_latest": "catalog-v0.4.0", "current_latest_known": True}
        result = rr.plan(rr.classify("catalog-v0.4.0"), self.OK_GATE, False, state, self.FLOOR_040)
        self.assertEqual(result["action"], "edit")
        self.assertEqual(result["latest"], "keep")
        self.assertFalse(any("--latest" in arg for arg in result["gh_args"]))
        self.assertIn("--prerelease=false", result["gh_args"])

    def test_backfill_default_blocks_slot_on_create(self):
        result = rr.plan(rr.classify("catalog-v0.3.1"), self.OK_GATE, False, self.KNOWN,
                         {"readable": True, "newest_stable": "0.4.0", "sources": {}, "problems": []})
        self.assertEqual(result["latest"], "keep")
        self.assertIn("--latest=false", result["gh_args"])

    def test_older_than_current_latest_is_refused(self):
        state = {"release_exists": False, "current_latest": "catalog-v0.4.0", "current_latest_known": True}
        result = rr.plan(rr.classify("catalog-v0.3.1"), self.OK_GATE, True, state,
                         {"readable": True, "newest_stable": "0.4.0", "sources": {}, "problems": []})
        self.assertEqual(result["latest"], "keep")
        self.assertTrue(any("older than" in reason for reason in result["reasons"]))

    def test_re_recording_the_slot_holder_promotes(self):
        state = {"release_exists": True, "current_latest": "catalog-v0.4.0", "current_latest_known": True}
        result = rr.plan(rr.classify("catalog-v0.4.0"), self.OK_GATE, True, state, self.FLOOR_040)
        self.assertEqual(result["latest"], "promote")
        self.assertIn("--latest=true", result["gh_args"])

    def test_unreadable_current_latest_refuses_promotion(self):
        state = {"release_exists": False, "current_latest": "", "current_latest_known": False}
        result = rr.plan(rr.classify("catalog-v0.4.0"), self.OK_GATE, True, state, self.FLOOR_040)
        self.assertEqual(result["latest"], "keep")
        self.assertTrue(any("current Latest could not be read" in reason for reason in result["reasons"]))

    def test_prerelease_is_demoted(self):
        state = {"release_exists": True, "current_latest": "catalog-v0.5.0-SNAPSHOT",
                 "current_latest_known": True}
        result = rr.plan(rr.classify("catalog-v0.5.0-SNAPSHOT"), self.OK_GATE, True, state, self.FLOOR_040)
        self.assertEqual(result["latest"], "demote")
        self.assertIn("--latest=false", result["gh_args"])
        self.assertIn("--prerelease=true", result["gh_args"])

    def test_non_owner_line_is_demoted(self):
        result = rr.plan(rr.classify("common-v1.3.1"), self.OK_GATE, True,
                         {"release_exists": True, "current_latest": "catalog-v0.4.0",
                          "current_latest_known": True}, self.FLOOR_040)
        self.assertEqual(result["latest"], "demote")
        self.assertIn("--latest=false", result["gh_args"])

    def test_gate_failure_short_circuits_before_slot_logic(self):
        result = rr.plan(rr.classify("catalog-v0.4.0"), self.BAD_GATE, True, self.KNOWN, self.FLOOR_040)
        self.assertEqual(result["latest"], "skip")


class Notes(unittest.TestCase):
    def test_body_scope_must_match_the_gate(self):
        # review case 2: a three-language note cannot ride a Go-only gate.
        with tempfile.TemporaryDirectory() as td:
            body = ("# catalog-api 0.4.0\n\n"
                    "Java `com.aliyun.odps:catalog-api`, Python `pyodps_catalog`, "
                    "Go `github.com/aliyun/aliyun-odps-openapi-sdk/catalog-api/go`.\n")
            path = os.path.join(td, "catalog-v0.4.0.md")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(body)
            info = rr.classify("catalog-v0.4.0")
            self.assertEqual(rr.advertised_lines(info, body), ["java", "python", "go"])
            with self.assertRaises(ValueError):
                rr.notes_body(info, "catalog-v0.4.0", td, lines=["go"])
            result = rr.notes_body(info, "catalog-v0.4.0", td, lines=["java", "python", "go"])
            self.assertEqual(result["source"], "prepared")

    def test_prepared_file_header_is_stripped(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "catalog-v0.4.0.md")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("<!--\npreparation note\n-->\n\n# catalog-api 0.4.0\nbody\n")
            result = rr.notes_body(rr.classify("catalog-v0.4.0"), "catalog-v0.4.0", td, lines=[])
            self.assertTrue(result["body"].startswith("# catalog-api 0.4.0"))
            self.assertNotIn("preparation note", result["body"])

    def test_placeholder_lists_only_the_gated_lines(self):
        with tempfile.TemporaryDirectory() as td:
            result = rr.notes_body(rr.classify("common-v1.3.2"), "common-v1.3.2", td, lines=["go"])
            self.assertEqual(result["source"], "generated")
            self.assertIn(GO_COMMON, result["body"])
            self.assertNotIn("maxcompute_tea_openapi", result["body"])
            self.assertNotIn("common-go", result["body"] + "x")


class HttpShapes(unittest.TestCase):
    """HEAD-then-ranged-GET behaviour of the download probe, with a stubbed transport."""

    def test_head_ok_short_circuits(self):
        calls = []

        def fetch(url, timeout=30, method="GET", headers=None):
            calls.append((url, method))
            return (200, "") if method == "HEAD" else (500, "")

        self.assertEqual(rr.probe_download(fetch, "https://x/y.zip"), 200)
        self.assertEqual([c[1] for c in calls], ["HEAD"])

    def test_head_refused_falls_back_to_ranged_get(self):
        calls = []

        def fetch(url, timeout=30, method="GET", headers=None):
            calls.append((method, (headers or {}).get("Range")))
            return (200, "first-byte") if method == "GET" else (405, "")

        self.assertEqual(rr.probe_download(fetch, "https://x/y.zip"), 200)
        self.assertEqual(calls, [("HEAD", None), ("GET", "bytes=0-0")])

    def test_transport_failure_is_returned_as_zero(self):
        self.assertEqual(rr.probe_download(lambda url, timeout=30, method="GET", headers=None: (0, ""),
                                           "https://x/y.zip"), 0)


class StatusTaxonomy(unittest.TestCase):
    def test_absent_refused_transport(self):
        self.assertEqual(rr.classify_status(404), "absent")
        self.assertEqual(rr.classify_status(410), "absent")
        self.assertEqual(rr.classify_status(403), "refused")
        self.assertEqual(rr.classify_status(429), "refused")
        self.assertEqual(rr.classify_status(503), "refused")
        self.assertEqual(rr.classify_status(0), "transport")
        self.assertEqual(rr.classify_status(200), "ok")


if __name__ == "__main__":
    unittest.main()
