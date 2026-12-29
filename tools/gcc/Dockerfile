# syntax=docker/dockerfile:1
# This image's TARGETARCH is the architecture on which its compilers EXECUTE.
# Build each variant on a matching worker. Kernel consumers will instead select
# this image with FROM --platform=$BUILDPLATFORM linuxkit/gcc:<hash>.
FROM linuxkit/alpine:35b33c6b03c40e51046c3b053dd131a68a26c37a AS base
RUN apk add --no-cache \
    bash bison build-base curl file flex gmp-dev linux-headers mpc1-dev \
    mpfr-dev perl pkgconf rsync zlib-dev

FROM base AS cross-sources
COPY sources.lock /sources.lock
COPY fetch-sources.sh /usr/local/bin/fetch-sources
RUN fetch-sources /sources.lock /sources
RUN mkdir -p /build/musl-cross-make && \
    tar -xzf /sources/musl-cross-make.tar.gz -C /build/musl-cross-make --strip-components=1
COPY config.mak /build/musl-cross-make/config.mak
COPY build-cross.sh /usr/local/bin/build-cross

FROM cross-sources AS toolchains-amd64
ARG JOBS=4
RUN --network=none build-cross

FROM cross-sources AS toolchains-arm64
ARG JOBS=4
RUN --network=none build-cross

# Native GCC comes from the pinned Alpine package mirror, without source builds.
FROM base AS toolchains-riscv64
RUN mkdir -p /opt/cross

FROM toolchains-${TARGETARCH} AS toolchains

FROM base
ENV PATH="/opt/cross/bin:${PATH}"
COPY --from=toolchains /opt/cross /opt/cross
COPY gcc-toolchain check-toolchains.sh /usr/local/bin/
COPY sources.lock config.mak /usr/share/linuxkit-gcc/
RUN check-toolchains.sh > /usr/share/linuxkit-gcc/toolchains.tsv
ENTRYPOINT []
CMD ["/bin/sh"]
WORKDIR /
