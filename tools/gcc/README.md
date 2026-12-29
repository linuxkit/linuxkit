# GCC toolchains

`linuxkit/gcc` is an Alpine-based development image for compiling Linux kernels
and Linux/musl userspace programs. Compiler production is independent of kernel
production: build this image when updating the toolchain, then consume its pinned
LinuxKit package tag in downstream Dockerfiles.

The image has three execution-platform variants:

| Image platform | amd64 target | arm64 target | riscv64 target |
| --- | --- | --- | --- |
| linux/amd64 | Native | Cross | Cross |
| linux/arm64 | Cross | Native | Cross |
| linux/riscv64 | Unavailable | Unavailable | Native |

Each image contains compiler binaries that execute on its own platform. The
riscv64 variant deliberately installs only Alpine's native compiler. The image
build does not bootstrap cross-compilers on a RISC-V worker.

## Building

From the repository root, with the LinuxKit CLI installed:

```sh
linuxkit pkg build --platforms linux/arm64 tools/gcc
linuxkit pkg show-tag tools/gcc
```

Select the platform matching your builder, or configure native builder contexts
for each platform. See [Docker contexts](../../docs/docker-contexts.md). Building
amd64 or arm64 variants compiles two cross-toolchains and can take considerable
time and disk space. Avoid building those variants on an emulated worker.
Source-derived LinuxKit tags require the package to be in Git; use the Docker
development build below while the new directory is still untracked.

To build all variants using appropriately configured native builders:

```sh
linuxkit pkg build tools/gcc
```

The normal [tools Makefile](../Makefile) discovers this package through
`build.yml`. The output defaults to the LinuxKit cache. No compiler image is
published by these build commands.

For a Docker-only development build, followed by repeatable image validation:

```sh
docker build --platform linux/arm64 --build-arg JOBS=4 \
    -t linuxkit/gcc:dev tools/gcc
docker run --rm --platform linux/arm64 linuxkit/gcc:dev check-toolchains.sh
```

`JOBS` controls make parallelism inside each source toolchain build (default 4).
Cross-toolchains build sequentially to limit memory/disk pressure. The final
image excludes downloaded source archives, intermediate objects and build trees.

## Using a toolchain

`gcc-toolchain TARGET COMMAND [ARG...]` chooses the native compiler when the
requested target matches the image platform, or the installed cross-toolchain
otherwise. Accepted targets are `amd64`/`x86_64`, `arm64`/`aarch64`, and `riscv64`.
Missing cross-compilers and invalid targets fail rather than invoking emulation.

```sh
gcc-toolchain --list
gcc-toolchain riscv64 make
# Kernel consumers must also supply the kernel's ARCH explicitly:
gcc-toolchain riscv64 make ARCH=riscv
```

The wrapper exports `CC`, `CXX`, `AR`, `AS`, `LD`, `NM`, `OBJCOPY`, `OBJDUMP`,
`RANLIB`, `READELF`, `STRIP`, `CROSS_COMPILE`, `HOSTCC`, `HOSTCXX`,
`TARGET_TRIPLE`, and `SYSROOT`. Native tools retain their unprefixed names;
`CROSS_COMPILE` is empty for native builds. For foreign targets, pkg-config is
restricted to the target sysroot. Additional target dependency libraries remain
the consumer's responsibility; never populate a target sysroot with host-arch
libraries. This image supplies libc, C++ runtime/development files, Linux UAPI
headers and binutils, not every optional library needed by perf or other tools.
Native selection clears foreign pkg-config sysroot/library overrides, so nested
invocations cannot accidentally keep a previously selected foreign sysroot.

Cross prefixes are `x86_64-linux-musl-`, `aarch64-linux-musl-`, and
`riscv64-linux-musl-`, installed under `/opt/cross/bin`. Their sysroots live under
`/opt/cross/<triple>` (with `usr` pointing to the sysroot itself). Native Alpine
compiler triples contain `-alpine-`; use the wrapper or `gcc -dumpmachine` rather
than assuming the native prefix matches a cross prefix. Matching GCC plugin
headers are discoverable with `$CC -print-file-name=plugin`.

When compiling another platform in a downstream image, select this image's
**build-platform** variant and declare BuildKit's automatic arguments in the
stage:

```dockerfile
ARG GCC_IMAGE
FROM --platform=$BUILDPLATFORM ${GCC_IMAGE} AS build
ARG BUILDARCH
ARG TARGETARCH
RUN gcc-toolchain "$TARGETARCH" sh -c '"$CC" --version'
# Copy built target files into the final target-platform image.
```

This package itself intentionally builds a compiler image for `TARGETARCH`;
its Dockerfile must not force every compiler-image variant to `BUILDPLATFORM`.
Kernel Dockerfile integration, target-native kernel development helper
packaging, and builder aliases are separate work.

## Sources and versions

The base is the same content-tagged `linuxkit/alpine` mirror used by the kernel
series, rather than a rolling Alpine repository. Its precompiled native GCC and
C++ compiler are 14.2.0. The native riscv64 variant uses these packages directly.
The cross compilers also use GCC 14.2.0 with plugins enabled, binutils 2.44,
musl 1.2.5, and Linux 6.15.7 UAPI headers. The UAPI header version is a toolchain
input; it does not select the kernel version a consumer builds.

Alpine's embedded `none-elf` cross packages do not supply the Linux/musl sysroot
and version contract used here. The missing Linux cross-toolchains are built
using a pinned [musl-cross-make](https://github.com/richfelker/musl-cross-make)
snapshot, including its musl compatibility patches and version-specific
backports. `sources.lock` fixes every
archive URL and SHA-256. `config.mak` fixes versions and configure options; GMP,
MPC, MPFR and zlib come from the pinned host package mirror. Source extraction and
compilation run without network access after the verified download stage.

Native GCC retains Alpine's patches/configuration. Cross GCC uses the pinned
musl-cross-make patchset, not the complete Alpine GCC patchset. Both enable PIE,
stack protection and plugins, but matching version numbers do not establish
identical compiler-derived kernel configs or byte-for-byte outputs. Kernel
integration must review those config differences, including GCC plugin
hardening, before updating kernel references. Changing this package's sources or
base changes its package tag; consumers must explicitly update their pinned tag.

Installed component sources/configuration are identified in
`/usr/share/linuxkit-gcc/sources.lock` and `config.mak`. The build also writes
`toolchains.tsv` there, listing target, actual compiler triple/version, sysroot,
and plugin-header location.

## Validation

Every image build runs `check-toolchains.sh`. For each required target it checks
GCC/C++ versions, dynamic and static linking against musl, Linux headers, the
output ELF architecture/interpreter, binutils operations, and loading a plugin
compiled for the host against the selected GCC's headers. It executes the
native C/C++ outputs; foreign output execution and full kernel builds belong to
consumer integration testing. The same script can be rerun inside the image.

Run the offline wrapper/download-integrity checks from the repository root:

```sh
make -C tools/gcc test
```

These require Python 3; they use compiler stubs and local source fixtures, not
Docker, downloads, or GCC compilation. `shellcheck` can additionally check the
shell scripts. The image-level checks are the authoritative toolchain validation
and must pass on each execution platform before publishing a multi-platform tag.
