"""Offline architecture/hash checks, included in make -C kernel test."""

import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
ALIASES = {"x86_64": "amd64", "amd64": "amd64",
           "aarch64": "arm64", "arm64": "arm64", "riscv64": "riscv64"}


class MakefileTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="kernel-make-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.kernel = self.root / "kernel"
        self.kernel.mkdir()
        shutil.copyfile(HERE / "Makefile", self.kernel / "Makefile")
        shutil.copytree(HERE / "common", self.kernel / "common")
        self.versions = []
        for args in sorted(HERE.glob("*/build-args")):
            if (args.parent / "deprecated").exists():
                continue
            target = self.kernel / args.parent.name
            target.mkdir()
            shutil.copyfile(args, target / "build-args")
            values = dict(line.split("=", 1) for line in args.read_text().splitlines()
                          if "=" in line)
            self.versions.append(values["KERNEL_VERSION"])
        self.version = self.versions[0]
        self.env = os.environ.copy()
        for name in ("ARCH", "MAKEFLAGS", "MFLAGS", "MAKEOVERRIDES", "GNUMAKEFLAGS"):
            self.env.pop(name, None)
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        for args in (("init", "-q"), ("add", "kernel"),
                     ("-c", "user.name=Test", "-c", "user.email=test@example.com",
                      "commit", "-qm", "fixture")):
            subprocess.run(["git", *args], cwd=self.root, env=self.env,
                           check=True, capture_output=True)

    def make(self, target, *options, check=True):
        return subprocess.run(["make", "--no-print-directory", "-n", target, *options],
                              cwd=self.kernel, env=self.env, check=check,
                              capture_output=True, text=True)

    def commands(self, target, *options):
        return [shlex.split(line) for line in self.make(target, *options).stdout.splitlines()
                if line.startswith("linuxkit pkg build ")]

    def test_default_and_empty_arch_build_all_components(self):
        for options in ((), ("ARCH=",)):
            for target, count in (("build", 4 * len(self.versions)),
                                  ("build-" + self.version, 4),
                                  ("buildkernel-" + self.version, 2),
                                  ("buildplainkernel-" + self.version, 1),
                                  ("builddebugkernel-" + self.version, 1),
                                  ("buildtools-" + self.version, 2)):
                with self.subTest(target=target, options=options):
                    commands = self.commands(target, *options)
                    self.assertEqual(len(commands), count)
                    for cmd in commands:
                        self.assertEqual(cmd.count("--platforms"), 1)
                        self.assertEqual(cmd[cmd.index("--platforms") + 1],
                                         "linux/amd64,linux/arm64,linux/riscv64")

    def test_aliases_and_component_targets(self):
        for arch, platform in ALIASES.items():
            for target, count in (("build", 4 * len(self.versions)),
                                  ("build-" + self.version, 4),
                                  ("buildkernel-" + self.version, 2),
                                  ("buildplainkernel-" + self.version, 1),
                                  ("builddebugkernel-" + self.version, 1),
                                  ("buildtools-" + self.version, 2)):
                with self.subTest(arch=arch, target=target):
                    commands = self.commands(target, "ARCH=" + arch)
                    self.assertEqual(len(commands), count)
                    for cmd in commands:
                        self.assertEqual(cmd.count("--platforms"), 1)
                        self.assertEqual(cmd[cmd.index("--platforms") + 1],
                                         "linux/" + platform)

    def test_invalid_arch_fails_before_any_build(self):
        for arch in ("sparc", "linux/amd64", "amd64,arm64", "amd64 arm64", "%"):
            with self.subTest(arch=arch):
                result = self.make("build", "ARCH=" + arch, check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Invalid ARCH", result.stderr)
                self.assertNotIn("linuxkit pkg build", result.stdout)

    def test_config_tooling_keeps_one_native_platform(self):
        binary = self.root / "bin"
        binary.mkdir()
        uname = binary / "uname"
        uname.write_text("#!/bin/sh\necho aarch64\n")
        uname.chmod(0o755)
        self.env["PATH"] = str(binary) + os.pathsep + self.env["PATH"]
        for target in ("kconfig", "kconfigx"):
            for options in ((), ("ARCH=",), ("KCONFIG_TAG=test",)):
                with self.subTest(target=target, options=options):
                    output = self.make(target, *options).stdout
                    self.assertEqual(output.count("--platform linux/arm64"), 1)
                    self.assertIn("linuxkit/" + target + ":aarch64", output)
            for arch, platform in ALIASES.items():
                with self.subTest(target=target, arch=arch):
                    output = self.make(target, "ARCH=" + arch).stdout
                    self.assertEqual(output.count("--platform linux/" + platform), 1)
                    config_arch = {"amd64": "x86_64", "arm64": "aarch64"}.get(arch, arch)
                    self.assertIn("linuxkit/" + target + ":" + config_arch, output)

    def test_compiler_selection_changes_hash_but_alias_follows_published_kernel(self):
        before = self.commands("build", "DIRTY=")
        compiler = self.kernel / "common/build-args-compiler"
        compiler.write_text("GCC_IMAGE=linuxkit/gcc:alternate-toolchain\n")
        after = self.commands("build", "DIRTY=")
        self.assertTrue(all(old[old.index("--hash") + 1] != new[new.index("--hash") + 1]
                            for old, new in zip(before, after)))
        alias = self.make("tagbuilder-" + self.version, "DIRTY=").stdout
        self.assertIn("linuxkit pkg remote-tag --from-label "
                      "org.mobyproject.linuxkit.kernel.buildimage "
                      f"linuxkit/kernel:{self.version} linuxkit/kernel:{self.version}-builder", alias)
        self.assertNotIn("alternate-toolchain", alias)
        self.assertNotIn("linuxkit pkg build", alias)

    def test_parallel_publication_tags_builder_after_pushing_kernel(self):
        binary = self.root / "bin"
        binary.mkdir()
        log = self.root / "publish.jsonl"
        marker = self.root / "kernel-published"
        cli = binary / "linuxkit"
        cli.write_text('''#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
args = sys.argv[1:]
if args[:2] == ["pkg", "show-tag"]:
    def option(name, default=""):
        return args[args.index(name)+1] if name in args else default
    image = next(line.split(":", 1)[1].strip() for line in
                 Path(option("--build-yml")).read_text().splitlines()
                 if line.startswith("image:"))
    print("linuxkit/" + image + ":" + option("--tag").replace("{{.Hash}}", option("--hash")))
    sys.exit(0)
if args[:2] == ["cache", "push"]:
    time.sleep(0.05)
    if "--remote-name" in args and args[-1] == os.environ["MAKE_TEST_KERNEL"]:
        Path(os.environ["MAKE_TEST_MARKER"]).touch()
elif args[:2] == ["pkg", "remote-tag"]:
    if not Path(os.environ["MAKE_TEST_MARKER"]).exists():
        sys.exit("builder alias attempted before kernel publication")
elif args[:2] != ["pkg", "build"]:
    sys.exit("unexpected command: " + repr(args))
with Path(os.environ["MAKE_TEST_LOG"]).open("a") as stream:
    stream.write(json.dumps(args) + "\\n")
''')
        cli.chmod(0o755)
        env = dict(self.env, PATH=str(binary) + os.pathsep + self.env["PATH"],
                   MAKE_TEST_LOG=str(log), MAKE_TEST_MARKER=str(marker),
                   MAKE_TEST_KERNEL="linuxkit/kernel:" + self.version)
        result = subprocess.run(["make", "--no-print-directory", "-j4", "push-" + self.version],
                                cwd=self.kernel, env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        commands = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual(commands[-1], ["pkg", "remote-tag", "--from-label",
                                       "org.mobyproject.linuxkit.kernel.buildimage",
                                       "linuxkit/kernel:" + self.version,
                                       "linuxkit/kernel:" + self.version + "-builder"])
        self.assertEqual(sum(cmd[:2] == ["cache", "push"] for cmd in commands), 8)

    def test_platform_selection_preserves_hashes_and_tags(self):
        def identities(options):
            return [(cmd[cmd.index("--hash") + 1], cmd[cmd.index("--tag") + 1])
                    for cmd in self.commands("build", *options)]

        expected = identities(())
        for arch in ALIASES:
            with self.subTest(arch=arch):
                self.assertEqual(identities(("ARCH=" + arch,)), expected)
        with (self.kernel / "Makefile").open("a") as stream:
            stream.write("\nkernel_build_args += --build-arg TEST=changed\n")
        # Ignore the dirty marker to establish that the recipe changes the fingerprint.
        changed = identities(("DIRTY=",))
        self.assertTrue(all(before[0] != after[0] for before, after in zip(expected, changed)))


if __name__ == "__main__":
    unittest.main()
