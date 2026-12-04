#!/bin/sh
# SUMMARY: Check that a raw EFI disk image boots in qemu
# LABELS:

set -e

# Source libraries. Uncomment if needed/defined
#. "${RT_LIB}"
. "${RT_PROJECT_ROOT}/_lib/lib.sh"

NAME=qemu-raw-efi

clean_up() {
	rm -rf ${NAME}-*
}
trap clean_up EXIT

# OVMF as a single image holding code and variables: the old Debian name, then
# the name current Debian and Ubuntu use.
FW=
for f in /usr/share/ovmf/bios.bin /usr/share/ovmf/OVMF.fd; do
	if [ -f "$f" ]; then
		FW=$f
		break
	fi
done
[ -n "$FW" ] || exit $RT_CANCEL
# qemu opens the firmware read-write as a pflash drive, so give it a copy.
cp "$FW" "${NAME}-fw.fd"

linuxkit build --format raw-efi --name "${NAME}" test.yml
[ -f "${NAME}-efi.img" ] || exit 1
linuxkit run qemu --uefi --fw "${NAME}-fw.fd" "${NAME}-efi.img" | grep -q "Welcome to LinuxKit"

exit 0
