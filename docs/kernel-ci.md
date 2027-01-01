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
   and producer information, and exposes two missing-build matrices. Published
   outputs are reused first. On a push to `master`/`main`, the planner attempts
   [PR artifact recovery](#reuse-pr-builds-after-merge) before scheduling remaining
   builds. Registry or GitHub access errors stop planning. Package compilation
   and ordinary Go/orchestration checks remain independent of kernel approval.
2. `Kernel Artifact Transport Tests` checks assembly, attestation preservation,
   a job-local Docker registry, and an unpublished OCI BuildKit input with tiny
   scratch fixtures. It never builds a kernel.
3. Outputs still missing after registry lookup and PR recovery request one
   environment approval before compilation. Regular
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
If all missing outputs are recovered from a PR, compilation and approval are also
skipped, but the recovered images are still assembled, tested, and uploaded for
publication by the trusted-branch run.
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
an implicit rebuild during testing or publication. Each candidate assembly also
uploads `kernel-candidate-metadata`, containing just its `receipt.json`. Recovery
reads this small artifact before deciding whether to download `images.tar`.
`kernel-recovered` contains validated per-output OCI archives and worker receipts
bound to the new trusted-branch run. Its plan retains the original PR producer,
artifact IDs/checksums, runtime digests, and pinned module SDKs.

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

## Reuse PR builds after merge

For missing images, PR CI builds and tests output A. After merge, trusted-branch
CI first checks the registry, then attempts to recover A from the PR introduced
by the current merge/squash commit. It reruns the integration tests with merged
code and publishes the exact outputs tested by that trusted-branch run. Full
recovery avoids a second compilation and a second environment approval. Partial
recovery leaves only the remaining outputs in the build matrices.

Recovery uses GitHub's workflow-run, job, PR, Git-tree, and artifact records. The
PR must be merged into the current branch at the current commit. Its latest
successful CI run must belong to this repository's `.github/workflows/ci.yml`,
match the PR's source repository/head SHA, and have successful required test jobs.
Archived builds additionally require successful approval and worker jobs. Fork
PRs are supported even when GitHub omits the run's PR association array; source
repository and commit checks still apply. Retained artifacts from successful
earlier attempts of that run are accepted after a successful rerun.

The PR receipt cannot establish eligibility on its own. The source PR head and
CI checkout must contain the same committed common/series input trees and extra
build-argument files as the merged checkout. The output identity, expanded build
arguments, version, architecture, and hash-qualified reference must also match.
The CI checkout must be the PR head or its merge commit. Git SHAs may differ;
producer code and Makefiles are never executed during recovery.

GitHub artifact checksums, ZIP members, the source archive checksum, OCI graph,
platform descriptors, and module SDK labels are checked before use. Per-platform
recovery preserves runtime and attestation descriptors. If every platform in a
group is recovered, assembly preserves the PR's complete tested image index.
BCC/perf recovery also requires its regular-kernel manifest to match the one the
current run will use. A tool still needing compilation can import a recovered
regular kernel without rebuilding it.

Absent, expired, invalid, or incompatible PR artifacts remain missing and require
normal approval before compilation. Source runs without the metadata artifact,
direct pushes without an associated merged PR, and changed input trees follow
that path too. There is no search across unrelated PRs or reuse between open PRs.
Authentication, rate-limit, and transport failures fail the planner; they do not
authorize fallback builds. Testing and publication never compile missing inputs.

The workflow summary records registry reuse, recovered outputs, and remaining
builds. `kernel-plan/recovery.json` records recovery outcomes, while
`recovery-source-<run-id>.json` retains each recovered source's original receipt.
Only the planner receives additional `pull-requests: read` permission; it uses
the existing read-only `GITHUB_TOKEN`, with no new secrets or environment setup.

This is a CI post-processing step. `linuxkit pkg plan`, `kernel/plan.py`, and
`make -C kernel plan` remain registry-only, metadata-only interfaces. The internal
`kernel/ci.py plan` step can download and validate PR image archives and has a
45-minute timeout to allow that transfer. Mixed tool-build jobs download the
recovery artifact when they need a recovered regular-kernel dependency.

## Local verification

`make -C kernel test` runs offline orchestration checks. With a current LinuxKit
binary, Docker, and `regctl v0.8.3` on PATH, run:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 kernel/test_ci_integration.py
```

The fixture uses dedicated containers and tiny scratch images. It does not compile
kernels, run kernel VMs, or publish to an external registry.
