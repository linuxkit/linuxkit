# This builds the supported LinuxKit kernels. Kernels are wrapped up
# in a scratch container, which contains the bzImage, a tar
# ball with modules, the kernel sources, and in some case, the perf binary.
#
# Each kernel is pushed to hub twice:
# - linuxkit/kernel:<kernel>.<major>.<minor>-<hash>
# - linuxkit/kernel:<kernel>.<major>.<minor>
# The <hash> combines common files, the series directory, and build recipes.
# Operational Makefile changes do not affect it.
#
# For some kernels we also build a separate package containing the perf utility
# which is specific to a given kernel. perf packages are tagged the same way
# kernel packages.

RM = rm -f
# Name and Org on Hub
ORG?=linuxkit
IMAGE?=kernel

# You can specify an extra options for the Makefile. This will:
# - append a config$(EXTRA) to the kernel config for your kernel/arch
# - append $(EXTRA) to the CONFIG_LOCALVERSION of your kernel
EXTRA?=

DEBUG?=

HASH_COMMIT?=HEAD
DIRTY:=$(shell git update-index -q --refresh && git diff-index --quiet HEAD -- $(CURDIR) || echo "-dirty")

# Shared files that affect all kernel builds (Dockerfiles, build yamls, scripts, etc.)
# These are combined with series-specific folders to compute per-series hashes
COMMON_DIR=common

# Compiler selection is a build-arg file: pkg build has no inline --build-arg.
COMPILER_ARGS?=$(COMMON_DIR)/build-args-compiler
COMPILER_IMAGE=$(shell sed -n 's/^GCC_IMAGE=//p' "$(COMPILER_ARGS)" | tail -n 1)
COMPILER_HASH=$(shell git hash-object -- "$(COMPILER_ARGS)")

# Define artifact-affecting command/arguments once for hashing and execution.
# Platform, force, and generated tags stay outside the hash: architectures share
# a series tag, and operational flags must not invalidate it.
BUILD_COMMAND=linuxkit pkg build .
kernel_build_args=--build-yml ./$(COMMON_DIR)/build-kernel.yml --build-arg-file $(1)/build-args --build-arg-file "$(COMPILER_ARGS)"
debug_build_args=$(call kernel_build_args,$(1)) --build-arg-file $(COMMON_DIR)/build-args-debug
tool_build_args=--build-yml ./$(COMMON_DIR)/build-$(1).yml --build-arg-file $(2)/build-args --build-arg-file "$(COMPILER_ARGS)"

# Hash committed common files, excluding the orchestration Makefile.
SHARED_HASH:=$(shell git ls-tree -r --full-tree $(HASH_COMMIT) -- $(CURDIR)/$(COMMON_DIR) 2>/dev/null | git hash-object --stdin)

# All variants retain one hash per series. Include their expanded recipes so a
# build command/argument change invalidates the hash without hashing Makefile.
# Usage: $(call series_hash,6.12.x)
series_hash=$(shell (printf '%s\n' '$(SHARED_HASH)' '$(COMPILER_HASH)' '$(strip $(BUILD_COMMAND))' '$(strip $(call kernel_build_args,$(1)))' '$(strip $(call debug_build_args,$(1)))' $(foreach tool,$(TOOLS),'$(strip $(call tool_build_args,$(tool),$(1)))'); git ls-tree --full-tree $(HASH_COMMIT) -- $(CURDIR)/$(1) 2>/dev/null) | git hash-object --stdin)$(DIRTY)

REPO_ROOT:=$(shell git rev-parse --show-toplevel)

# Keep the kernel build matrix independent of pkg build's default architectures.
# Config tooling always needs one platform and defaults to the native host.
ARCH?=
SUPPORTED_ARCHES := amd64 arm64 riscv64
VALID_ARCHES=$(SUPPORTED_ARCHES) x86_64 aarch64
ifneq ($(strip $(ARCH)),)
ifneq ($(words $(ARCH)),1)
$(error Invalid ARCH '$(ARCH)': select one of $(VALID_ARCHES))
endif
ifeq ($(filter $(VALID_ARCHES),$(strip $(ARCH))),)
$(error Invalid ARCH '$(ARCH)': select one of $(VALID_ARCHES))
endif
endif

