"""Offline integration tests: python3 -m unittest -v test_retag.py."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import retag


HERE = Path(__file__).resolve().parent
FAKE_LINUXKIT = '''#!/usr/bin/env python3
import os
from pathlib import Path
import sys
args = sys.argv[1:]
if args[:2] == ["pkg", "show-tag"]:
    def option(name):
        return args[args.index(name) + 1]
    image = next(line.split(":", 1)[1].strip() for line in
                 Path(option("--build-yml")).read_text().splitlines()
                 if line.startswith("image:"))
    print("linuxkit/" + image + ":" + option("--tag").replace("{{.Hash}}", option("--hash")))
elif args[:2] == ["pkg", "remote-tag"]:
    log = Path(os.environ["RETAG_TEST_LOG"])
    with log.open("a") as stream:
        stream.write(" ".join(args[2:]) + "\\n")
    if os.environ.get("RETAG_TEST_FAIL"):
        sys.exit(7)
else:
    sys.exit("unexpected linuxkit command: " + repr(args))
'''


class RetagTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="retag-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.kernel = self.root / "kernel"
        self.kernel.mkdir()
        files = ["Makefile", "retag.py", "common/Dockerfile",
                 "common/build-kernel.yml", "common/build-bcc.yml", "common/build-perf.yml",
                 "common/build-args-compiler",
                 "6.6.x/build-args", "6.12.x/build-args", "6.18.x/build-args"]
        for name in files:
            target = self.kernel / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(HERE / name, target)
        binary = self.root / "bin" / "linuxkit"
        binary.parent.mkdir()
        binary.write_text(FAKE_LINUXKIT)
        binary.chmod(0o755)
        self.log = self.root / "copies.log"
        self.env = retag.make_environment()
        self.env.update(PATH=str(binary.parent) + os.pathsep + os.environ["PATH"],
                        RETAG_TEST_LOG=str(self.log), GIT_CONFIG_NOSYSTEM="1")
        self.git("init", "-q")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "user.name", "Test")
        self.commit()
        self.git("branch", "source")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.root, env=self.env,
                              check=True, capture_output=True, text=True).stdout.strip()

    def commit(self):
        self.git("add", "kernel")
        self.git("commit", "-qm", "fixture")

    def make(self, *args, source="source"):
        return subprocess.run(["make", "--no-print-directory", *args, "retag", "FROM=" + source],
                              cwd=self.kernel, env=self.env, capture_output=True, text=True)

    def change_recipe(self):
        with (self.kernel / "Makefile").open("a") as stream:
            stream.write("\nkernel_build_args += --build-arg RETAG_TEST=changed\n")
        self.commit()

    def test_preview_and_execution_match_without_switching_branch(self):
        # Simulate a historical revision with different hashing rules.
        with (self.kernel / "Makefile").open("a") as stream:
            stream.write("\nseries_hash=" + "a" * 40 + "\n")
        self.commit()
        self.git("branch", "-f", "source")
        shutil.copyfile(HERE / "Makefile", self.kernel / "Makefile")
        self.commit()
        before = self.git("rev-parse", "HEAD")
        preview = self.make("-n")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        commands = [line for line in preview.stdout.splitlines() if line.startswith("linuxkit pkg remote-tag ")]
        self.assertEqual(len(commands), 12)
        self.assertTrue(all("a" * 40 in line for line in commands))
        self.assertFalse(self.log.exists())
        executed = self.make()
        self.assertEqual(executed.returncode, 0, executed.stderr)
        self.assertEqual(self.log.read_text().splitlines(),
                         [line.removeprefix("linuxkit pkg remote-tag ") for line in commands])
        self.assertEqual(self.git("rev-parse", "HEAD"), before)
        self.assertEqual(self.git("status", "--porcelain", "--", "kernel"), "")

    def test_identical_tags_are_skipped(self):
        result = self.make()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("No tags need copying", result.stderr)
        self.assertFalse(self.log.exists())

    def test_dirty_tags_and_mismatched_releases(self):
        args = self.kernel / "6.6.x/build-args"
        args.write_text(args.read_text().replace("6.6.71", "6.6.72"))
        result = self.make("-n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Destination uses -dirty tags", result.stderr)
        self.assertEqual(result.stdout.count("linuxkit pkg remote-tag "), 8)
        self.assertEqual(result.stderr.count("Skipping source-only image"), 4)
        self.assertEqual(result.stderr.count("Skipping destination-only image"), 4)
        self.assertFalse(self.log.exists())

    def test_execution_stops_on_first_failure(self):
        self.change_recipe()
        self.env["RETAG_TEST_FAIL"] = "1"
        result = self.make()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(self.log.read_text().splitlines()), 1)

    def test_invalid_source_fails_without_copying(self):
        result = self.make("-n", source="does-not-exist")
        # The helper must fail during planning, before invoking any remote tags.
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.log.exists())

    def test_make_flag_detection(self):
        for flags, expected in [("n -- FROM=source", True), ("kn", True),
                                ("--no-print-directory", False), ("", False),
                                (" --no-print-directory -n -- FROM=source", True),
                                ("t", True), ("q", True), ("--dry-run", True)]:
            with self.subTest(flags=flags), patch.dict(os.environ, MAKEFLAGS=flags):
                self.assertEqual(retag.make_dry_run(), expected)


if __name__ == "__main__":
    unittest.main()
