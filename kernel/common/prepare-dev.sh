#!/bin/sh
# Prepare target-native module helpers from clean source, never from host ELF files.
set -eu
# shellcheck source=kernel-target.sh
. /usr/local/lib/kernel-target.sh
cd /linux
test -s /expected/Module.symvers
cp /expected/config .config
cp /expected/Module.symvers Module.symvers
for seed in scripts/gcc-plugins/randomize_layout_seed.h include/generated/randstruct_hash.h; do
    if [ -f "/expected/$seed" ]; then
        mkdir -p "$(dirname "$seed")"
        cp "/expected/$seed" "$seed"
    fi
done
kernel-make olddefconfig
check-config.py /expected/config .config
# This builds preparation tools and a few generated headers/assembly files, not
# vmlinux or the kernel's modules. Execution can be emulated on foreign targets.
kernel-make -j "$(getconf _NPROCESSORS_ONLN)" modules_prepare scripts
cmp /expected/utsrelease.h include/generated/utsrelease.h
cmp /expected/Module.symvers Module.symvers
for seed in scripts/gcc-plugins/randomize_layout_seed.h include/generated/randstruct_hash.h; do
    if [ -f "/expected/$seed" ]; then cmp "/expected/$seed" "$seed"; fi
done
version=$(kernel-make -s kernelrelease)
printf '%s\n' "$version" > /development-version