# Kernel/config names and OCI platform names use different aliases.
kernel_arch=$(if $(filter x86_64 amd64,$(1)),x86_64,$(if $(filter aarch64 arm64,$(1)),aarch64,$(if $(filter riscv64,$(1)),riscv64,$(error Unsupported config architecture '$(1)'))))
platform_arch=$(if $(filter x86_64,$(1)),amd64,$(if $(filter aarch64,$(1)),arm64,$(1)))
COMMA := ,
BUILD_PLATFORMS=$(subst $(SPACE),$(COMMA),$(addprefix linux/,$(if $(strip $(ARCH)),$(call platform_arch,$(call kernel_arch,$(ARCH))),$(SUPPORTED_ARCHES))))
BUILD_PLATFORM_ARGS=--platforms $(BUILD_PLATFORMS)
CONFIG_ARCH=$(call kernel_arch,$(if $(strip $(ARCH)),$(ARCH),$(shell uname -m)))
CONFIG_PLATFORM=linux/$(call platform_arch,$(CONFIG_ARCH))

.PHONY: notdirty
notdirty:
	@if [ x"$(DIRTY)" !=  x ]; then echo "Your repository is not clean. Will not push image"; exit 1; fi

# utility function
SPACE := $(eval) $(eval)
PERIOD := .
# series - convert a version to a series, e.g. 6.6.13 -> 6.6.x
series = $(word 1,$(subst ., ,$(1))).$(word 2,$(subst ., ,$(1))).x
# serieswithhash - convert a version with or without a hash to a series with a hash, e.g. 6.6.13-anbcd -> 6.6.x-[0-9a-f]+
serieswithhash = $(word 1,$(subst ., ,$(1))).$(word 2,$(subst ., ,$(1))).[0-9]+-[0-9a-f]+

# word 1 is the release, word 2 is the tool
RELEASESEP := PART
toolname = $(word 2, $(subst $(RELEASESEP), ,$(1)))
toolkernel = $(word 1, $(subst $(RELEASESEP), ,$(1)))
baseimageextension = :$(1)$(EXTRA)$(DEBUG)
baseimage = $(ORG)/$(IMAGE)$(call baseimageextension,$(1))
uniq = $(if $1,$(firstword $1) $(call uniq,$(filter-out $(firstword $1),$1)))


# DEPRECATED : all kernel versions (actually series) marked as deprecated
# You might still be able to build them, but they are not built by default or supported
DEPRECATED_list=$(wildcard */deprecated)
DEPRECATED := $(patsubst %/deprecated,%,$(DEPRECATED_list))
#
# KERNELS : all potential kernel versions, based on the build-args files

# first find all known build-args files
KERNELS_buildargfiles=$(wildcard */build-args)
# get their directories
KERNELS_alldirs=$(patsubst %/build-args,%,$(KERNELS_buildargfiles))
# remove any directories that are marked as deprecated; what is left is valid dirs
KERNELS_validdirs=$(filter-out $(DEPRECATED),$(KERNELS_alldirs))
# get the values from the valid dirs
KERNELS=$(shell awk -F= '/^KERNEL_VERSION=/ {print $$2}' $(addsuffix /build-args,$(KERNELS_validdirs)))

# get the highest supported one
KERNEL_HIGHEST=$(shell echo $(KERNELS) | tr ' ' '\n' | sort -V | tail -n 1)


# we build all tools across all platforms and kernels that we build
TOOLS=bcc perf

# kernel versions used for kconfig
KERNEL_VERSIONS=$(call uniq,$(foreach l,$(KERNELS),$(word 1,$(subst -, ,$(l)))))

.PHONY: build push setforce show-tags list test plan

# Offline orchestration checks; no Docker daemon or kernel compilation needed.
test:
	PYTHONDONTWRITEBYTECODE=1 python3 -m unittest -v test_makefile.py test_retag.py test_cross_build.py test_plan.py test_ci.py test_recovery.py

# Read-only registry planning. Use make -s for JSON without directory chatter.
plan:
	@PYTHONDONTWRITEBYTECODE=1 python3 plan.py $(PLAN_OPTIONS)

list:
	@echo "Arch: $(if $(strip $(ARCH)),$(call kernel_arch,$(ARCH)),all supported)"
	@echo "Build platforms: $(BUILD_PLATFORMS)"
	@echo "Kernels: $(KERNELS)"
	@echo "Deprecated: $(DEPRECATED)"
	@echo "Tools: $(TOOLS)"
	@echo "Shared hash: $(SHARED_HASH)"

setforce:
	$(eval FORCE=--force)
build: $(addprefix build-,$(KERNELS))
push: $(addprefix push-,$(KERNELS))
show-tags: $(addprefix show-tag-,$(KERNELS))

# Reuse published images from another revision. The helper honors make -n;
# '+' lets it discover and print the individual commands during a dry run.
FROM?=master
.PHONY: retag
retag:
	+@python3 retag.py --from "$(FROM)" --make "$(MAKE)"

build-%: buildkernel-% buildtools-%;

buildkernel-%: buildkerneldeps-% buildplainkernel-% builddebugkernel-%;

