#!/usr/bin/env python3
"""Reject config drift except bookkeeping and unused native-CPU detection."""
import re
import sys
from pathlib import Path

IDENTITY = {'CONFIG_CC_VERSION_TEXT', 'CONFIG_AS_VERSION', 'CONFIG_LD_VERSION'}


def settings(path):
    result = {}
    for line in Path(path).read_text().splitlines():
        if line.startswith('CONFIG_') and '=' in line:
            name, value = line.split('=', 1)
            result[name] = value
        else:
            match = re.fullmatch(r'# (CONFIG_\w+) is not set', line)
            if match:
                result[match[1]] = 'n'
    return result


def compare(expected, actual):
    before, after = settings(expected), settings(actual)
    ignored = set(IDENTITY)
    # Cross-compilers may not accept -march=native. This capability only gates
    # X86_NATIVE_CPU; it does not change generic x86-64 code generation while
    # that option is disabled. Apply this in both directions because exported
    # module helpers are prepared with a target-native compiler.
    if (before.get('CONFIG_X86_NATIVE_CPU', 'n') == 'n'
            and after.get('CONFIG_X86_NATIVE_CPU', 'n') == 'n'
            and before.get('CONFIG_CC_HAS_MARCH_NATIVE', 'n') in ('y', 'n')
            and after.get('CONFIG_CC_HAS_MARCH_NATIVE', 'n') in ('y', 'n')):
        ignored.add('CONFIG_CC_HAS_MARCH_NATIVE')
    return [(name, before.get(name, 'n'), after.get(name, 'n'))
            for name in sorted(before.keys() | after.keys())
            if name not in ignored and before.get(name, 'n') != after.get(name, 'n')]


if __name__ == '__main__':
    if len(sys.argv) != 3:
        sys.exit('Usage: check-config.py EXPECTED ACTUAL')
    differences = compare(*sys.argv[1:])
    for name, old, new in differences:
        print(f'{name}: {old} -> {new}', file=sys.stderr)
    if differences:
        sys.exit('Kernel configuration changed; review the target config. '
                 'Compiler feature and hardening changes are not ignored.')
