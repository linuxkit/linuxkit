"""Offline architecture/hash checks, included in make -C kernel test."""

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

    def test_compiler_selection_changes_hash_and_builder_alias(self):
        before = self.commands("build", "DIRTY=")
        compiler = self.kernel / "common/build-args-compiler"
        compiler.write_text("GCC_IMAGE=linuxkit/gcc:alternate-toolchain\n")
        after = self.commands("build", "DIRTY=")
        self.assertTrue(all(old[old.index("--hash") + 1] != new[new.index("--hash") + 1]
                            for old, new in zip(before, after)))
        alias = self.make("tagbuilder-" + self.version, "DIRTY=").stdout
        self.assertIn("linuxkit pkg remote-tag linuxkit/gcc:alternate-toolchain ", alias)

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