buildkerneldeps-%: $(COMMON_DIR)/Dockerfile Makefile $(wildcard patches-$(call series,$*)/*) $(wildcard config-$(call series,$*)*) ;

buildplainkernel-%: buildkerneldeps-%
	$(eval KERNEL_SERIES=$(call series,$*))
	$(eval SERIES_HASH=$(call series_hash,$(KERNEL_SERIES)))
	$(BUILD_COMMAND) $(FORCE) $(BUILD_PLATFORM_ARGS) $(call kernel_build_args,$(KERNEL_SERIES)) --hash $(SERIES_HASH) --tag "$*-{{.Hash}}"

builddebugkernel-%: buildkerneldeps-%
	$(eval KERNEL_SERIES=$(call series,$*))
	$(eval SERIES_HASH=$(call series_hash,$(KERNEL_SERIES)))
	$(BUILD_COMMAND) $(FORCE) $(BUILD_PLATFORM_ARGS) $(call debug_build_args,$(KERNEL_SERIES)) --hash $(SERIES_HASH) --tag "$*-dbg-{{.Hash}}"

push-%: notdirty build-% pushkernel-% pushtools-%
	$(MAKE) tagbuilder-$*

# Resolve the builder from the published version tag, not today's compiler.
# Reused older kernels retain their original SDK. Run after kernel publication,
# including with make -j; the standalone target needs no local image or build.
tagbuilder-%: notdirty
	$(eval BUILDER_IMAGE=$(call baseimage,$*)-builder)
	linuxkit pkg remote-tag --from-label org.mobyproject.linuxkit.kernel.buildimage $(call baseimage,$*) $(BUILDER_IMAGE)

pushkernel-%: pushplainkernel-% pushdebugkernel-%;

pushplainkernel-%: buildplainkernel-%
	$(eval KERNEL_SERIES=$(call series,$*))
	$(eval SERIES_HASH=$(call series_hash,$(KERNEL_SERIES)))
	$(eval HASHED_IMAGE=$(shell linuxkit pkg show-tag . --build-yml ./$(COMMON_DIR)/build-kernel.yml --hash $(SERIES_HASH) --tag "$*-{{.Hash}}"))
	$(eval PLAIN_IMAGE=$(shell linuxkit pkg show-tag . --build-yml ./$(COMMON_DIR)/build-kernel.yml --tag "$*"))
	linuxkit cache push $(HASHED_IMAGE)
	linuxkit cache push $(HASHED_IMAGE) --remote-name $(PLAIN_IMAGE)

pushdebugkernel-%: builddebugkernel-%
	$(eval KERNEL_SERIES=$(call series,$*))
	$(eval SERIES_HASH=$(call series_hash,$(KERNEL_SERIES)))
	$(eval HASHED_IMAGE=$(shell linuxkit pkg show-tag . --build-yml ./$(COMMON_DIR)/build-kernel.yml --hash $(SERIES_HASH) --tag "$*-dbg-{{.Hash}}"))
	$(eval PLAIN_IMAGE=$(shell linuxkit pkg show-tag . --build-yml ./$(COMMON_DIR)/build-kernel.yml --tag "$*-dbg"))
	linuxkit cache push $(HASHED_IMAGE)
	linuxkit cache push $(HASHED_IMAGE) --remote-name $(PLAIN_IMAGE)

show-tag-%:
	$(eval KERNEL_SERIES=$(call series,$*))
	$(eval SERIES_HASH=$(call series_hash,$(KERNEL_SERIES)))
	@echo	$(call baseimage,$*)-$(SERIES_HASH)

buildtools-%: $(addprefix buildtool-%$(RELEASESEP),$(TOOLS));

buildtool-%:
	$(eval TOOL=$(call toolname,$*))
	$(eval KERNEL_VERSION=$(call toolkernel,$*))
	$(eval KERNEL_SERIES=$(call series,$(KERNEL_VERSION)))
	$(eval SERIES_HASH=$(call series_hash,$(KERNEL_SERIES)))
	$(BUILD_COMMAND) $(FORCE) $(BUILD_PLATFORM_ARGS) $(call tool_build_args,$(TOOL),$(KERNEL_SERIES)) --hash $(SERIES_HASH) --tag "$(KERNEL_VERSION)-{{.Hash}}"

pushtools-%: $(addprefix pushtool-%$(RELEASESEP),$(TOOLS));

pushtool-%: buildtool-%
	$(eval TOOL=$(call toolname,$*))
	$(eval KERNEL_VERSION=$(call toolkernel,$*))
	$(eval KERNEL_SERIES=$(call series,$(KERNEL_VERSION)))
	$(eval SERIES_HASH=$(call series_hash,$(KERNEL_SERIES)))
	$(eval HASHED_IMAGE=$(shell linuxkit pkg show-tag . --build-yml ./$(COMMON_DIR)/build-$(TOOL).yml --hash $(SERIES_HASH) --tag "$(KERNEL_VERSION)-{{.Hash}}"))
	$(eval PLAIN_IMAGE=$(shell linuxkit pkg show-tag . --build-yml ./$(COMMON_DIR)/build-$(TOOL).yml --tag "$(KERNEL_VERSION)"))
	linuxkit cache push $(HASHED_IMAGE)
	linuxkit cache push $(HASHED_IMAGE) --remote-name $(PLAIN_IMAGE)

#
# targets for getting names of particular tags and replacing them, like what scripts/update-component-sha.sh does
#

# get the tag for the normal kernel for a particular version. Accepts version or series
tag-plainkernel-%:
	$(eval KERNEL_SERIES=$(call series,$*))
	$(eval SERIES_HASH=$(call series_hash,$(KERNEL_SERIES)))
	@linuxkit pkg show-tag . --build-yml ./$(COMMON_DIR)/build-kernel.yml --hash $(SERIES_HASH) --tag "$*-{{.Hash}}"

# get the tag for the debug kernel for a particular version. Accepts version or series
tag-debugkernel-%:
	$(eval KERNEL_SERIES=$(call series,$*))
	$(eval SERIES_HASH=$(call series_hash,$(KERNEL_SERIES)))
	@linuxkit pkg show-tag . --build-yml ./$(COMMON_DIR)/build-kernel.yml --hash $(SERIES_HASH) --tag "$*-dbg-{{.Hash}}"

# find and replace any usage of the normal kernel with hash for a particular series
# will update hash for same semver and/or patch version
update-kernel-hash-yaml-%:
	$(eval NEWTAG=$(shell $(MAKE) tag-plainkernel-$*))
	$(eval OLDTAG=$(call serieswithhash,$(NEWTAG)))
	@cd $(REPO_ROOT) && ./scripts/update-component-sha.sh --hash "$(OLDTAG)" "$(NEWTAG)"

# find and replace any usage of the normal kernel with semver for most recent series
update-kernel-semver-yaml-%:
	$(eval NEWTAG=linuxkit/kernel:$*)
	$(eval OLDTAG=linuxkit/kernel:[0-9]+.[0-9]+.[0-9]+)
	@cd $(REPO_ROOT) && ./scripts/update-component-sha.sh --hash "$(OLDTAG)" "$(NEWTAG)"

# update-kernel-yamls updates the latest hash for each supported series,
# as well as the most recent supported semver
update-kernel-yamls: $(addprefix update-kernel-hash-yaml-,$(KERNELS)) update-kernel-semver-yaml-$(KERNEL_HIGHEST);

# Target for kernel config
KCONFIG_TAG_EXTENSION=
ifneq (${KCONFIG_TAG},)
KCONFIG_TAG_EXTENSION=-${KCONFIG_TAG}
endif

kconfig:
	docker build --no-cache -f $(COMMON_DIR)/Dockerfile.kconfig \
		--build-arg KERNEL_VERSIONS="$(KERNEL_VERSIONS)" \
		--build-arg BUILD_IMAGE=$(COMPILER_IMAGE) \
		--platform $(CONFIG_PLATFORM) \
		-t linuxkit/kconfig:$(CONFIG_ARCH)${KCONFIG_TAG_EXTENSION} .

kconfigx:
ifeq (${KCONFIG_TAG},)
	docker buildx build --no-cache -f $(COMMON_DIR)/Dockerfile.kconfigx \
		--platform $(CONFIG_PLATFORM) \
		--output . \
		--build-arg KERNEL_VERSIONS="$(KERNEL_VERSIONS)" \
		--build-arg BUILD_IMAGE=$(COMPILER_IMAGE) \
		-t linuxkit/kconfigx:$(CONFIG_ARCH)  .
	cp linux_arm64/config-${KERNEL_VERSIONS}-arm64 config-${KERNEL_SERIES}-aarch64
	cp linux_amd64/config-${KERNEL_VERSIONS}-amd64 config-${KERNEL_SERIES}-x86_64
	cp linux_amd64/config-${KERNEL_VERSIONS}-riscv64 config-${KERNEL_SERIES}-riscv64
else
	docker buildx build --no-cache -f $(COMMON_DIR)/Dockerfile.kconfigx \
		--platform $(CONFIG_PLATFORM) --push \
		--output . \
		--build-arg KERNEL_VERSIONS="$(KERNEL_VERSIONS)" \
		--build-arg BUILD_IMAGE=$(COMPILER_IMAGE) \
		-t linuxkit/kconfigx:$(CONFIG_ARCH)${KCONFIG_TAG_EXTENSION}  .
endif
