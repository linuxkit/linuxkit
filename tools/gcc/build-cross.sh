#!/bin/sh
set -eu

jobs=${JOBS:-4}
case "$jobs" in ''|*[!0-9]*|0) echo 'JOBS must be a positive integer' >&2; exit 1 ;; esac
host=$(gcc -dumpmachine)
case "$host" in
    x86_64-*) targets='aarch64-linux-musl riscv64-linux-musl' ;;
    aarch64-*) targets='x86_64-linux-musl riscv64-linux-musl' ;;
    *) echo "Cross-toolchains are not configured for build host $host" >&2; exit 1 ;;
esac
# musl-cross-make builds C/C++, binutils, libc and Linux UAPI headers together.
# Source downloads are disabled by the external SOURCES path in config.mak.
for target in $targets; do
    echo "Building GCC 14.2.0 for $target on $host ($jobs jobs)"
    log=/tmp/build-$target.log
    if make -C /build/musl-cross-make -j"$jobs" TARGET="$target" > "$log" 2>&1 &&
       make -C /build/musl-cross-make TARGET="$target" install >> "$log" 2>&1; then
        echo "Installed $target in /opt/cross"
    else
        tail -n 100 "$log" >&2
        exit 1
    fi
    # Keep patched sources for the second target, but not the previous objects.
    rm -rf /build/musl-cross-make/build
done
