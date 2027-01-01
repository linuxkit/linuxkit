"""Offline PR recovery contracts; no kernels, network, or image builds."""

import argparse
import contextlib
import copy
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
import zipfile

import ci
import recovery
from test_ci import DIGEST, OTHER, SDK, inspection, output


HEAD, MERGE, CURRENT = (letter * 40 for letter in "def")
PR_ORIGIN = {"repository": "linuxkit/linuxkit", "workflow": "linuxkit/linuxkit/.github/workflows/ci.yml@refs/pull/42/merge",
             "run_id": "123", "attempt": "1", "revision": MERGE}
ORIGIN = dict(PR_ORIGIN, workflow="linuxkit/linuxkit/.github/workflows/ci.yml@refs/heads/master",
              run_id="456", revision=CURRENT)
TREE = {"mode": "040000", "type": "tree", "sha": "a" * 40}


def planned(rows):
    value = {"schema_version": 1, "outputs": rows, "reused": [p["id"] for p in rows if p["status"] == "reuse"]}
    ci.refresh_plan(value)
    return value


def candidates(value):
    images = []
    for item in value["outputs"]:
        builders = ({item["platform"]: {"reference": "linuxkit/gcc:sdk", "root_digest": SDK}}
                    if item["variant"] in ("kernel", "debug") else {})
        images.append({"reference": item["reference"], "root_digest": DIGEST,
                       "series": item["series"], "version": item["version"], "variant": item["variant"],
                       "candidate": item["status"] == "build", "builders": builders,
                       "platforms": [{"platform": item["platform"], "descriptor": {"digest": OTHER},
                                      "labels": {ci.BUILD_IMAGE_LABEL: "linuxkit/gcc:sdk"}}]})
    return {"schema_version": 1, "producer": PR_ORIGIN, "plan": value, "images": images,
            "archive_digest": DIGEST}


