# Plan missing kernel builds

The kernel planner checks published image metadata before expensive compilation
is scheduled. It reports the complete expected output set and produces separate
matrices for missing kernel and tool outputs. It does not compile kernels, pull
image layers, start Docker/BuildKit, or publish tags.

The CI workflows consume this interface to schedule missing builds and stage
unpublished test inputs. Before scheduling compilation after a merge, CI can
recover matching PR artifacts and remove those outputs from its build matrices;
the standalone planner remains registry-only. See [kernel CI](kernel-ci.md) for
approval setup, artifact handoff, test coverage, and publication.

## Run the planner

Build the current LinuxKit CLI, then run from the repository root:

```sh
make local-build
PATH="$PWD/bin:$PATH" make -s -C kernel plan > /tmp/kernel-plan.json
```

Use a clean checkout for published-image reuse. Uncommitted kernel changes keep
the existing Makefile's `-dirty` tag behavior; those tags will usually be absent
from the registry. Planning does not change the kernel hash algorithm.

The Python entry point supports an explicit CLI path and atomically written output:

```sh
python3 kernel/plan.py --linuxkit "$PWD/bin/linuxkit" \
  --output /tmp/kernel-plan.json

python3 kernel/plan.py --linuxkit "$PWD/bin/linuxkit" \
  --make-var ARCH=arm64 --riscv-builder arm64
```

`--make-var NAME=VALUE` may be repeated, for example to select a compiler argument
file with `COMPILER_ARGS=common/build-args-compiler`. `make plan ARCH=arm64` also
honors that Make override. `--riscv-builder` chooses the native amd64 or arm64 host
for RISC-V cross-compilation; it defaults to amd64. The other targets select
matching native build hosts. These are build platforms, not GitHub runner labels.

`--registry-timeout` defaults to `1m` per image. Registry access uses the CLI's
existing credential keychain, mirror environment configuration, and transports.
The planner checks the registry, independently of local acceleration caches.

## Read the result

The JSON output has `schema_version: 1` and:

| Field | Meaning |
| --- | --- |
| `outputs` | Every expected series/platform/variant output, marked `reuse` or `build`. |
| `reused` | IDs of outputs already available in the registry. |
| `has_builds` | Whether any kernel or tool compilation is needed. |
| `has_kernel_builds` | Whether the kernel matrix has jobs. |
| `has_tool_builds` | Whether the tools matrix has jobs. |
| `kernel_matrix.include` | Missing regular/debug kernel jobs. |
| `tool_matrix.include` | Missing BCC/perf jobs. |

For example:

```sh
jq '{has_builds, has_kernel_builds, has_tool_builds,
     reused: (.reused | length),
     kernels: (.kernel_matrix.include | length),
     tools: (.tool_matrix.include | length)}' /tmp/kernel-plan.json
```

Each output identifies its series, version, variant (`kernel`, `debug`, `bcc`, or
`perf`), target `platform`, native `build_platform`, hash-qualified `reference`,
and `input_hash`. It includes the build command as an `argv` array to run from
`cwd: kernel` in the same checked-out repository, with exactly one target platform.
Keep this as an argument array rather than evaluating it as shell text.

Reused outputs include the observed `root_digest` and runtime `manifest_digest`.
The input hash selects a build recipe; it is distinct from these OCI content
digests. Missing outputs have no predetermined result digest.

A missing BCC/perf output lists its matching regular-kernel output ID in
`dependencies`. Look that ID up in `outputs`: it may be reusable, or produced by a
kernel-matrix job. Debug kernels are independent. The planner does not put reusable
outputs into either build matrix.

- All images available: both matrices are empty and all three build booleans are
  false. CI bypasses compilation approval and uses the existing images by digest.
- One debug platform missing: only that kernel-matrix row is emitted.
- Only BCC/perf missing: the tools matrix is nonempty, while matching regular
  kernels are reused. CI allows this when the kernel matrix is empty.
- Regular kernel and tools missing: tools depend on that regular-kernel output.

The result does not start jobs or approve spending, assemble multi-platform
indexes, or establish artifact eligibility for publication. CI consumers must bind
plans to their checkout and successful planner run. Recheck availability before
compiling to avoid duplicate work if another run publishes an output meanwhile.

## Identity and failure behavior

The planner consumes `make -n build` recipes. The Makefile remains responsible for
active-series discovery, supported architectures, build arguments, and hashes.
`linuxkit pkg plan` resolves the package reference using the same tag calculation
as `pkg show-tag`, with the recipe's explicit hash and tag overrides.

Only a confirmed 404 on the root manifest or an absent requested runtime platform
counts as missing. A tag alone does not establish platform coverage. Nested
indexes are traversed and runtime configs checked; attestations do not satisfy
runtime platform coverage. Missing referenced metadata, ambiguous matching
manifests, authentication failures, rate limits, timeouts, and other lookup errors
fail planning instead of authorizing more builds. Image layers are not inspected.

Unknown build options, duplicate planned outputs, and unsupported recipes fail
instead of silently generating a misleading matrix. Normal planning rejects
forced builds. The source files and compiler selection must remain the same
between planning and execution.

Organization overrides are retained in references and commands. Missing tool
builds are rejected when an override makes their planned regular-kernel input
differ from the tool Dockerfiles' fixed `linuxkit/kernel` reference; changing that
source namespace requires a separate Dockerfile/staging design.

Errors exit nonzero without emitting a partial JSON plan; an existing `--output`
file is replaced only after complete success. Consumers must require that success.

## Generic package checks

The underlying metadata check is also available for ordinary packages:

```sh
linuxkit pkg plan path/to/package --platforms linux/amd64,linux/arm64
```

It defaults to the package's declared architectures. Output lists the resolved
reference, optional `root_digest`, and requested `platforms`, each with `exists`
and, when present, `manifest_digest`. `--timeout` bounds the whole command.
Existing package tag/hash/org flags and global registry options apply. This command
does not use a local image cache to decide what is published.

Run offline orchestration checks with `make -C kernel test`. Registry and CLI tests
use tiny local metadata fixtures and do not build kernels.
