#!/bin/sh
# Build-time and manually repeatable compiler, libc, binutils and plugin checks.
set -eu
export LC_ALL=C

if [ "${1:-}" != --target ]; then
    [ "$#" -eq 0 ] || { echo 'Usage: check-toolchains.sh' >&2; exit 1; }
    native=$(gcc -dumpmachine)
    available=$(gcc-toolchain --list)
    case "$native" in
        x86_64-*|aarch64-*) required='amd64 arm64 riscv64' ;;
        riscv64-*) required=riscv64 ;;
        *) echo "Unsupported native compiler: $native" >&2; exit 1 ;;
    esac
    printf 'target\ttriple\tversion\tsysroot\tplugin_headers\n'
    for target in $required; do
        echo "$available" | grep -qx "$target" || {
            echo "Required toolchain missing: $target" >&2; exit 1;
        }
        gcc-toolchain "$target" "$0" --target "$target"
    done
    exit 0
fi

target=${2:?Missing check target}
case "$target" in
    amd64) machine='Advanced Micro Devices X86-64'; loader=x86_64 ;;
    arm64) machine=AArch64; loader=aarch64 ;;
    riscv64) machine=RISC-V; loader=riscv64 ;;
    *) exit 1 ;;
esac
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT HUP INT TERM
cd "$work"
version=$($CC -dumpfullversion)
[ "$version" = 14.2.0 ] || {
    echo "Expected GCC 14.2.0, found $version for $target" >&2; exit 1;
}
[ "$($CXX -dumpfullversion)" = "$version" ]
[ "$($CC -dumpmachine)" = "$TARGET_TRIPLE" ]
plugin=$($CC -print-file-name=plugin)
test -f "$plugin/include/gcc-plugin.h"
test -f "$($CC -print-file-name=libgcc.a)"
cat > test.c <<'SRC'
#include <linux/types.h>
#include <pthread.h>
#include <stdio.h>
_Static_assert(sizeof(void *) == 8, "A 64-bit target is required");
int main(void) { printf("thread %lu\n", (unsigned long)pthread_self()); return 0; }
SRC
cat > test.cc <<'SRC'
#include <iostream>
int main() { std::cout << "C++ toolchain works\n"; return 0; }
SRC
cat > plugin.cc <<'SRC'
#include "gcc-plugin.h"
#include "plugin-version.h"
int plugin_is_GPL_compatible;
int plugin_init(struct plugin_name_args *, struct plugin_gcc_version *version)
{
    return !plugin_default_version_check(version, &gcc_version);
}
SRC
# GCC plugins execute in the compiler process: compile them for the build host,
# against the selected target compiler's plugin headers, then actually load one.
$HOSTCXX -shared -fPIC -fno-rtti -fno-exceptions -I"$plugin/include" \
    plugin.cc -o plugin.so
$CC -fplugin="$work/plugin.so" -pthread test.c -o test-c
$CC -static -pthread test.c -o test-c-static
$CXX test.cc -o test-cxx
$CXX -static test.cc -o test-cxx-static
for binary in test-c test-c-static test-cxx test-cxx-static; do
    $READELF -h "$binary" | grep -q "Machine:.*$machine"
done
if [ "$target" = riscv64 ]; then
    $READELF -h test-c | grep -q 'Flags:.*double-float ABI'
fi
$READELF -l test-c | grep -q "/lib/ld-musl-$loader.so.1"
$OBJCOPY --only-keep-debug test-c test-c.debug
$STRIP --strip-debug test-c
$READELF -h test-c | grep -q "Machine:.*$machine"
$AR cr libtest.a test-c.debug
$RANLIB libtest.a
if [ -z "$CROSS_COMPILE" ]; then
    ./test-c >&2
    ./test-c-static >&2
    ./test-cxx >&2
    ./test-cxx-static >&2
fi
printf '%s\t%s\t%s\t%s\t%s\n' "$target" "$TARGET_TRIPLE" "$version" "$SYSROOT" "$plugin/include"
echo "Verified $target compiler, C/C++ dynamic/static linking, ELF, binutils and host-loaded GCC plugin" >&2
