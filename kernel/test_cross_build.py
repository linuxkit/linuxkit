"""Offline cross-build contracts; these tests never compile a kernel."""
import importlib.util
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest

HERE = Path(__file__).resolve().parent


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, HERE / 'common' / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


config = load('check_config', 'check-config.py')
microcode = load('microcode', 'microcode.py')


class CrossBuildTests(unittest.TestCase):
    def test_target_architectures(self):
        for target, expected in [('amd64', 'x86:x86_64:x86_64'),
                                 ('arm64', 'arm64:aarch64:aarch64'),
                                 ('riscv64', 'riscv:riscv64:riscv64')]:
            env = dict(os.environ, TARGETARCH=target)
            result = subprocess.run(['sh', '-c', '. "$1"; printf "%s:%s:%s" "$KERNEL_ARCH" "$CONFIG_ARCH" "$ALPINE_ARCH"',
                                     'sh', str(HERE / 'common/kernel-target.sh')],
                                    env=env, capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout, expected)
        result = subprocess.run(['sh', '-c', '. "$1"', 'sh', str(HERE / 'common/kernel-target.sh')],
                                env=dict(os.environ, TARGETARCH='sparc'), capture_output=True)
        self.assertNotEqual(result.returncode, 0)

    def test_only_toolchain_bookkeeping_differences_are_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            before, after = [Path(directory) / name for name in ('before', 'after')]
            before.write_text('CONFIG_CC_VERSION_TEXT="Alpine"\nCONFIG_AS_VERSION=24301\nCONFIG_LD_VERSION=24301\nCONFIG_GCC_VERSION=140200\nCONFIG_GCC_PLUGIN_STACKLEAK=y\nCONFIG_MODVERSIONS=y\n')
            after.write_text(before.read_text().replace('Alpine', 'LinuxKit').replace('24301', '24400'))
            self.assertEqual(config.compare(before, after), [])
            for key in ('CONFIG_GCC_PLUGIN_STACKLEAK', 'CONFIG_MODVERSIONS', 'CONFIG_GCC_VERSION'):
                after.write_text(before.read_text().replace(key + '=', key + '=CHANGED'))
                self.assertTrue(config.compare(before, after), key)

    def test_microcode_newc_archive(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / '06-01-02').write_bytes(struct.pack('<I', 1))
            (root / '06-02-01').write_bytes(struct.pack('<I', 2))
            (root / 'README').write_text('excluded')
            archive = microcode.archive(root)
            self.assertEqual(len(archive) % 512, 0)
            offset, entries = 0, {}
            while True:
                self.assertEqual(archive[offset:offset+6], b'070701')
                fields = [int(archive[offset+6+i*8:offset+14+i*8], 16) for i in range(13)]
                offset += 110
                name = archive[offset:offset+fields[11]-1].decode()
                offset = (offset + fields[11] + 3) & ~3
                entries[name] = archive[offset:offset+fields[6]]
                offset = (offset + fields[6] + 3) & ~3
                if name == 'TRAILER!!!':
                    break
            self.assertEqual(entries['kernel/x86/microcode/GenuineIntel.bin'], struct.pack('<II', 1, 2))
            self.assertEqual(set(entries), {'kernel', 'kernel/x86', 'kernel/x86/microcode',
                                           'kernel/x86/microcode/GenuineIntel.bin', 'TRAILER!!!'})


if __name__ == '__main__':
    unittest.main()
