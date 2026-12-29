"""Offline regression checks for tool selection and source integrity."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
VARIABLES = ('CC', 'CXX', 'CROSS_COMPILE', 'HOSTCC', 'HOSTCXX', 'TARGET_TRIPLE',
             'SYSROOT', 'AR', 'LD', 'READELF', 'STRIP', 'PKG_CONFIG_LIBDIR',
             'PKG_CONFIG_SYSROOT_DIR', 'PKG_CONFIG_PATH')


class ToolchainTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='gcc-toolchain-test-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.binary = self.root / 'bin'
        self.binary.mkdir()
        self.sysroot = self.root / 'sysroot'
        self.sysroot.mkdir()
        self.env = os.environ.copy()
        self.env.update(PATH=str(self.binary) + os.pathsep + self.env['PATH'],
                        MOCK_NATIVE='aarch64-alpine-linux-musl',
                        MOCK_SYSROOT=str(self.sysroot))
        for name in VARIABLES:
            self.env.pop(name, None)
        gcc = self.binary / 'gcc'
        gcc.write_text('''#!/bin/sh
case "$1" in
    -dumpmachine) echo "$MOCK_NATIVE" ;;
    -print-sysroot) echo "$MOCK_SYSROOT" ;;
    *) exit 1 ;;
esac
''')
        gcc.chmod(0o755)
        self.compiler = gcc
        self.add_cross('x86_64-linux-musl')
        self.add_cross('riscv64-linux-musl')

    def add_cross(self, triple):
        (self.binary / (triple + '-gcc')).symlink_to(self.compiler)

    def run_wrapper(self, *args):
        return subprocess.run([str(HERE / 'gcc-toolchain'), *args], env=self.env,
                              capture_output=True, text=True)

    def settings(self, target):
        code = 'import json, os; print(json.dumps({k: os.environ.get(k) for k in ' + repr(VARIABLES) + '}))'
        result = self.run_wrapper(target, sys.executable, '-c', code)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_all_host_target_pairs_and_aliases(self):
        for native, triple in [('amd64', 'x86_64-alpine-linux-musl'),
                               ('arm64', 'aarch64-alpine-linux-musl')]:
            self.env['MOCK_NATIVE'] = triple
            if native == 'amd64':
                self.add_cross('aarch64-linux-musl')
            for alias, target, cross in [('amd64', 'amd64', 'x86_64-linux-musl-'),
                                         ('x86_64', 'amd64', 'x86_64-linux-musl-'),
                                         ('arm64', 'arm64', 'aarch64-linux-musl-'),
                                         ('aarch64', 'arm64', 'aarch64-linux-musl-'),
                                         ('riscv64', 'riscv64', 'riscv64-linux-musl-')]:
                with self.subTest(native=native, alias=alias):
                    values = self.settings(alias)
                    prefix = '' if native == target else cross
                    self.assertEqual(values['CROSS_COMPILE'], prefix)
                    self.assertEqual(values['CC'], prefix + 'gcc')
                    self.assertEqual(values['CXX'], prefix + 'g++')
                    self.assertEqual(values['HOSTCC'], 'gcc')
                    self.assertEqual(values['HOSTCXX'], 'g++')
                    for key, executable in [('AR', 'ar'), ('LD', 'ld'),
                                            ('READELF', 'readelf'), ('STRIP', 'strip')]:
                        self.assertEqual(values[key], prefix + executable)
                    self.assertEqual(values['SYSROOT'], '/' if not prefix else str(self.sysroot))
                    if prefix:
                        self.assertEqual(values['PKG_CONFIG_PATH'], '')
                        self.assertEqual(values['PKG_CONFIG_SYSROOT_DIR'], str(self.sysroot))
                        self.assertTrue(all(path.startswith(str(self.sysroot) + '/')
                                            for path in values['PKG_CONFIG_LIBDIR'].split(':')))
                    else:
                        self.assertIsNone(values['PKG_CONFIG_LIBDIR'])

    def test_native_only_riscv(self):
        self.env['MOCK_NATIVE'] = 'riscv64-alpine-linux-musl'
        for binary in self.binary.glob('*-gcc'):
            binary.unlink()
        listed = self.run_wrapper('--list')
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual(listed.stdout, 'riscv64\n')
        self.assertEqual(self.settings('riscv64')['CC'], 'gcc')
        for target in ('amd64', 'arm64'):
            result = self.run_wrapper(target, 'false')
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('No ' + target + ' cross-compiler', result.stderr)

    def test_native_selection_clears_foreign_pkg_config(self):
        self.env.update(PKG_CONFIG_SYSROOT_DIR='/foreign',
                        PKG_CONFIG_LIBDIR='/foreign/lib/pkgconfig',
                        PKG_CONFIG_PATH='/foreign/override')
        native = self.settings('arm64')
        self.assertIsNone(native['PKG_CONFIG_SYSROOT_DIR'])
        self.assertIsNone(native['PKG_CONFIG_LIBDIR'])
        self.assertIsNone(native['PKG_CONFIG_PATH'])

    def test_cross_selection_clears_host_pkg_config_search_path(self):
        self.env['PKG_CONFIG_PATH'] = '/host/lib/pkgconfig'
        self.assertEqual(self.settings('amd64')['PKG_CONFIG_PATH'], '')

    def test_invalid_inputs_and_missing_sysroot_fail(self):
        for args in [(), ('bogus', 'false'), ('amd64',), ('--list', 'extra')]:
            with self.subTest(args=args):
                self.assertNotEqual(self.run_wrapper(*args).returncode, 0)
        self.env['MOCK_SYSROOT'] = str(self.root / 'missing')
        result = self.run_wrapper('amd64', 'false')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Missing sysroot', result.stderr)

    def test_command_arguments_and_exit_status_preserved(self):
        result = self.run_wrapper('arm64', sys.executable, '-c',
                                  'import sys; print(sys.argv[1:]); sys.exit(7)',
                                  'argument with spaces', '$literal')
        self.assertEqual(result.returncode, 7)
        self.assertEqual(result.stdout.strip(), "['argument with spaces', '$literal']")

    def test_cached_source_hash_is_verified(self):
        source = self.root / 'archive.tar.gz'
        source.write_bytes(b'verified fixture')
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        lock = self.root / 'sources.lock'
        lock.write_text('# fixture\n' + digest + ' archive.tar.gz https://invalid.example/archive\n')
        # Supply sha256sum on macOS too, without requiring GNU coreutils.
        checksum = self.binary / 'sha256sum'
        checksum.write_text('#!' + sys.executable + '''
import hashlib, sys
line = sys.stdin.readline()
digest, path = line.split(None, 1)
with open(path.strip(), 'rb') as stream:
    sys.exit(0 if hashlib.sha256(stream.read()).hexdigest() == digest else 1)
''')
        checksum.chmod(0o755)
        def fetch():
            return subprocess.run([str(HERE / 'fetch-sources.sh'), str(lock), str(self.root)],
                                  env=self.env, capture_output=True, text=True)
        self.assertEqual(fetch().returncode, 0)
        source.write_bytes(b'corrupt fixture')
        self.assertNotEqual(fetch().returncode, 0)


if __name__ == '__main__':
    unittest.main()
