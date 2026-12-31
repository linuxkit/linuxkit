# Kernel CI

Kernel compilation is separate from package builds. CI uses the
[build planner](kernel-build-planning.md) to schedule only missing outputs and
[OCI archives](cache-oci.md) to transfer candidates without publishing PR images.
Kernel recipes, compiler selection, and their hash calculation are unchanged.

## Repository setup

Before allowing missing-kernel builds, create the `kernel-build` environment in
Settings → Environments and configure maintainers as **required reviewers**.
Referencing an environment in YAML does not configure its reviewers; GitHub can
otherwise create an unprotected environment automatically. See GitHub's
[environment configuration](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments).
Do not put publishing secrets in this environment.

After saving, confirm that the required-reviewer rule lists at least one
maintainer or team. With an authenticated GitHub CLI, inspect it using:

```sh
gh api repos/linuxkit/linuxkit/environments/kernel-build \
  --jq '.protection_rules[] | select(.type == "required_reviewers") | {prevent_self_review, reviewers: [.reviewers[] | {type, name: (.reviewer.login // .reviewer.name)}]}'
```

Require the **Kernel CI** check in branch protection, alongside the existing
required checks. It checks build, artifact, and runtime-test results, including
the expected skips when no compilation is necessary. Pending approval does not
produce a successful result. In Settings → Rules → Rulesets (or the existing
branch protection rule under Settings → Branches), add `Kernel CI` to the
required status checks for the protected branch. Do not require the conditional
approval or individual build-matrix checks separately.

## Workflow

1. `Plan Kernel Builds` runs the CLI from the same checkout, uploads `plan.json`
   and producer information, and exposes two missing-build matrices. A registry
   error stops the plan. Package compilation and ordinary Go/orchestration checks
   remain independent of kernel approval.
2. `Kernel Artifact Transport Tests` checks assembly, attestation preservation,
   a job-local Docker registry, and an unpublished OCI BuildKit input with tiny
   scratch fixtures. It never builds a kernel.
3. A nonempty plan requests one environment approval before compilation. Regular
   and debug kernels run in the first matrix; BCC/perf run in a second matrix with
   their matching regular-kernel input. Tools-only plans reuse the regular kernel
   and run even when the first matrix is skipped.
4. `Assemble Kernel Candidates` combines new and reused platform descriptors,
   retaining runtime manifests, configs, layers, and attestation metadata. CI uses
   pinned `regctl` for OCI copying and manifest storage; there is no new LinuxKit
   archive merge command. The assembled root digest is recorded before testing.
5. Runtime jobs stage exact images through a loopback-only registry and redirect
   matching references in tests and examples to local digest references, including
   version aliases and current hash pins.
   Module Dockerfiles use the matching kernel's pinned SDK. Older historical pins
   remain unchanged. Tag tests check published builder aliases for reused images
   and the pinned SDK for unpublished candidates. The mirror transport fixture
   retains its published reference because it specifically tests Hub mirroring.
6. A successful trusted-branch CI run hands its artifacts to publication. The
   publisher uses that run's checkout, verifies the allowed destinations against
   Make's current recipes, and pushes the tested indexes without compiling.
   Version and SDK builder aliases follow, with digest checks. Publication is
   serialized and checks branch freshness before moving aliases. PR jobs have
   read-only GitHub permissions and no official registry publishing credentials.

If everything exists, approval and both build matrices are skipped. The candidate
receipt identifies the existing images by digest; no kernel image tar is uploaded.
Runtime jobs still stage and test those exact published inputs. Tests that boot a
kernel wait for candidate preparation; package compilation and CLI checks do not.
The matrix jobs have fixed names, `Build Kernels` and `Build Kernel Tools`, so
skipping them before matrix expansion does not display unresolved expressions.

## Build hosts and limits

Each build job handles one series, target architecture, and variant. Regular,
debug, and BCC builds take roughly 20 minutes each on the maintainer's laptop;
CI does not serialize them into one job. Each matrix allows four concurrent jobs
and each worker has a 120-minute timeout. Its BuildKit container has a four-CPU,
12-GiB memory limit and one simultaneous Dockerfile operation. Runner disk space
is freed before large kernel artifacts are downloaded or built.

amd64 and arm64 builds use `ubuntu-24.04` and `ubuntu-24.04-arm`, respectively.
RISC-V cross-compiles on amd64 by default; change the planning step's
`--riscv-builder` option to select arm64. These are standard public
[GitHub-hosted runners](https://docs.github.com/en/actions/reference/runners/github-hosted-runners).
Small target preparation stages still use the existing emulation path.

## Artifacts and coverage

Workers use private LinuxKit caches and export complete per-job OCI indexes,
including attestations. BCC/perf import their regular-kernel candidate or obtain
the published input by its planned digest. No normal build uses `--force`.
Workers recheck availability before compiling so an intervening publication can
turn a planned build into reuse.

`kernel-output-*` artifacts contain one `image.tar` and a separate CI
`receipt.json`. `kernel-candidates` contains a final receipt and, when needed,
`images.tar` for changed multi-platform images. Receipts record references,
inputs, producer repository/workflow/run/attempt/revision, and content digests.
These are CI data files, separate from the generic OCI format. Archive validation
and checksums are required before import or use. Successful earlier-attempt
artifacts may be retained by a rerun of failed jobs within the same run and SHA.
Artifacts are retained for seven days; missing artifacts fail rather than trigger
an implicit rebuild during testing or publication.

`Kernel Tests` additionally boots every active regular/debug amd64 candidate and
builds and inserts an external module using its recorded SDK, pinned by digest.
It checks configuration for regular kernels and agreement between the SDK label
and `/kernel-builder` file. The active-kernel configuration checks build the
`test/pkg/kernel-config` container once from the current checkout; they do not
reuse the historical fixture's published checker image. Block device support is
checked through `CONFIG_BLOCK`, since the internal `bdev` filesystem need not
be registered in `/proc/filesystems`. Historical kernel tests remain in place.
arm64 and RISC-V currently have build-time checks, not this VM boot/module-insertion
coverage. BCC/perf outputs are validated and transported but do not gain new
runtime tool tests in this change.

## Follow-up: reuse PR builds after merge

PR CI and trusted-branch CI currently have separate build/test lifecycles. For a
missing image, PR CI builds and tests output A; after merge, main-branch CI may
build and test output B because A has not been published and is not recovered yet.
The publication workflow publishes B without compiling again. Approval is per run,
so both CI runs may separately request it. Existing published outputs are reused
in either run without compilation or approval.

The remaining optimization is to recover eligible successful PR artifacts by
matching build inputs, validate their producer and checks, and rerun integration
tests with the merged code. Main-branch CI could then test recovered output A and
hand it to publication, avoiding build B.
Do not assume recompilation reproduces identical bytes or require identical Git
commit IDs when the build inputs match.

## Local verification

`make -C kernel test` runs offline orchestration checks. With a current LinuxKit
binary, Docker, and `regctl v0.8.3` on PATH, run:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 kernel/test_ci_integration.py
```

The fixture uses dedicated containers and tiny scratch images. It does not compile
kernels, run kernel VMs, or publish to an external registry.
