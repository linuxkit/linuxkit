# syntax=docker/dockerfile:1
ARG BUILD_IMAGE
ARG GCC_IMAGE
FROM --platform=$BUILDPLATFORM ${GCC_IMAGE} AS kernel-source
ARG BUILD_IMAGE
ARG GCC_IMAGE
ARG BUILDPLATFORM
ARG TARGETPLATFORM
ARG TARGETARCH
RUN gcc-toolchain "$TARGETARCH" true
RUN apk add \
    argp-standalone \
    automake \
    bash \
    bc \
    binutils-dev \
    bison \
    build-base \
    curl \
    diffutils \
    findutils \
    flex \
    git \
    gmp-dev \
    gnupg \
    installkernel \
    kmod \
    elfutils-dev \
    libunwind-dev \
    linux-headers \
    mpc1-dev \
    mpfr-dev \
    ncurses-dev \
    openssl \
    openssl-dev \
    patch \
    python3 \
    rsync \
    sed \
    squashfs-tools \
    tar \
    xz \
    xz-dev \
    zlib-dev

ARG KERNEL_VERSION
ARG KERNEL_SERIES
ARG EXTRA
ARG DEBUG

# We copy the entire directory. This copies some unneeded files, but
# allows us to check for the existence /${KERNEL_SERIES}/patches to
# build kernels without patches.
COPY / /src/
COPY common/kernel-target.sh /usr/local/lib/kernel-target.sh
COPY common/kernel-make common/check-config.py common/build-kernel.sh common/microcode.py /usr/local/bin/

RUN mkdir -p /out/src

# Download and verify kernel
# PGP keys: 589DA6B1 (greg@kroah.com) & 6092693E (autosigner@kernel.org) & 00411886 (torvalds@linux-foundation.org)
RUN set -eu; \
    major=v$(echo "$KERNEL_VERSION" | cut -d . -f 1).x; \
    base=https://www.kernel.org/pub/linux/kernel/$major; \
    curl -fsSLO "$base/sha256sums.asc"; \
    gpg2 -q --import /src/common/keys.asc; \
    gpg2 --verify sha256sums.asc; \
    checksum=$(awk -v file="linux-$KERNEL_VERSION.tar.xz" '$2 == file {print $1}' sha256sums.asc); \
    test -n "$checksum"; \
    curl -fsSLO "$base/linux-$KERNEL_VERSION.tar.xz"; \
    printf '%s  %s\n' "$checksum" "linux-$KERNEL_VERSION.tar.xz" | sha256sum -c -; \
    xz -d "linux-$KERNEL_VERSION.tar.xz"; \
    curl -fsSLO "$base/linux-$KERNEL_VERSION.tar.sign"; \
    gpg2 --verify "linux-$KERNEL_VERSION.tar.sign" "linux-$KERNEL_VERSION.tar"; \
    tar -xf "linux-$KERNEL_VERSION.tar" -C /; \
    mv "/linux-$KERNEL_VERSION" /linux; \
    printf 'KERNEL_SOURCE=%s/linux-%s.tar.xz\n' "$base" "$KERNEL_VERSION" > /out/kernel-source-info

# Microcode is target data. Package it on the build host without x86-only tools.
WORKDIR /tmp
ENV UCODE_REPO=https://github.com/intel/Intel-Linux-Processor-Microcode-Data-Files
ENV UCODE_COMMIT=microcode-20210608
RUN set -eu; if [ "$TARGETARCH" = amd64 ]; then \
        git clone "$UCODE_REPO" ucode; \
        cd ucode; git checkout "$UCODE_COMMIT"; \
        microcode.py intel-ucode /out/intel-ucode.cpio; \
        cp license /out/intel-ucode-license.txt; \
        mkdir -p /lib/firmware; cp -a intel-ucode /lib/firmware/; \
    fi

WORKDIR /linux

# A variant (EXTRA=-rt) needs its directory (5.11.x-rt): without it the build would
# silently produce the plain kernel under the variant's name.
RUN if [ -n "${EXTRA}" ] && [ ! -d "/src/${KERNEL_SERIES}${EXTRA}" ]; then \
        echo "EXTRA=${EXTRA}: no variant directory ${KERNEL_SERIES}${EXTRA}" >&2; \
        exit 1; \
    fi

# Apply local specific patches if present
RUN set -e && \
    if [ -n "${EXTRA}" ] && [ -d /src/${KERNEL_SERIES}${EXTRA}/patches ]; then \
       echo "Patching ${EXTRA} kernel"; \
       for patch in /src/${KERNEL_SERIES}${EXTRA}/patches/*.patch; do \
            echo "Applying $patch"; \
            patch -t -F0 -N -u -p1 < "$patch"; \
       done; \
    fi

# Apply local common patches if present
RUN set -e && \
    if [ -d /src/${KERNEL_SERIES}/patches ]; then \
        for patch in /src/${KERNEL_SERIES}/patches/*.patch; do \
            echo "Applying $patch"; \
            patch -t -F0 -N -u -p1 < "$patch"; \
        done; \
    fi

# Save kernel source
RUN XZ_DEFAULTS="-T0" tar cJf /out/src/linux.tar.xz /linux

FROM --platform=$BUILDPLATFORM kernel-source AS kernel-build
# All configuration, kernel compilation and installation execute on the host.
RUN build-kernel.sh configure
RUN build-kernel.sh build
RUN build-kernel.sh install

# Recreate development helpers for execution on the target. No host-built ELF
# files are copied into this stage. Only preparation tools are built here.
FROM --platform=$TARGETPLATFORM ${GCC_IMAGE} AS development
ARG TARGETARCH
RUN apk add --no-cache bc elfutils-dev openssl-dev python3
COPY common/kernel-target.sh /usr/local/lib/kernel-target.sh
COPY common/kernel-make common/check-config.py common/prepare-dev.sh /usr/local/bin/
COPY --from=kernel-source /linux /linux
COPY --from=kernel-build /development-input /expected
RUN prepare-dev.sh

# Archive/compress large output trees on the host, including development headers.
FROM --platform=$BUILDPLATFORM kernel-build AS package
COPY --from=development /linux /development
COPY --from=development /development-version /development-version
COPY common/export-dev.sh /usr/local/bin/
RUN export-dev.sh /development /devroot "$(cat /development-version)" && \
    tar -C /devroot -cf /out/kernel-dev.tar usr/src

# Verify the documented module-builder SDK against the exact exported headers.
# This compiles one small external module, not another kernel. The final image
# depends on successful compilation and matching configuration/module metadata.
FROM --platform=$TARGETPLATFORM ${GCC_IMAGE} AS module-builder-check
ARG TARGETARCH
RUN apk add --no-cache build-base elfutils-dev kmod
COPY --from=package /devroot/usr/src /usr/src
COPY --from=kernel-build /development-input /expected
COPY common/check-module-builder.sh /usr/local/bin/
RUN check-module-builder.sh

FROM --platform=$BUILDPLATFORM package AS verified-package
COPY --from=module-builder-check /module-builder-checked /module-builder-checked

FROM scratch
ARG GCC_IMAGE
ENTRYPOINT []
CMD []
WORKDIR /
LABEL org.mobyproject.linuxkit.kernel.buildimage=${GCC_IMAGE}
COPY --from=verified-package /out/* /
