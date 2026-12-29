#!/bin/sh
set -eu
# shellcheck source=kernel-target.sh
. /usr/local/lib/kernel-target.sh

case "${1:?Missing build operation}" in
configure)
    config=/linux/$KERNEL_DEFCONFIG
    cp "/src/$KERNEL_SERIES/config-$CONFIG_ARCH" "$config"
    if [ -n "${EXTRA:-}" ]; then
        test -d "/src/$KERNEL_SERIES$EXTRA" || {
            echo "Missing variant directory: $KERNEL_SERIES$EXTRA" >&2; exit 1;
        }
        if [ -f "/src/$KERNEL_SERIES$EXTRA/config-$CONFIG_ARCH" ]; then
            cat "/src/$KERNEL_SERIES$EXTRA/config-$CONFIG_ARCH" >> "$config"
        fi
    fi
    sed -i "s/CONFIG_LOCALVERSION=\"-linuxkit\"/CONFIG_LOCALVERSION=\"-linuxkit${EXTRA:-}${DEBUG:-}\"/" "$config"
    if [ -n "${DEBUG:-}" ]; then
        sed -i 's/CONFIG_PANIC_ON_OOPS=y/# CONFIG_PANIC_ON_OOPS is not set/' "$config"
        cat "/src/common/config$DEBUG" >> "$config"
    fi
    kernel-make defconfig
    kernel-make olddefconfig
    if [ -z "${EXTRA:-}${DEBUG:-}" ]; then
        check-config.py "$config" .config
    fi
    ;;
build)
    kernel-make -j "$(getconf _NPROCESSORS_ONLN)" KCFLAGS=-fno-pie
    case "$TARGETARCH" in
        amd64) cp arch/x86/boot/bzImage /out/kernel ;;
        arm64|riscv64)
            if [ -f "arch/$KERNEL_ARCH/boot/Image.gz" ]; then
                cp "arch/$KERNEL_ARCH/boot/Image.gz" /out/kernel
            elif [ -f "arch/$KERNEL_ARCH/boot/vmlinuz.efi" ]; then
                cp "arch/$KERNEL_ARCH/boot/vmlinuz.efi" /out/kernel
            else
                echo "Missing boot image for $TARGETARCH" >&2; exit 1
            fi ;;
    esac
    cp System.map /out/
    if [ -n "${DEBUG:-}" ]; then cp vmlinux /out/; fi
    ;;
install)
    kernel-make INSTALL_MOD_PATH=/tmp/kernel-modules modules_install
    version=$(kernel-make -s kernelrelease)
    modules=/tmp/kernel-modules/lib/modules/$version
    test -d "$modules"
    rm -f "$modules/build" "$modules/source"
    ln -s "/usr/src/linux-headers-$version" "$modules/build"
    if [ "$TARGETARCH" = arm64 ]; then
        kernel-make INSTALL_DTBS_PATH=/tmp/kernel-modules/boot/dtb dtbs_install
    fi
    tar -C /tmp/kernel-modules -cf /out/kernel.tar .
    kernel-make INSTALL_HDR_PATH=/tmp/kernel-headers/usr headers_install
    tar -C /tmp/kernel-headers -cf /out/kernel-headers.tar usr
    mkdir -p /development-input
    cp .config /development-input/config
    cp Module.symvers /development-input/Module.symvers
    cp include/generated/utsrelease.h /development-input/utsrelease.h
    # Compare the module-builder smoke test against a module from this build.
    reference_module=$(find "$modules" -type f -name '*.ko*' -print -quit)
    if [ -n "$reference_module" ]; then
        modinfo -F vermagic "$reference_module" > /development-input/vermagic
    fi
    # Randomized-layout module helpers must use the original kernel's seed.
    for seed in scripts/gcc-plugins/randomize_layout_seed.h include/generated/randstruct_hash.h; do
        if [ -f "$seed" ]; then
            mkdir -p "/development-input/$(dirname "$seed")"
            cp "$seed" "/development-input/$seed"
        fi
    done
    printf '%s' "$GCC_IMAGE" > /out/kernel-builder
    # Variables below are expanded by the selected toolchain subprocess.
    # shellcheck disable=SC2016
    gcc-toolchain "$TARGETARCH" sh -c '
        printf "build_platform=%s\ntarget_platform=%s\ncompiler_image=%s\npackage_base=%s\ncompiler_triple=%s\n" \
            "$BUILDPLATFORM" "$TARGETPLATFORM" "$GCC_IMAGE" "$BUILD_IMAGE" "$TARGET_TRIPLE"
        "$CC" --version | head -n 1
        "$LD" --version | head -n 1
    ' > /out/kernel-toolchain
    ;;
*) echo "Unknown kernel build operation: $1" >&2; exit 1 ;;
esac