def source_record(value=None):
    value = value or planned([output()])
    run = {"id": 123, "run_attempt": 2, "status": "completed", "conclusion": "success", "event": "pull_request",
           "head_sha": HEAD, "path": recovery.WORKFLOW, "workflow_id": 10,
           "repository": {"id": 1, "full_name": "linuxkit/linuxkit"}, "head_repository": {"id": 2},
           "pull_requests": [{"number": 42, "head": {"sha": HEAD}}]}
    pull = {"number": 42, "merged": True, "merge_commit_sha": CURRENT,
            "base": {"ref": "master", "repo": {"full_name": "linuxkit/linuxkit"}},
            "head": {"sha": HEAD, "repo": {"id": 2, "full_name": "contributor/linuxkit"}}}
    artifacts = [{"id": number, "name": name, "size_in_bytes": 100, "digest": DIGEST, "expired": False,
                  "workflow_run": {"id": 123, "head_sha": HEAD, "repository_id": 1}}
                 for number, name in ((11, recovery.METADATA), (12, recovery.ARTIFACT))]
    names = [*recovery.REQUIRED_JOBS, "Approve Missing Kernel Builds"]
    names.extend(("Build Kernels" if p["variant"] in ("kernel", "debug") else "Build Kernel Tools") +
                 " (" + p["id"] + ", amd64, ubuntu-24.04)" for p in value["outputs"] if p["status"] == "build")
    jobs = {name: {"name": name, "run_id": 123, "run_attempt": 1,
                   "status": "completed", "conclusion": "success"} for name in names}
    return {"run": run, "pull": pull, "metadata": artifacts[0], "archive": artifacts[1], "jobs": jobs}


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="kernel-recovery-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.args = argparse.Namespace(output=self.root / "plan", recovered=self.root / "recovered",
                                       recovery_cache=self.root / "cache", riscv_builder="amd64")
        self.args.output.mkdir()
        self.environment = {"GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/master", "GH_TOKEN": "test",
                            "GITHUB_OUTPUT": str(self.root / "outputs"), "GITHUB_STEP_SUMMARY": str(self.root / "summary")}

    def client(self, source):
        client = recovery.GitHub("linuxkit/linuxkit", "test")

        def get(path):
            if path.startswith("commits/"):
                return [{"number": source["pull"]["number"]}]
            if path == "pulls/42":
                return source["pull"]
            if path == "actions/workflows/ci.yml":
                return {"id": 10, "path": recovery.WORKFLOW}
            if path.startswith("actions/workflows/10/runs?"):
                return {"workflow_runs": [source["run"]]}
            if path.startswith("actions/runs/123/jobs?"):
                return {"jobs": list(source["jobs"].values())}
            if path.startswith("actions/runs/123/artifacts?"):
                return {"artifacts": [source["metadata"], source["archive"]]}
            self.fail("unexpected GitHub lookup: " + path)

        client.get = get
        return client

    def test_discovery_requires_merged_pr_same_workflow_and_successful_jobs(self):
        source = source_record()
        self.assertEqual(len(list(self.client(source).sources(CURRENT, "master"))), 1)
        variants = []
        for field, value in (("event", "push"), ("conclusion", "failure"), ("status", "in_progress"),
                             ("path", ".github/workflows/other.yml"), ("head_sha", CURRENT)):
            changed = copy.deepcopy(source)
            changed["run"][field] = value
            variants.append(changed)
        for key in ("repository", "head_repository"):
            changed = copy.deepcopy(source)
            changed["run"][key] = {"id": 99, "full_name": "foreign/repository"}
            variants.append(changed)
        changed = copy.deepcopy(source)
        changed["pull"]["merged"] = False
        variants.append(changed)
        changed = copy.deepcopy(source)
        changed["pull"]["merge_commit_sha"] = HEAD
        variants.append(changed)
        changed = copy.deepcopy(source)
        changed["jobs"]["Kernel CI"]["conclusion"] = "skipped"
        variants.append(changed)
        changed = copy.deepcopy(source)
        changed["archive"]["expired"] = True
        variants.append(changed)
        for changed in variants:
            with self.subTest(change=changed):
                self.assertEqual(list(self.client(changed).sources(CURRENT, "master")), [])

    def test_fork_run_can_omit_pr_array_but_must_match_repository_and_head(self):
        source = source_record()
        source["run"]["pull_requests"] = []
        self.assertEqual(len(list(self.client(source).sources(CURRENT, "master"))), 1)
        source["run"]["head_repository"]["id"] = 99
        self.assertEqual(list(self.client(source).sources(CURRENT, "master")), [])

    def test_reruns_keep_successful_jobs_from_prior_attempts_but_reject_later_failures(self):
        source = source_record()
        source["jobs"]["Kernel CI"]["run_attempt"] = 2
        self.assertEqual(len(list(self.client(source).sources(CURRENT, "master"))), 1)
        source["jobs"]["Kernel CI"]["conclusion"] = "failure"
        self.assertEqual(list(self.client(source).sources(CURRENT, "master")), [])

    def test_source_receipt_accepts_retained_earlier_attempt_but_not_foreign_producer(self):
        source, receipt = source_record(), candidates(planned([output()]))
        client = self.client(source)
        client.commit = lambda revision: {"parents": [{"sha": CURRENT}, {"sha": HEAD}]}
        self.assertEqual(recovery.validate_producer(client, source, receipt), PR_ORIGIN)
        for key, value in (("attempt", "3"), ("run_id", "999"), ("repository", "foreign/repository"),
                           ("workflow", "linuxkit/linuxkit/.github/workflows/ci.yml@refs/heads/master")):
            with self.subTest(key=key):
                wrong = dict(receipt, producer=dict(PR_ORIGIN, **{key: value}))
                with self.assertRaises(recovery.Unavailable):
                    recovery.validate_producer(client, source, wrong)
        client.commit = lambda revision: {"parents": [{"sha": CURRENT}, {"sha": CURRENT}]}
        with self.assertRaisesRegex(recovery.Unavailable, "PR head"):
            recovery.validate_producer(client, source, receipt)

    def test_source_worker_and_approval_must_have_succeeded(self):
        receipt = candidates(planned([output()]))
        for job in ("Approve Missing Kernel Builds", "Build Kernels (9.1.x-kernel-amd64, amd64, ubuntu-24.04)"):
            source = source_record()
            source["jobs"][job]["conclusion"] = "skipped"
            client = self.client(source)
            client.commit = lambda revision: {"parents": [{"sha": CURRENT}, {"sha": HEAD}]}
            with self.assertRaises(recovery.Unavailable):
                recovery.validate_producer(client, source, receipt)

    def recover(self, value, *, metadata=None, tree=None, error=None, prepare=False):
        metadata = metadata or candidates(copy.deepcopy(value))
        source = source_record(metadata["plan"])
        client = self.client(source)
        client.commit = lambda revision: {"parents": [{"sha": CURRENT}, {"sha": HEAD}]}
        client.tree_entry = tree or (lambda revision, path: TREE)
        downloads = []

        def download(artifact, directory, *, metadata=False):
            downloads.append(artifact["name"])
            if error:
                raise error
            directory.mkdir(parents=True)
            ci.write_json(directory / "receipt.json", receipt)
            if not metadata:
                (directory / "images.tar").write_bytes(b"source OCI fixture")

        receipt = metadata
        client.download = download
        rows = {p["id"]: p for p in value["outputs"]}

        def inspect(path):
            return inspection(rows[path.parent.name.removeprefix("kernel-output-")])

        def export(source_ref, reference, cache, path):
            path.write_bytes(b"restored OCI fixture")

        with patch.dict(os.environ, self.environment), patch.object(ci, "producer", return_value=ORIGIN), \
                patch.object(ci.recovery, "GitHub", return_value=client), \
                patch.object(ci, "committed_input", return_value=TREE), \
                patch.object(ci, "load_candidates", return_value=receipt), \
                patch.object(ci, "assemble_index"), patch.object(ci, "export_layout", side_effect=export), \
                patch.object(ci, "inspect_archive", side_effect=inspect), patch.object(ci, "lkt"), \
                patch.object(ci.plan, "plan", return_value=value), patch.object(ci, "run") as execute, \
                contextlib.redirect_stdout(io.StringIO()):
            if prepare:
                ci.prepare(self.args)
                result = ci.read_json(self.args.output / "plan.json")
            else:
                result = ci.recover_outputs(value, ORIGIN, self.args)
            execute.assert_not_called()
        return result, downloads

    def test_complete_recovery_removes_approval_and_builds_and_binds_current_run(self):
        value = planned([output(), output("debug"), output("bcc"), output("perf")])
        result, downloads = self.recover(value, prepare=True)
        self.assertEqual(downloads, [recovery.METADATA, recovery.ARTIFACT])
        self.assertFalse(result["has_builds"])
        self.assertTrue(result["has_recovered"])
        self.assertEqual(len(result["recovered"]), 4)
        for item in result["outputs"]:
            self.assertEqual(item["recovery"]["producer"], PR_ORIGIN)
            directory = self.args.recovered / ("kernel-output-" + item["id"])
            with patch.object(ci, "inspect_archive", return_value=inspection(item)):
                receipt, _ = ci.checked_worker(directory, item, ORIGIN, ci.digest_file(self.args.output / "plan.json"))
            self.assertEqual(receipt["producer"], ORIGIN)
            self.assertEqual(receipt["status"], "recovered")
        self.assertIn("has_builds=false", (self.root / "outputs").read_text())

    def test_partial_recovery_builds_only_the_missing_variant(self):
        value = planned([output(), output("debug"), output("bcc")])
        previous = planned([output(), output("bcc")])
        result, _ = self.recover(value, metadata=candidates(previous), prepare=True)
        self.assertEqual([p["id"] for p in result["kernel_matrix"]["include"]], [output("debug")["id"]])
        self.assertTrue(result["has_builds"])
        self.assertFalse(result["has_tool_builds"])

    def test_recovered_regular_kernel_supplies_a_remaining_tool_build(self):
        value = planned([output(), output("bcc")])
        result, _ = self.recover(value, metadata=candidates(planned([output()])), prepare=True)
        self.assertFalse(result["has_kernel_builds"])
        self.assertTrue(result["has_tool_builds"])
        row = ci.matrix(result, "tool")["include"][0]
        self.assertEqual(row["dependency_artifact"], "")
        self.assertEqual(row["dependency_recovered"], output()["id"])

    def test_tools_cannot_recover_against_a_different_regular_manifest(self):
        regular = output(status="reuse")
        regular["manifest_digest"] = SDK
        value = planned([regular, output("bcc")])
        (_, report), _ = self.recover(value, metadata=candidates(planned([output(), output("bcc")])))
        self.assertEqual(value["outputs"][1]["status"], "build")
        self.assertTrue(any(entry["result"] == "dependency_changed" for entry in report))

    def test_changed_tree_or_recipe_does_not_download_large_archive(self):
        for change in ("tree", "recipe"):
            value = planned([output()])
            metadata = candidates(copy.deepcopy(value))
            if change == "recipe":
                metadata["plan"]["outputs"][0]["argv"].append("different")
            (restored, _), downloads = self.recover(value, metadata=metadata,
                                                  tree=(lambda revision, path: dict(TREE, sha="b" * 40)) if change == "tree" else None)
            self.assertEqual(restored, [])
            self.assertEqual(downloads, [recovery.METADATA])
            self.assertEqual(value["outputs"][0]["status"], "build")

    def test_published_images_and_pr_events_do_not_query_recovery(self):
        for value, event, ref in ((planned([output(status="reuse")]), "push", "refs/heads/master"),
                                  (planned([output()]), "pull_request", "refs/pull/42/merge"),
                                  (planned([output()]), "push", "refs/heads/feature")):
            with patch.dict(os.environ, dict(self.environment, GITHUB_EVENT_NAME=event, GITHUB_REF=ref)), \
                    patch.object(ci.recovery, "GitHub") as client:
                self.assertEqual(ci.recover_outputs(value, ORIGIN, self.args), ([], []))
                client.assert_not_called()

    def test_unavailable_artifact_requires_approved_build_but_api_errors_stop_planning(self):
        value = planned([output()])
        (restored, report), _ = self.recover(value, error=recovery.Unavailable("expired"))
        self.assertEqual(restored, [])
        self.assertEqual(report[0]["result"], "rejected")
        self.assertEqual(value["outputs"][0]["status"], "build")
        original = self.args.output / "plan.json"
        original.write_text("previous plan")
        error = urllib.error.HTTPError("https://api.github.com", 403, "rate limit", {}, None)
        with self.assertRaises(urllib.error.HTTPError):
            self.recover(planned([output()]), error=error, prepare=True)
        self.assertEqual(original.read_text(), "previous plan")
        self.assertFalse((self.root / "outputs").exists())

    def test_input_paths_cover_compiler_overrides_and_reject_escape(self):
        item = output()
        item["argv"].extend(["--build-arg-file", "custom/compiler-args"])
        self.assertIn("kernel/custom/compiler-args", recovery.input_paths(item))
        item["argv"][-1] = "../../external"
        with self.assertRaises(recovery.Unavailable):
            recovery.input_paths(item)

    def test_git_tree_lookup_checks_actual_committed_directory_and_file_objects(self):
        client = recovery.GitHub("linuxkit/linuxkit", "test")
        responses = {
            "git/commits/" + MERGE: {"tree": {"sha": "root"}},
            "git/trees/root": {"tree": [{"path": "kernel", "mode": "040000", "type": "tree", "sha": "kernel"}]},
            "git/trees/kernel": {"tree": [dict(TREE, path="common"),
                                          {"path": "custom", "mode": "040000", "type": "tree", "sha": "custom"}]},
            "git/trees/custom": {"tree": [{"path": "compiler-args", "mode": "100644", "type": "blob", "sha": "b" * 40}]},
        }
        client.get = lambda path: responses[path]
        self.assertEqual(client.tree_entry(MERGE, "kernel/common"), TREE)
        self.assertEqual(client.tree_entry(MERGE, "kernel/custom/compiler-args"),
                         {"mode": "100644", "type": "blob", "sha": "b" * 40})
        with self.assertRaises(recovery.Unavailable):
            client.tree_entry(MERGE, "kernel/missing")

    def test_zip_download_checks_server_digest_and_rejects_unsafe_members(self):
        client = recovery.GitHub("linuxkit/linuxkit", "test")
        for number, kind in enumerate(("valid", "checksum", "escape", "extra", "duplicate", "symlink")):
            stream = io.BytesIO()
            with zipfile.ZipFile(stream, "w") as archive:
                name = "../receipt.json" if kind == "escape" else "receipt.json"
                info = zipfile.ZipInfo(name)
                if kind == "symlink":
                    info.external_attr = (stat.S_IFLNK | 0o777) << 16
                archive.writestr(info, b"{}")
                if kind == "extra":
                    archive.writestr("extra.json", b"{}")
                if kind == "duplicate":
                    with self.assertWarns(UserWarning):
                        archive.writestr("receipt.json", b"{}")
            data = stream.getvalue()
            artifact = {"id": 1, "size_in_bytes": len(data),
                        "digest": DIGEST if kind == "checksum" else ci.digest_bytes(data), "expired": False}
            with patch.object(client, "open", return_value=io.BytesIO(data)):
                if kind == "valid":
                    client.download(artifact, self.root / str(number), metadata=True)
                    self.assertEqual((self.root / str(number) / "receipt.json").read_text(), "{}")
                else:
                    with self.assertRaises(recovery.Unavailable):
                        client.download(artifact, self.root / str(number), metadata=True)
            self.assertFalse((self.root / "receipt.json").exists())

    def test_artifact_redirect_does_not_forward_token_or_allow_plain_http(self):
        request = urllib.request.Request("https://api.github.com/artifact", headers={"Authorization": "Bearer test"})
        redirected = recovery.Redirect().redirect_request(request, None, 302, "Found", {}, "https://storage.example/artifact")
        self.assertFalse(redirected.has_header("Authorization"))
        with self.assertRaises(ValueError):
            recovery.Redirect().redirect_request(request, None, 302, "Found", {}, "http://storage.example/artifact")


if __name__ == "__main__":
    unittest.main()
