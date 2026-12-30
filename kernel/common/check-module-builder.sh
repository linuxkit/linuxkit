#!/bin/sh
# Run inside the same target-platform SDK named by /kernel-builder and its label.
set -eu
export LC_ALL=C
set -- /usr/src/linux-headers-*
[ "$#" -eq 1 ] && [ -d "$1" ] || {
    echo 'Expected exactly one kernel development tree' >&2; exit 1;
}
headers=$1
test -s "$headers/Module.symvers"
grep -qx 'CONFIG_MODULES=y' "$headers/.config"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT HUP INT TERM
grep -E '^(CONFIG_|# CONFIG_.* is not set)' "$headers/.config" | sort > "$work/config.before"
release=$(make -s -C "$headers" kernelrelease)
cat > "$work/Makefile" <<'MAKE'
obj-m := builder_probe.o
MAKE
cat > "$work/builder_probe.c" <<'SRC'
#include <linux/init.h>
#include <linux/module.h>
static int __init builder_probe_init(void)
{
    pr_info("linuxkit module-builder check\n");
    return 0;
}
static void __exit builder_probe_exit(void) { }
module_init(builder_probe_init);
module_exit(builder_probe_exit);
MODULE_LICENSE("GPL");
SRC
# Deliberately use the normal documented module build, without a cross wrapper.
make -C "$headers" M="$work" modules
grep -E '^(CONFIG_|# CONFIG_.* is not set)' "$headers/.config" | sort > "$work/config.after"
cmp "$work/config.before" "$work/config.after" || {
    echo 'Module build changed the prepared kernel configuration' >&2; exit 1;
}
cmp /expected/Module.symvers "$headers/Module.symvers"
module=$work/builder_probe.ko
test -s "$module"
case "${TARGETARCH:?TARGETARCH is required}" in
    amd64) machine='Advanced Micro Devices X86-64' ;;
    arm64) machine=AArch64 ;;
    riscv64) machine=RISC-V ;;
    *) echo "Unsupported module target: $TARGETARCH" >&2; exit 1 ;;
esac
readelf -h "$module" | grep -q "Machine:.*$machine"
vermagic=$(modinfo -F vermagic "$module")
case "$vermagic" in
    "$release "*) ;;
    *) echo "Module release mismatch: $vermagic != $release" >&2; exit 1 ;;
esac
if [ -s /expected/vermagic ]; then
    test "$vermagic" = "$(cat /expected/vermagic)" || {
        echo 'Module vermagic differs from the kernel build' >&2; exit 1;
    }
fi
printf '%s\n' "$vermagic" > /module-builder-checked
