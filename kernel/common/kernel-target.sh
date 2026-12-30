#!/bin/sh
# Source this file in a build stage; TARGETARCH is supplied by BuildKit.
case "${TARGETARCH:?TARGETARCH is required}" in
    amd64) KERNEL_ARCH=x86; CONFIG_ARCH=x86_64; ALPINE_ARCH=x86_64
        KERNEL_DEFCONFIG=arch/x86/configs/x86_64_defconfig ;;
    arm64) KERNEL_ARCH=arm64; CONFIG_ARCH=aarch64; ALPINE_ARCH=aarch64
        KERNEL_DEFCONFIG=arch/arm64/configs/defconfig ;;
    riscv64) KERNEL_ARCH=riscv; CONFIG_ARCH=riscv64; ALPINE_ARCH=riscv64
        KERNEL_DEFCONFIG=arch/riscv/configs/defconfig ;;
    *) echo "Unsupported kernel target: $TARGETARCH" >&2; exit 1 ;;
esac
export KERNEL_ARCH CONFIG_ARCH ALPINE_ARCH KERNEL_DEFCONFIG
