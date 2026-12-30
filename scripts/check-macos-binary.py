#!/usr/bin/env python3
"""Verify a thin macOS release executable's architecture and deployment target."""

import argparse
from pathlib import Path
import re
import struct
import subprocess
import sys


def version(text):
    if not re.fullmatch(r'\d+(?:\.\d+){0,2}', text):
        raise ValueError(f'invalid macOS version: {text}')
    parts = tuple(map(int, text.split('.')))
    return parts + (0,) * (3 - len(parts))


def check(path, arch, minimum):
    with path.open('rb') as binary:
        header = binary.read(32)
    if len(header) != 32:
        raise ValueError(f'{path}: incomplete Mach-O header')
    magic, cpu, _, filetype, *_ = struct.unpack('<8I', header)
    expected_cpu = {'amd64': 0x01000007, 'arm64': 0x0100000C}[arch]
    if magic != 0xFEEDFACF or filetype != 2 or cpu != expected_cpu:
        raise ValueError(f'{path}: expected a thin {arch} Mach-O executable')
    result = subprocess.run(['xcrun', 'vtool', '-show-build', str(path)],
                            check=True, capture_output=True, text=True)
    # The version field in LC_BUILD_VERSION describes the linker tool, not
    # the deployment target. Only the legacy load command uses that field.
    if re.search(r'^\s*cmd LC_BUILD_VERSION\s*$', result.stdout, re.MULTILINE):
        if not re.search(r'^\s*platform MACOS\s*$', result.stdout, re.MULTILINE):
            raise ValueError(f'{path}: expected the macOS platform')
        field = 'minos'
    elif re.search(r'^\s*cmd LC_VERSION_MIN_MACOSX\s*$', result.stdout, re.MULTILINE):
        field = 'version'
    else:
        raise ValueError(f'{path}: missing macOS deployment load command')
    targets = re.findall(r'^\s*' + field + r'\s+(\d+(?:\.\d+){0,2})\s*$',
                         result.stdout, re.MULTILINE)
    if len(targets) != 1 or version(targets[0]) != version(minimum):
        raise ValueError(f'{path}: expected minimum macOS {minimum}, found {targets}')
    print(f'{path}: {arch}, minimum macOS {targets[0]}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--arch', required=True, choices=['arm64', 'amd64'])
    parser.add_argument('--minimum', required=True)
    parser.add_argument('binary', type=Path)
    args = parser.parse_args()
    try:
        version(args.minimum)
        check(args.binary, args.arch, args.minimum)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
