# Building the macOS CLI

Local macOS builds use the installed Go and Apple toolchain defaults. LinuxKit
does not impose a minimum macOS version on local builds. Build and sign the CLI
with its embedded microphone usage description using:

```sh
make GOOS=darwin GOARCH=arm64 local-build
make -C src/cmd/linuxkit sign LOCAL_TARGET="$PWD/bin/linuxkit"
```

Use `GOARCH=amd64` when building the Intel binary. The deployment target describes
the oldest macOS version a binary supports; it is separate from the SDK version
used to compile it. Your Go toolchain and dependencies must also support that
deployment target.

## Release binaries

The macOS release job in `.github/workflows/release.yml` explicitly sets
`MACOSX_DEPLOYMENT_TARGET=15.0` for both arm64 and amd64 binaries. This selects
macOS Sequoia, [released in September 2024](https://www.apple.com/newsroom/2024/09/macos-sequoia-is-available-today/).
Review this floor when cutting releases, aiming to support macOS versions
released roughly two to three years earlier. Keep it explicit rather than tying
the support policy to the changing `macos-latest` runner.

To reproduce the release build settings locally:

```sh
MACOSX_DEPLOYMENT_TARGET=15.0 make build-targets-macos
```

When a deployment target is explicitly supplied, the CLI Makefile appends it to
`CGO_CFLAGS`, `CGO_CXXFLAGS`, and `CGO_LDFLAGS`, preserving other supplied flags,
and passes it to the final external linker. Explicit compiler flags let Go's
build cache distinguish objects built for different minimum macOS versions.
The embedded Info.plist linker options remain enabled.

Release CI verifies the resulting binaries' actual architecture and deployment
metadata, rather than relying only on the environment setting:

```sh
python3 scripts/check-macos-binary.py --arch arm64 --minimum 15.0 bin/linuxkit-darwin-arm64
python3 scripts/check-macos-binary.py --arch amd64 --minimum 15.0 bin/linuxkit-darwin-amd64
```

These checks establish the binary metadata. Runtime compatibility should also be
smoke-tested on the declared oldest supported macOS version before release.

## Linker warnings

An object built for a newer macOS version than the final link target can prevent
the binary from working on the advertised minimum. Use a consistent explicit
target for compatibility builds, or leave the local toolchain defaults alone.
Objects supporting an older minimum are compatible with a newer final target.

Native dependencies can request the Objective-C runtime more than once, producing
the harmless `ignoring duplicate libraries: '-lobjc'` warning. macOS Makefile
builds suppress duplicate-library warnings with `-Wl,-no_warn_duplicate_libraries`.
This requires an Apple linker supporting that option (Xcode 15 or later); older
linkers are not supported by these build settings. Other linker warnings remain
enabled.
