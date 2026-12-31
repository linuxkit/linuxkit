"""Offline planner integration checks; neither Docker nor a registry is needed."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import plan


HERE = Path(__file__).resolve().parent
FAKE_LINUXKIT = '''#!/usr/bin/env python3
import hashlib, json, os, sys
from pathlib import Path
args = sys.argv[1:]
if args[:3] != ["pkg", "plan", "."]:
    sys.exit("planner tried a non-planning command: " + repr(args))
with Path(os.environ["PLAN_TEST_LOG"]).open("a") as out:
    out.write(json.dumps(args) + "\\n")
state = json.loads(Path(os.environ["PLAN_TEST_STATE"]).read_text())
if state.get("error"):
    sys.exit("registry lookup failed; not authorizing builds")
def option(key, default=None):
    return args[args.index(key)+1] if key in args else default
build_yml = Path(option("--build-yml"))
image_name = next(line.split(":", 1)[1].strip() for line in build_yml.read_text().splitlines() if line.startswith("image:"))
template = option("--tag")
variant = "debug" if "-dbg-" in template else ("kernel" if image_name == "kernel" else image_name.removeprefix("kernel-"))
version = template.removesuffix("-{{.Hash}}").removesuffix("-dbg")
org = option("--org", os.environ.get("LINUXKIT_PKG_ORG") or "linuxkit")
prefix = "" if "." in org.split("/")[0] or ":" in org.split("/")[0] or org.split("/")[0] == "localhost" else "docker.io/"
reference = prefix + org + "/" + image_name + ":" + template.replace("{{.Hash}}", option("--hash"))
def digest(value): return "sha256:" + hashlib.sha256(value.encode()).hexdigest()
platforms = []
for target in option("--platforms").split(","):
    key = [version, variant, target]
    exists = state.get("default_exists", True) and key not in state.get("missing", [])
    os_name, arch = target.split("/")
    entry = {"platform": {"os": os_name, "architecture": arch}, "exists": exists}
    if exists: entry["manifest_digest"] = digest(reference + target)
    platforms.append(entry)
if state.get("omit_platform"): platforms.pop()
image = {"reference": reference, "platforms": platforms}
if state.get("default_exists", True): image["root_digest"] = digest(reference)
print(json.dumps({"schema_version": 1, "images": [image]}))
'''


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="kernel-plan-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.kernel = self.root / "kernel"
        self.kernel.mkdir()
        for filename in ("Makefile", "plan.py", "retag.py"):
            shutil.copyfile(HERE / filename, self.kernel / filename)
        shutil.copytree(HERE / "common", self.kernel / "common")
        for series, version in (("9.1.x", "9.1.3"), ("9.2.x", "9.2.5"), ("8.1.x", "8.1.9")):
            directory = self.kernel / series
            directory.mkdir()
            (directory / "build-args").write_text("KERNEL_VERSION=" + version + "\nKERNEL_SERIES=" + series + "\n")
        (self.kernel / "8.1.x/deprecated").touch()
        binary = self.root / "bin/linuxkit"
        binary.parent.mkdir()
        binary.write_text(FAKE_LINUXKIT)
        binary.chmod(0o755)
        self.state = self.root / "registry.json"
        self.state.write_text("{}")
        self.log = self.root / "queries.jsonl"
        environment = dict(os.environ, PATH=str(binary.parent) + os.pathsep + os.environ["PATH"],
                           PLAN_TEST_STATE=str(self.state), PLAN_TEST_LOG=str(self.log),
                           GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        for key in ("ARCH", "MAKEFLAGS", "MFLAGS", "MAKEOVERRIDES", "MAKELEVEL", "GNUMAKEFLAGS",
                    "LINUXKIT_PKG_ORG", "COMPILER_ARGS", "HASH_COMMIT", "DIRTY", "BUILD_COMMAND", "FORCE"):
            environment.pop(key, None)
        self.environment = patch.dict(os.environ, environment, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.git("init", "-q")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        self.commit()

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self):
        self.git("add", "kernel")
        self.git("commit", "-qm", "fixture")

    def result(self, **kwargs):
        return plan.plan(self.kernel, **kwargs)

    def test_all_existing_empty_matrices_and_complete_catalog(self):
        result = self.result()
        self.assertEqual(len(result["outputs"]), 24)
        self.assertEqual(len(result["reused"]), 24)
        self.assertFalse(result["has_builds"])
        self.assertEqual(result["kernel_matrix"], {"include": []})
        self.assertEqual(result["tool_matrix"], {"include": []})
        self.assertEqual({p["series"] for p in result["outputs"]}, {"9.1.x", "9.2.x"})
        for output in result["outputs"]:
            self.assertEqual(output["status"], "reuse")
            self.assertRegex(output["root_digest"], r"^sha256:[0-9a-f]{64}$")
            self.assertRegex(output["manifest_digest"], r"^sha256:[0-9a-f]{64}$")
        calls = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual(len(calls), 8, "one metadata query per image, not per architecture")
        self.assertTrue(all(args[:3] == ["pkg", "plan", "."] for args in calls))

    def test_one_missing_debug_platform_only(self):
        self.state.write_text(json.dumps({"missing": [["9.2.5", "debug", "linux/riscv64"]]}))
        result = self.result(riscv_builder="arm64")
        jobs = result["kernel_matrix"]["include"]
        self.assertEqual(len(jobs), 1)
        self.assertEqual((jobs[0]["series"], jobs[0]["variant"], jobs[0]["platform"]), ("9.2.x", "debug", "linux/riscv64"))
        self.assertEqual(jobs[0]["build_platform"], "linux/arm64")
        self.assertEqual(jobs[0]["dependencies"], [])
        argv = jobs[0]["argv"]
        self.assertEqual(argv[argv.index("--platforms") + 1], "linux/riscv64")
        self.assertTrue(result["has_builds"])
        self.assertFalse(result["has_tool_builds"])

    def test_tool_only_reuses_main_without_kernel_jobs(self):
        self.state.write_text(json.dumps({"missing": [["9.1.3", "bcc", "linux/arm64"]]}))
        result = self.result()
        self.assertFalse(result["has_kernel_builds"])
        self.assertTrue(result["has_tool_builds"])
        tool = result["tool_matrix"]["include"][0]
        dependency = next(p for p in result["outputs"] if p["id"] == tool["dependencies"][0])
        self.assertEqual(dependency["variant"], "kernel")
        self.assertEqual(dependency["status"], "reuse")
        self.assertEqual(dependency["platform"], tool["platform"])
        self.assertNotIn("manifest_digest", tool)

    def test_missing_everything_creates_two_dependency_aware_matrices(self):
        self.state.write_text('{"default_exists": false}')
        result = self.result()
        self.assertEqual(len(result["kernel_matrix"]["include"]), 12)
        self.assertEqual(len(result["tool_matrix"]["include"]), 12)
        self.assertEqual(result["reused"], [])
        kernels = {p["id"] for p in result["kernel_matrix"]["include"] if p["variant"] == "kernel"}
        for tool in result["tool_matrix"]["include"]:
            self.assertEqual(len(tool["dependencies"]), 1)
            self.assertIn(tool["dependencies"][0], kernels)

    def test_hash_comes_from_make_and_operational_changes_do_not_invalidate(self):
        before = self.result()["outputs"]
        with (self.kernel / "Makefile").open("a") as out:
            out.write("\n# An operational planner change\n")
        self.commit()
        self.assertEqual([p["reference"] for p in before], [p["reference"] for p in self.result()["outputs"]])
        compiler = self.kernel / "common/build-args-compiler"
        compiler.write_text("GCC_IMAGE=linuxkit/gcc:another-sdk\n")
        self.commit()
        after = self.result()["outputs"]
        self.assertTrue(all(old["input_hash"] != new["input_hash"] for old, new in zip(before, after)))
        self.assertTrue(all(old["reference"] != new["reference"] for old, new in zip(before, after)))

    def test_series_change_only_changes_that_series_identity(self):
        before = {p["id"]: p["reference"] for p in self.result()["outputs"]}
        args = self.kernel / "9.1.x/build-args"
        args.write_text(args.read_text().replace("9.1.3", "9.1.4"))
        self.commit()
        for item in self.result()["outputs"]:
            if item["series"] == "9.1.x":
                self.assertNotEqual(before[item["id"]], item["reference"])
            else:
                self.assertEqual(before[item["id"]], item["reference"])

    def test_architecture_and_compiler_file_overrides_match_recipes(self):
        compiler = self.kernel / "common/compiler override"
        compiler.write_text("GCC_IMAGE=linuxkit/gcc:override\n")
        self.commit()
        result = self.result(variables=["ARCH=aarch64", "COMPILER_ARGS=common/compiler override"])
        self.assertEqual(len(result["outputs"]), 8)
        for output in result["outputs"]:
            self.assertEqual(output["platform"], "linux/arm64")
            self.assertIn("common/compiler override", output["argv"])

    def test_errors_do_not_authorize_builds_or_replace_existing_plan(self):
        destination = self.root / "plan.json"
        destination.write_text("keep existing output")
        for state in ({"error": True}, {"omit_platform": True}):
            self.state.write_text(json.dumps(state))
            result = subprocess.run(["python3", str(HERE / "plan.py"), "--kernel-dir", str(self.kernel),
                                     "--output", str(destination)], capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")
            self.assertEqual(destination.read_text(), "keep existing output")

    def test_make_entry_point_only_outputs_json(self):
        result = subprocess.run(["make", "-s", "plan"], cwd=self.kernel, capture_output=True, text=True, check=True)
        self.assertFalse(json.loads(result.stdout)["has_builds"])
        self.assertEqual(result.stderr, "")
        narrowed = subprocess.run(["make", "-s", "plan", "ARCH=aarch64"], cwd=self.kernel,
                                  capture_output=True, text=True, check=True)
        outputs = json.loads(narrowed.stdout)["outputs"]
        self.assertEqual(len(outputs), 8)
        self.assertEqual({p["platform"] for p in outputs}, {"linux/arm64"})

    def test_make_intermediate_cleanup_does_not_hide_unknown_commands(self):
        dry_run = plan.run(["make", "--no-print-directory", "-n", "build"],
                           self.kernel, plan.make_environment())
        commands = [line for line in dry_run.splitlines() if not line.startswith("rm ")]
        # GNU Make 4 emits this cleanup line, including dependency-only targets
        # that macOS's GNU Make 3.81 leaves out. Keep coverage on either version.
        cleanup = (
            "rm builddebugkernel-9.1.3 buildkernel-9.2.5 buildtools-9.2.5 "
            "buildtool-9.1.3PARTbcc buildkerneldeps-9.1.3 builddebugkernel-9.2.5 "
            "buildtool-9.2.5PARTperf buildplainkernel-9.2.5 buildkerneldeps-9.2.5 "
            "buildtools-9.1.3 buildkernel-9.1.3 buildplainkernel-9.1.3 "
            "buildtool-9.2.5PARTbcc buildtool-9.1.3PARTperf"
        )
        with patch.object(plan, "run", return_value="\n".join([*commands, cleanup])):
            recipes = plan.recipes(self.kernel, "make", (), "linuxkit")
        self.assertEqual(len(recipes), 8)
        for command in ("rm unrelated-file", cleanup + " unrelated-file"):
            with self.subTest(command=command):
                with patch.object(plan, "run", return_value="\n".join([*commands, command])):
                    with self.assertRaisesRegex(ValueError, "unsupported build command"):
                        plan.recipes(self.kernel, "make", (), "linuxkit")

    def test_unsupported_force_is_rejected_and_parent_make_flags_do_not_leak(self):
        with self.assertRaisesRegex(ValueError, "unsupported planning build option"):
            self.result(variables=["FORCE=--force"])
        with patch.dict(os.environ, {"MAKEFLAGS": "--not-a-real-option", "MAKELEVEL": "99"}):
            self.assertFalse(self.result()["has_builds"])
        with self.assertRaisesRegex(ValueError, "unsupported build command"):
            self.result(variables=["BUILD_COMMAND=echo linuxkit pkg build ."])

    def test_org_override_is_recorded_for_execution(self):
        with patch.dict(os.environ, {"LINUXKIT_PKG_ORG": "registry.example/team"}):
            result = self.result()
        for output in result["outputs"]:
            self.assertTrue(output["reference"].startswith("registry.example/team/"))
            argv = output["argv"]
            self.assertEqual(argv[argv.index("--org") + 1], "registry.example/team")
        self.state.write_text('{"default_exists": false}')
        with patch.dict(os.environ, {"LINUXKIT_PKG_ORG": "registry.example/team"}):
            with self.assertRaisesRegex(ValueError, "planned regular-kernel reference differs"):
                self.result()


if __name__ == "__main__":
    unittest.main()
