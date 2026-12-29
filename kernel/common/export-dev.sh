#!/bin/sh
# Copy the prepared target-native headers/helpers using the BUILD host's tools.
set -eu
source=${1:?Usage: export-dev.sh SOURCE ROOT RELEASE}
root=${2:?Missing output root}
version=${3:?Missing kernel release}
cd "$source"
dir=$root/usr/src/linux-headers-$version
mkdir -p "$dir"
cp .config Module.symvers "$dir/"
entries=$(mktemp)
archive=$(mktemp)
trap 'rm -f "$entries" "$archive"' EXIT HUP INT TERM
find . \( -path './include' -o -path './arch/*/include' -o -path './scripts' \) -prune -print -o \
    -type f \( -name 'Makefile*' -o -name 'Kconfig*' -o -name 'Kbuild*' -o \
    -name '*.lds' -o -name '*.pl' -o -name '*.sh' -o -name 'objtool' -o \
    -name 'fixdep' -o -name 'randomize_layout_seed.h' \) -print > "$entries"
# Separate commands keep every failure visible, including archive creation.
tar cf "$archive" -T "$entries"
tar -C "$dir" -xf "$archive"
