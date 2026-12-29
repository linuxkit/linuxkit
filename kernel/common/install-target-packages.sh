#!/bin/sh
# Use the native apk binary to unpack signed target packages, never run scripts.
# The Dockerfile supplies /mirror and signing keys from the TARGET platform base.
set -eu
# shellcheck source=kernel-target.sh
. /usr/local/lib/kernel-target.sh
root=${1:?Usage: install-target-packages.sh ROOT PACKAGES...}
shift
[ "$#" -gt 0 ]
mkdir -p "$root/etc/apk"
printf '%s/mirror\n' "$root" > "$root/etc/apk/repositories"
apk --root "$root" --arch "$ALPINE_ARCH" \
    --repositories-file "$root/etc/apk/repositories" \
    --no-cache --no-scripts --initdb add "$@"
