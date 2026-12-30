#!/bin/sh
set -eu
# shellcheck source=kernel-target.sh
. /usr/local/lib/kernel-target.sh
# Override the compiler SDK's generic sysroot with the series' signed Alpine
# packages. Keep native host tools separate from target feature probes.
root=/target
export PKG_CONFIG_SYSROOT_DIR=$root
export PKG_CONFIG_LIBDIR=$root/usr/lib/pkgconfig:$root/usr/share/pkgconfig
export PKG_CONFIG_PATH=
cc="$CC --sysroot=$root"
cxx="$CXX --sysroot=$root"
case "${1:?Missing perf operation}" in
traceevent)
    make -C /build/libtraceevent -j "$(getconf _NPROCESSORS_ONLN)" \
        CC="$cc" CXX="$cxx" AR="$AR" LD="$LD" \
        prefix=/usr libdir=/usr/lib pkgconfig_dir=/usr/lib/pkgconfig V=1
    make -C /build/libtraceevent CC="$cc" AR="$AR" \
        prefix=/usr libdir=/usr/lib pkgconfig_dir=/usr/lib/pkgconfig DESTDIR="$root" install
    ;;
perf)
    mkdir -p /out
    # perf's automatic PYTHON_NATIVE detection assumes GNU multiarch -L paths.
    # Our python-config already reports the target sysroot; supply the host ABI
    # explicitly so that detection cannot replace all linker flags with a triple.
    python_native=$(python3 -c 'import sysconfig; print(sysconfig.get_config_var("MULTIARCH") or "")')
    python_suffix=$(target-python-config --extension-suffix)
    make -C /linux/tools/perf -j "$(getconf _NPROCESSORS_ONLN)" \
        ARCH="$KERNEL_ARCH" CROSS_COMPILE="$CROSS_COMPILE" \
        CC="$cc" CXX="$cxx" LD="$LD --sysroot=$root" AR="$AR" \
        HOSTCC=gcc HOSTLD=ld HOSTAR=ar PKG_CONFIG=pkg-config \
        PYTHON=python3 PYTHON_CONFIG=/usr/local/bin/target-python-config \
        PYTHON_NATIVE="$python_native" PYTHON_EXTENSION_SUFFIX="$python_suffix" \
        EXTRA_CFLAGS="--sysroot=$root -Wno-alloc-size -Wno-calloc-transposed-args" \
        LDFLAGS="--sysroot=$root -static" V=1
    "$STRIP" /linux/tools/perf/perf
    cp /linux/tools/perf/perf /out/perf
    # Keep the enabled/disabled feature record with the built tool for review.
    find /linux/tools/perf -maxdepth 1 -name 'FEATURE-DUMP*' -exec cp '{}' /out/ \;
    ;;
*) echo "Unknown perf operation: $1" >&2; exit 1 ;;
esac
