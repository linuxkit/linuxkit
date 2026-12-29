#!/bin/sh
set -eu

lock=${1:?Usage: fetch-sources.sh LOCKFILE DIRECTORY}
destination=${2:?Usage: fetch-sources.sh LOCKFILE DIRECTORY}
mkdir -p "$destination"
while read -r digest name url; do
    case "$digest" in ''|'#'*) continue ;; esac
    if [ ! -f "$destination/$name" ]; then
        curl --fail --location --retry 3 --proto '=https' \
            --output "$destination/$name.tmp" "$url"
        mv "$destination/$name.tmp" "$destination/$name"
    fi
    printf '%s  %s\n' "$digest" "$destination/$name" | sha256sum -c -
done < "$lock"
