"""Offline CI orchestration checks. No image builds or registries are used."""

import argparse
import contextlib
import copy
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import ci


DIGEST = "sha256:" + "a" * 64
OTHER = "sha256:" + "b" * 64
SDK = "sha256:" + "c" * 64
ORIGIN = {"repository": "linuxkit/linuxkit", "workflow": "ci", "run_id": "123", "attempt": "1", "revision": "abc"}


def output(variant="kernel", arch="amd64", status="build"):
    image = "kernel" if variant in ("kernel", "debug") else "kernel-" + variant
    template = "9.1.3" + ("-dbg" if variant == "debug" else "") + "-{{.Hash}}"
    item = {"id": "9.1.x-" + variant + "-" + arch, "series": "9.1.x", "version": "9.1.3",
            "variant": variant, "input_hash": "input", "platform": "linux/" + arch,
            "build_platform": "linux/" + (arch if arch != "riscv64" else "amd64"),
            "status": status, "reference": "docker.io/linuxkit/" + image + ":" + template.replace("{{.Hash}}", "input"),
            "cwd": "kernel", "dependencies": [],
            "argv": ["linuxkit", "pkg", "build", ".", "--platforms", "linux/" + arch,
                     "--hash", "input", "--tag", template, "--build-yml",
                     "common/build-" + (variant if variant in ("bcc", "perf") else "kernel") + ".yml"]}
    if variant in ("bcc", "perf"):
        item["dependencies"] = ["9.1.x-kernel-" + arch]
    if status == "reuse":
        item.update(root_digest=DIGEST, manifest_digest=OTHER)
    return item


def inspection(item):
    return {"schema_version": 1, "images": [{"reference": item["reference"],
             "descriptor": {"digest": DIGEST}, "platforms": [{"platform": {
                 "os": "linux", "architecture": item["platform"].split("/")[1]},
                 "descriptor": {"digest": OTHER}, "labels": {ci.BUILD_IMAGE_LABEL: "linuxkit/gcc:sdk"}}]}]}


