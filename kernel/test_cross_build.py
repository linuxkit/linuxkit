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

    def test_unused_native_cpu_detection_can_differ_in_both_directions(self):
        with tempfile.TemporaryDirectory() as directory:
            native, cross = [Path(directory) / name for name in ('native', 'cross')]
            native.write_text('CONFIG_X86_64=y\nCONFIG_CC_HAS_MARCH_NATIVE=y\n'
                              '# CONFIG_X86_NATIVE_CPU is not set\nCONFIG_MODVERSIONS=y\n')
            cross.write_text(native.read_text().replace('CONFIG_CC_HAS_MARCH_NATIVE=y',
                                                        '# CONFIG_CC_HAS_MARCH_NATIVE is not set'))
            self.assertEqual(config.compare(native, cross), [])
            self.assertEqual(config.compare(cross, native), [])
            # Other feature changes must still be rejected alongside this one.
            cross.write_text(cross.read_text().replace('CONFIG_MODVERSIONS=y',
                                                      '# CONFIG_MODVERSIONS is not set'))
            self.assertEqual(config.compare(native, cross), [('CONFIG_MODVERSIONS', 'y', 'n')])

    def test_native_cpu_detection_drift_is_rejected_when_optimization_enabled(self):
        with tempfile.TemporaryDirectory() as directory:
            before, after = [Path(directory) / name for name in ('before', 'after')]
            for old_native, new_native in [('y', 'y'), ('y', 'n'), ('n', 'y')]:
                with self.subTest(before=old_native, after=new_native):
                    before.write_text('CONFIG_CC_HAS_MARCH_NATIVE=y\n'
                                      f'CONFIG_X86_NATIVE_CPU={old_native}\n')
                    after.write_text('# CONFIG_CC_HAS_MARCH_NATIVE is not set\n'
                                     f'CONFIG_X86_NATIVE_CPU={new_native}\n')
                    self.assertIn(('CONFIG_CC_HAS_MARCH_NATIVE', 'y', 'n'),
                                  config.compare(before, after))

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
