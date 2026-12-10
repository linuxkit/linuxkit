See [../docs/kernels.md](../docs/kernels.md) for more information on kernel builds.

To reuse published images after a change that does not require rebuilding the
kernel, copy the tags from a source Git revision to the current checkout's tags:

```sh
make -n retag FROM=master  # preview the individual commands
make retag FROM=master     # execute them without prompting
```

`FROM` defaults to `master` and can be any local Git revision. The helper requires
Python 3, Git, and LinuxKit. It evaluates each revision's own `make -n build`,
discovers active releases and variants, and resolves their image names with
`linuxkit pkg show-tag`. The source is evaluated in a temporary local clone;
your branch and working files stay in place. The destination uses the current
checkout, including any `-dirty` hash suffix. Commit your changes first when
you want the tags that a clean build will use.

Only matching releases and variants are copied. Identical tags are skipped, and
releases or variants present on only one side are reported and skipped. No build
or registry access is performed by the preview. Execution uses
`linuxkit pkg remote-tag`, preserving multi-architecture manifests without
downloading layers when the repository is unchanged. It skips matching remote
digests, overwrites different destination tags, and stops on the first failure;
rerunning completes any remaining copies. Registry credentials use LinuxKit's
usual configuration.

Use this only when the published artifacts remain appropriate for the new tags;
the helper does not determine whether changes require a rebuild. Make command-line
overrides are not forwarded to the two build evaluations; each uses its defaults
and the environment.