class CITests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="kernel-ci-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_matrices_allow_tools_only_and_select_native_hosts(self):
        kernel = output(status="reuse")
        tool = output("bcc")
        debug = output("debug", "arm64")
        riscv = output("kernel", "riscv64")
        value = {"outputs": [kernel, tool, debug, riscv], "tool_matrix": {"include": [tool]},
                 "kernel_matrix": {"include": [debug, riscv]}}
        tools = ci.matrix(value, "tool")["include"]
        self.assertEqual(tools[0]["dependency_artifact"], "")
        kernel["status"] = "build"
        self.assertEqual(ci.matrix(value, "tool")["include"][0]["dependency_artifact"], kernel["id"])
        hosts = {p["id"]: p for p in ci.matrix(value, "kernel")["include"]}
        self.assertEqual(hosts[debug["id"]]["runner"], "ubuntu-24.04-arm")
        self.assertEqual(hosts[riscv["id"]]["runner"], "ubuntu-24.04")
        value["kernel_matrix"]["include"] = []
        self.assertEqual(ci.matrix(value, "kernel"), {"include": []})

    def worker_args(self):
        plan_dir = self.root / "plan"
        plan_dir.mkdir()
        (plan_dir / "plan.json").write_text("{}")
        return argparse.Namespace(plan_dir=plan_dir, id=output()["id"], input=self.root / "dependency",
                                  output=self.root / "output", cache=self.root / "cache")

    def test_registry_error_stops_worker_before_compilation(self):
        args = self.worker_args()
        with patch.object(ci, "load_plan", return_value=({"outputs": [output()]}, ORIGIN)), \
                patch.object(ci, "producer", return_value=ORIGIN), \
                patch.object(ci, "native_platform", return_value="linux/amd64"), \
                patch.object(ci, "recheck", side_effect=ValueError("registry unavailable")), \
                patch.object(ci, "run") as execute:
            with self.assertRaisesRegex(ValueError, "registry unavailable"):
                ci.worker(args)
            execute.assert_not_called()
        self.assertFalse((args.output / "receipt.json").exists())

    def test_newly_published_output_avoids_builder_and_records_exact_bytes(self):
        args = self.worker_args()
        item = output()

        def export(source, reference, cache, archive):
            archive.write_bytes(b"fixture archive")

        with patch.object(ci, "load_plan", return_value=({"outputs": [item]}, ORIGIN)), \
                patch.object(ci, "producer", return_value=ORIGIN), \
                patch.object(ci, "native_platform", return_value="linux/amd64"), \
                patch.object(ci, "recheck", return_value=({"root_digest": DIGEST}, {"exists": True, "manifest_digest": OTHER})), \
                patch.object(ci, "materialize", return_value="source"), \
                patch.object(ci, "export_layout", side_effect=export), \
                patch.object(ci, "inspect_archive", return_value=inspection(item)), \
                patch.object(ci, "run") as execute:
            ci.worker(args)
            execute.assert_not_called()
        receipt = ci.read_json(args.output / "receipt.json")
        self.assertEqual(receipt["status"], "reused_after_plan")
        self.assertEqual(receipt["manifest_digest"], OTHER)
        self.assertEqual(receipt["producer"], ORIGIN)
        self.assertEqual(receipt["archive_digest"], ci.digest_file(args.output / "image.tar"))

    def test_worker_build_is_limited_to_one_output_without_force_or_push(self):
        args = self.worker_args()
        item = output()

        def export(cache, *argv, **kwargs):
            if argv[:2] == ("cache", "export"):
                (args.output / "image.tar").write_bytes(b"fixture archive")

        with patch.object(ci, "load_plan", return_value=({"outputs": [item]}, ORIGIN)), \
                patch.object(ci, "producer", return_value=ORIGIN), \
                patch.object(ci, "native_platform", return_value="linux/amd64"), \
                patch.object(ci, "recheck", return_value=({}, {"exists": False})), \
                patch.object(ci, "lkt", side_effect=export), \
                patch.object(ci, "inspect_archive", return_value=inspection(item)), \
                patch.object(ci, "run") as execute:
            ci.worker(args)
        calls = [c.args[0] for c in execute.call_args_list]
        builds = [a for a in calls if a[:3] == ["linuxkit", "pkg", "build"]]
        self.assertEqual(len(builds), 1)
        self.assertEqual(builds[0][builds[0].index("--platforms") + 1], "linux/amd64")
        self.assertNotIn("--force", builds[0])
        self.assertNotIn("--push", builds[0])
        self.assertTrue(any(a[:2] == ["docker", "update"] and "12g" in a for a in calls))

    def test_dependency_receipt_and_archive_must_match_plan_and_run(self):
        directory = self.root
        item = output()
        (directory / "image.tar").write_bytes(b"archive")
        receipt = {"schema_version": 1, "producer": ORIGIN, "output": item, "plan_digest": SDK,
                   "root_digest": DIGEST, "manifest_digest": OTHER,
                   "archive_digest": ci.digest_file(directory / "image.tar")}
        ci.write_json(directory / "receipt.json", receipt)
        with patch.object(ci, "inspect_archive", return_value=inspection(item)):
            ci.checked_worker(directory, item, ORIGIN, SDK)
            ci.checked_worker(directory, item, dict(ORIGIN, attempt="2"), SDK)
            with self.assertRaisesRegex(ValueError, "producer"):
                ci.checked_worker(directory, item, dict(ORIGIN, attempt="0"), SDK)
            with self.assertRaisesRegex(ValueError, "producer"):
                ci.checked_worker(directory, dict(item, input_hash="other"), ORIGIN, SDK)
            (directory / "image.tar").write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "checksum"):
                ci.checked_worker(directory, item, ORIGIN, SDK)

    def test_index_assembly_preserves_attestation_and_platform_descriptors(self):
        runtime = {"mediaType": "application/vnd.oci.image.manifest.v1+json", "size": 100,
                   "digest": OTHER, "platform": {"os": "linux", "architecture": "amd64"},
                   "annotations": {"example.com/keep": "yes"}}
        attestation = {"mediaType": runtime["mediaType"], "size": 101, "digest": SDK,
                       "platform": {"os": "unknown", "architecture": "unknown"}, "annotations": {
                           "vnd.docker.reference.type": "attestation-manifest", "vnd.docker.reference.digest": OTHER}}
        unrelated = dict(attestation, digest=DIGEST, annotations={"vnd.docker.reference.digest": DIGEST})
        original = copy.deepcopy([runtime, attestation, unrelated])
        with patch.object(ci, "raw_manifest", return_value={"manifests": original}), \
                patch.object(ci, "reg") as command:
            ci.assemble_index([("ocidir://source:one", OTHER)], "ocidir://target:assembled")
        put = next(c for c in command.call_args_list if c.args[:2] == ("manifest", "put"))
        manifest = json.loads(put.kwargs["input"])
        self.assertEqual(manifest["manifests"], sorted([runtime, attestation], key=lambda d: d["digest"]))
        self.assertEqual(original, [runtime, attestation, unrelated])
        copies = [c for c in command.call_args_list if c.args[:2] == ("image", "copy")]
        self.assertEqual(len(copies), 2)
        with patch.object(ci, "raw_manifest", return_value={"manifests": [unrelated]}):
            with self.assertRaisesRegex(ValueError, "lacks"):
                ci.assemble_index([("ocidir://source:one", OTHER)], "ocidir://target:assembled")

    def test_rewrite_only_version_aliases_and_preserve_historical_and_mirror_fixtures(self):
        path = self.root / "test.yml"
        path.write_text("image: linuxkit/kernel:9.1.3\nold: linuxkit/kernel:9.1.3-oldhash\n"
                        "debug: docker.io/linuxkit/kernel:9.1.3-dbg\nother: linuxkit/kernel:8.1.1\n")
        mirror = self.root / "080_mirrors/test.yml"
        mirror.parent.mkdir()
        mirror.write_text("image: linuxkit/kernel:9.1.3\n")
        changed = ci.rewrite_tests(self.root, {"linuxkit/kernel:9.1.3": "localhost:5087/kernel@" + DIGEST,
                                             "linuxkit/kernel:9.1.3-dbg": "localhost:5087/debug@" + OTHER})
        self.assertEqual(changed, [str(path)])
        self.assertIn("old: linuxkit/kernel:9.1.3-oldhash", path.read_text())
        self.assertIn("other: linuxkit/kernel:8.1.1", path.read_text())
        self.assertIn("debug: localhost:5087/debug@", path.read_text())
        self.assertEqual(mirror.read_text(), "image: linuxkit/kernel:9.1.3\n")

    def test_current_hash_pins_and_module_sdks_are_redirected_together(self):
        kernel = "linuxkit/kernel:9.1.3-input"
        local = "localhost:5087/linuxkit/kernel@" + DIGEST
        sdk = "linuxkit/gcc@" + SDK
        dockerfile = self.root / "Dockerfile"
        dockerfile.write_text("FROM " + kernel + " AS ksrc\nFROM linuxkit/kernel:8.1.1-builder AS build\n")
        script = self.root / "test.sh"
        script.write_text("docker pull " + kernel + "\n")
        historical = self.root / "older/Dockerfile"
        historical.parent.mkdir()
        historical.write_text("FROM linuxkit/kernel:9.1.3-oldhash AS ksrc\nFROM linuxkit/kernel:9.1.3-builder AS build\n")
        ci.rewrite_tests(self.root, {kernel: local}, {kernel: sdk})
        self.assertIn("FROM " + local, dockerfile.read_text())
        self.assertIn("FROM " + sdk + " AS build", dockerfile.read_text())
        self.assertIn("docker pull " + local, script.read_text())
        self.assertIn("linuxkit/kernel:9.1.3-builder", historical.read_text())

    def test_tag_checks_retain_published_alias_validation_for_reused_images(self):
        item = output()
        image = dict(item, candidate=True, local_reference="localhost:5087/kernel@" + DIGEST,
                     builders={"linux/amd64": {"reference": "linuxkit/gcc:sdk", "root_digest": SDK}})
        args = argparse.Namespace(artifacts=self.root, reference=item["reference"])
        for candidate in (True, False):
            image["candidate"] = candidate
            ci.write_json(self.root / "staged.json", {"images": [image]})
            result = io.StringIO()
            with patch.object(ci, "native_platform", return_value="linux/amd64"), contextlib.redirect_stdout(result):
                ci.resolve_test(args)
            resolved = json.loads(result.getvalue())
            self.assertEqual(resolved["kernel"], image["local_reference"])
            self.assertEqual(resolved["builder"], "linuxkit/gcc@" + SDK if candidate else
                             "docker.io/linuxkit/kernel:9.1.3-builder")
        args.reference = "linuxkit/kernel:8.1.1-oldhash"
        result = io.StringIO()
        with contextlib.redirect_stdout(result):
            ci.resolve_test(args)
        self.assertIsNone(json.loads(result.getvalue()))

    def test_active_tests_replace_already_staged_templates_and_save_failure_logs(self):
        fixture = self.root / "test/cases/020_kernel/119_kmod_6.6.x"
        (fixture / "src").mkdir(parents=True)
        (fixture / "src/Makefile").write_text("all:\n")
        (fixture / "check.sh").write_text("#!/bin/sh\n")
        (fixture / "Dockerfile").write_text("FROM localhost:5087/old AS ksrc\nFROM linuxkit/old:sdk AS build\n")
        (fixture / "test.yml").write_text("kernel:\n  image: localhost:5087/previous@" + OTHER + "\n")
        config = self.root / "test/cases/020_kernel/022_config_6.12.x/test.yml"
        config.parent.mkdir()
        config.write_text((fixture / "test.yml").read_text() +
                          "onboot:\n  - name: check-kernel-config\n"
                          "    image: linuxkit/test-kernel-config:historical\n")
        item = output()
        image = dict(item, local_reference="localhost:5087/current@" + DIGEST,
                     builders={"linux/amd64": {"reference": "linuxkit/gcc:sdk", "root_digest": SDK}})
        ci.write_json(self.root / "staged.json", {"images": [image]})
        args = argparse.Namespace(artifacts=self.root, cache=self.root / "cache", output=self.root / "results")

        def execute(argv, **kwargs):
            return "Kernel module test suite PASSED\nKernel config test suite PASSED\n" if argv[0] == "timeout" else None

        with patch.object(ci, "ROOT", self.root), patch.object(ci, "native_platform", return_value="linux/amd64"), \
                patch.object(ci, "lkt"), patch.object(ci, "run", side_effect=execute) as commands, \
                contextlib.redirect_stdout(io.StringIO()):
            ci.test_active(args)
        self.assertEqual(commands.call_args_list[0].args[0],
                         ["docker", "build", "--progress=plain", "--tag", "kernel-ci-config:active",
                          self.root / "test/pkg/kernel-config"])
        for name in ("module", "config"):
            self.assertIn(image["local_reference"], (args.output / "9.1.x-kernel" / (name + ".yml")).read_text())
        config_yaml = (args.output / "9.1.x-kernel/config.yml").read_text()
        self.assertIn("image: kernel-ci-config:active", config_yaml)
        self.assertNotIn("test-kernel-config:historical", config_yaml)

        def fail(argv, **kwargs):
            if argv[0] == "timeout":
                raise subprocess.CalledProcessError(124, argv, output="boot timeout log\n")

        with patch.object(ci, "ROOT", self.root), patch.object(ci, "native_platform", return_value="linux/amd64"), \
                patch.object(ci, "lkt"), patch.object(ci, "run", side_effect=fail), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(subprocess.CalledProcessError):
                ci.test_active(args)
        self.assertEqual((args.output / "9.1.x-kernel/module.log").read_text(), "boot timeout log\n")

    def check_kernel_config(self, series, *, missing_filesystem=None, block=True):
        """Run the real checker with guest config/filesystems and harmless host shims."""
        directory = self.root / "config-check"
        binaries = directory / "bin"
        binaries.mkdir(parents=True, exist_ok=True)
        config = directory / "config"
        value = (ci.HERE / series / "config-x86_64").read_text()
        if not block:
            value = value.replace("CONFIG_BLOCK=y", "# CONFIG_BLOCK is not set")
        config.write_text(value)
        filesystems = ("sysfs tmpfs proc cgroup devtmpfs binfmt_misc debugfs tracefs securityfs sockfs bpf "
                       "pipefs ramfs hugetlbfs rpc_pipefs devpts ext4 vfat msdos iso9660 nfs nfs4 nfsd "
                       "cifs fuseblk fuse fusectl overlay udf xfs 9p pstore mqueue ntfs cpuset ntfs3").split()
        if missing_filesystem:
            filesystems.remove(missing_filesystem)
        fixture = directory / "filesystems"
        fixture.write_text("".join("nodev\t" + name + "\n" for name in filesystems))
        real_grep = shlex.quote(shutil.which("grep"))
        scripts = {
            "grep": ('#!/bin/sh\nif [ "$#" -eq 3 ] && [ "$3" = /proc/filesystems ]; then\n'
                     f'  exec {real_grep} "$1" "$2" {shlex.quote(str(fixture))}\n'
                     f'fi\nexec {real_grep} "$@"\n'),
            "uname": "#!/bin/sh\necho x86_64\n",
            "modprobe": "#!/bin/sh\nexit 0\n",
        }
        for name, text in scripts.items():
            script = binaries / name
            script.write_text(text)
            script.chmod(0o755)
        version = next(line.split("=", 1)[1] for line in (ci.HERE / series / "build-args").read_text().splitlines()
                       if line.startswith("KERNEL_VERSION="))
        return subprocess.run(
            ["bash", str(ci.ROOT / "test/pkg/kernel-config/check-kernel-config.sh"), str(config), version],
            env=dict(os.environ, PATH=str(binaries) + os.pathsep + os.environ["PATH"]),
            capture_output=True, text=True, check=False)

    def test_config_checker_accepts_absent_internal_bdev_for_active_series(self):
        for series in ("6.6.x", "6.12.x", "6.18.x"):
            with self.subTest(series=series):
                result = self.check_kernel_config(series)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("kernel config test succeeded!", result.stdout)

    def test_config_checker_still_requires_block_support_and_user_filesystems(self):
        result = self.check_kernel_config("6.18.x", block=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("FAILURE: CONFIG_BLOCK=y", result.stdout)
        result = self.check_kernel_config("6.18.x", missing_filesystem="ext4")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("FAILURE: ext4 filesystem missing", result.stdout)

    def test_candidate_archive_cannot_be_missing_or_describe_other_platforms(self):
        item = output()
        image = {"reference": item["reference"], "root_digest": DIGEST, "candidate": True,
                 "platforms": [{"platform": item["platform"], "descriptor": {"digest": OTHER}}]}
        receipt = {"schema_version": 1, "producer": ORIGIN, "plan": {"outputs": [item]},
                   "images": [image], "archive_digest": None}
        ci.write_json(self.root / "receipt.json", receipt)
        with patch.object(ci, "producer", return_value=ORIGIN):
            with self.assertRaisesRegex(ValueError, "archive is missing"):
                ci.load_candidates(self.root)
            receipt["images"][0]["platforms"][0]["platform"] = "linux/arm64"
            ci.write_json(self.root / "receipt.json", receipt)
            with self.assertRaisesRegex(ValueError, "coverage"):
                ci.load_candidates(self.root)

    def test_all_existing_assembly_creates_receipt_without_downloading_layers(self):
        item = output(status="reuse")
        value = {"outputs": [item]}
        plan_dir = self.root / "plan"
        plan_dir.mkdir()
        (plan_dir / "plan.json").write_text(json.dumps(value))
        args = argparse.Namespace(plan_dir=plan_dir, inputs=self.root / "missing-workers",
                                  output=self.root / "result", cache=self.root / "cache")
        metadata = [{"platform": item["platform"], "descriptor": {"digest": OTHER},
                     "labels": {ci.BUILD_IMAGE_LABEL: "linuxkit/gcc:sdk"}}]

        def registry(*argv, **kwargs):
            self.assertEqual(argv[:2], ("image", "digest"))
            return (SDK if argv[2] == "linuxkit/gcc:sdk" else DIGEST) + "\n"

        with patch.object(ci, "load_plan", return_value=(value, ORIGIN)), \
                patch.object(ci, "producer", return_value=ORIGIN), \
                patch.object(ci, "image_metadata", return_value=metadata), \
                patch.object(ci, "reg", side_effect=registry), patch.object(ci, "lkt") as cache:
            ci.assemble(args)
            cache.assert_not_called()
        receipt = ci.read_json(args.output / "receipt.json")
        self.assertIsNone(receipt["archive_digest"])
        self.assertFalse((args.output / "images.tar").exists())
        self.assertFalse(receipt["images"][0]["candidate"])
        self.assertEqual(receipt["images"][0]["root_digest"], DIGEST)

    def test_tools_only_worker_imports_regular_kernel_without_rebuilding_it(self):
        args = self.worker_args()
        regular, tool = output(status="reuse"), output("bcc")
        args.id = tool["id"]

        def export_layout(source, reference, cache, archive):
            self.assertEqual(reference, regular["reference"])
            archive.write_bytes(b"dependency")

        def cache(cache, *argv, **kwargs):
            if argv[:2] == ("cache", "export"):
                (args.output / "image.tar").write_bytes(b"tool")

        with patch.object(ci, "load_plan", return_value=({"outputs": [regular, tool]}, ORIGIN)), \
                patch.object(ci, "producer", return_value=ORIGIN), \
                patch.object(ci, "native_platform", return_value="linux/amd64"), \
                patch.object(ci, "recheck", return_value=({}, {"exists": False})), \
                patch.object(ci, "materialize", return_value="source") as materialize, \
                patch.object(ci, "export_layout", side_effect=export_layout), \
                patch.object(ci, "inspect_archive", return_value=inspection(tool)), \
                patch.object(ci, "lkt", side_effect=cache) as imported, patch.object(ci, "run") as execute:
            ci.worker(args)
        materialize.assert_called_once()
        self.assertIn("@" + DIGEST, materialize.call_args.args[0])
        builds = [c.args[0] for c in execute.call_args_list if c.args[0][:3] == ["linuxkit", "pkg", "build"]]
        self.assertEqual(len(builds), 1)
        self.assertIn("common/build-bcc.yml", builds[0])
        self.assertEqual(sum(c.args[1:3] == ("cache", "import") for c in imported.call_args_list), 1)

    def test_producer_reruns_allow_only_earlier_attempts_of_the_same_revision(self):
        self.assertTrue(ci.same_run(ORIGIN, dict(ORIGIN, attempt="2")))
        self.assertFalse(ci.same_run(dict(ORIGIN, attempt="2"), ORIGIN))
        for key in ("repository", "workflow", "run_id", "revision"):
            self.assertFalse(ci.same_run(dict(ORIGIN, **{key: "different"}), ORIGIN))

    def test_publication_pushes_tested_bytes_and_never_calls_a_build(self):
        item = output()
        origin = dict(ORIGIN, workflow="linuxkit/linuxkit/.github/workflows/ci.yml@refs/heads/master")
        image = {"reference": item["reference"], "version": item["version"], "variant": "kernel",
                 "root_digest": DIGEST, "candidate": True, "builders": {
                     "linux/amd64": {"reference": "linuxkit/gcc:sdk", "root_digest": SDK}}}
        receipt = {"producer": origin, "images": [image], "archive_digest": OTHER}
        environment = {"GITHUB_REPOSITORY": "linuxkit/linuxkit", "KERNEL_UPSTREAM_RUN_ID": "123",
                       "KERNEL_UPSTREAM_RUN_ATTEMPT": "2", "KERNEL_UPSTREAM_BRANCH": "master"}

        def registry(*argv, **kwargs):
            if argv[:2] == ("image", "digest"):
                return (SDK if argv[2].endswith("-builder") else DIGEST) + "\n"
            self.assertEqual(argv[:2], ("image", "copy"))

        with patch.dict(os.environ, environment), patch.object(ci, "load_candidates", return_value=receipt), \
                patch.object(ci, "verify_publication") as verify, patch.object(ci, "check_latest_revision") as freshness, \
                patch.object(ci, "reg", side_effect=registry), patch.object(ci, "lkt") as imported, \
                patch.object(ci, "run", return_value="abc\n") as execute:
            ci.publish(argparse.Namespace(artifacts=self.root, cache=self.root / "cache"))
            verify.assert_called_once_with(receipt)
            self.assertGreaterEqual(freshness.call_count, 3)
            imported.assert_called_once()
            writes = [c.args[0] for c in execute.call_args_list if "cache" in c.args[0]]
            self.assertEqual(len(writes), 1)
            self.assertIn("--registry-http2=false", writes[0])
            self.assertIn("--override", writes[0])
            self.assertIn(item["reference"], writes[0])
            self.assertFalse(any("build" in c.args[0] for c in execute.call_args_list))
            receipt["producer"] = dict(origin, repository="another/repository")
            execute.reset_mock()
            with self.assertRaisesRegex(ValueError, "upstream run"):
                ci.publish(argparse.Namespace(artifacts=self.root, cache=self.root / "other-cache"))
            execute.assert_not_called()

    def test_publication_recomputes_destinations_instead_of_trusting_receipt(self):
        item = output()
        recipe = {"version": item["version"], "series": item["series"], "variant": item["variant"],
                  "options": {"--platforms": item["platform"], "--hash": "input", "--tag": "9.1.3-{{.Hash}}"}}
        image = {"reference": item["reference"], "version": item["version"], "series": item["series"],
                 "variant": item["variant"], "platforms": [{"platform": item["platform"]}],
                 "builders": {item["platform"]: {"reference": "linuxkit/gcc:sdk", "root_digest": SDK}}}
        with patch.object(ci.plan, "recipes", return_value=[recipe]), \
                patch.object(ci, "run", return_value=item["reference"] + "\n") as execute:
            ci.verify_publication({"images": [image]})
            self.assertIn("--canonical", execute.call_args.args[0])
            with self.assertRaisesRegex(ValueError, "destination"):
                ci.verify_publication({"images": [dict(image, reference="docker.io/other/kernel:tag")]})
            with self.assertRaisesRegex(ValueError, "destination"):
                ci.verify_publication({"images": [dict(image, version="9.1.4")]})


if __name__ == "__main__":
    unittest.main()
