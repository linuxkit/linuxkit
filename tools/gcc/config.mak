# All archives come from sources.lock, verified before this makefile is used.
SOURCES = /sources
GCC_VER = 14.2.0
BINUTILS_VER = 2.44
MUSL_VER = 1.2.5
LINUX_VER = 6.15.7
# Use the pinned Alpine builder's host libraries rather than downloading more.
GMP_VER =
MPC_VER =
MPFR_VER =
ISL_VER =
OUTPUT = /opt/cross
COMMON_CONFIG += --disable-nls
COMMON_CONFIG += CFLAGS="-O2 -g0" CXXFLAGS="-O2 -g0"
GCC_CONFIG += --enable-plugins --enable-default-pie --enable-default-ssp
GCC_CONFIG += --with-system-zlib --disable-libquadmath --disable-libssp
GCC_CONFIG += --disable-libstdcxx-pch --enable-checking=release
GCC_CONFIG += --with-pkgversion="LinuxKit 14.2.0"
# Match Alpine's baseline architecture/ABI rather than the physical builder CPU.
ifneq ($(filter aarch64-%,$(TARGET)),)
GCC_CONFIG_FOR_TARGET += --with-arch=armv8-a --with-abi=lp64
endif
ifneq ($(filter riscv64-%,$(TARGET)),)
GCC_CONFIG_FOR_TARGET += --with-arch=rv64gc --with-abi=lp64d
endif
