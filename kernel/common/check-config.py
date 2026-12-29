#!/usr/bin/env python3
"""Reject config drift except toolchain identity/version bookkeeping."""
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
    return [(name, before.get(name, 'n'), after.get(name, 'n'))
            for name in sorted(before.keys() | after.keys())
            if name not in IDENTITY and before.get(name, 'n') != after.get(name, 'n')]


if __name__ == '__main__':
    if len(sys.argv) != 3:
        sys.exit('Usage: check-config.py EXPECTED ACTUAL')
    differences = compare(*sys.argv[1:])
    for name, old, new in differences:
        print(f'{name}: {old} -> {new}', file=sys.stderr)
    if differences:
        sys.exit('Kernel configuration changed; review the target config. '
                 'Compiler feature and hardening changes are not ignored.')
