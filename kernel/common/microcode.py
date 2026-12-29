#!/usr/bin/env python3
"""Package Intel's pinned microcode data as an uncompressed early newc archive."""
import stat
import sys
from pathlib import Path


def archive(directory):
    blobs = sorted(Path(directory).glob('[0-9a-f][0-9a-f]-[0-9a-f][0-9a-f]-[0-9a-f][0-9a-f]'))
    if not blobs:
        raise ValueError('No Intel microcode files found')
    entries = [(name, stat.S_IFDIR | 0o755, b'') for name in
               ('kernel', 'kernel/x86', 'kernel/x86/microcode')]
    entries += [('kernel/x86/microcode/GenuineIntel.bin', stat.S_IFREG | 0o644,
                 b''.join(blob.read_bytes() for blob in blobs)), ('TRAILER!!!', 0, b'')]
    out = bytearray()
    for inode, (name, mode, data) in enumerate(entries, 1):
        encoded = name.encode() + b'\0'
        fields = (inode, mode, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(encoded), 0)
        out.extend(b'070701' + ''.join(f'{value:08x}' for value in fields).encode())
        out.extend(encoded)
        out.extend(b'\0' * (-len(out) % 4))
        out.extend(data)
        out.extend(b'\0' * (-len(out) % 4))
    out.extend(b'\0' * (-len(out) % 512))
    return out


if __name__ == '__main__':
    Path(sys.argv[2]).write_bytes(archive(sys.argv[1]))
