package main

import (
	"os"
	"os/exec"
	"strings"
	"testing"

	"github.com/stretchr/testify/require"
)

func TestMacOSBuildDeploymentSettings(t *testing.T) {
	makePath, err := exec.LookPath("make")
	if err != nil {
		t.Skip("make is required to inspect build settings")
	}
	for _, test := range []struct {
		name, target string
		envTarget    string
		flags        []string
		args         []string
	}{
		{name: "local-defaults"},
		{name: "local-custom-flags", flags: []string{"CGO_CFLAGS=-O3", "CGO_CXXFLAGS=-Os", "CGO_LDFLAGS=-Wl,-dead_strip"}},
		{name: "release-environment", target: "15.0"},
		{name: "release-custom-flags", target: "15.0", flags: []string{"CGO_CFLAGS=-O3", "CGO_CXXFLAGS=-Os", "CGO_LDFLAGS=-Wl,-dead_strip"}},
		{name: "explicit-target-override", args: []string{"MACOSX_DEPLOYMENT_TARGET=16.0", "CGO_CFLAGS=-O1"}, envTarget: "15.0", target: "16.0"},
	} {
		t.Run(test.name, func(t *testing.T) {
			args := []string{"--no-print-directory", "-f", "Makefile", "-f", "-", "inspect-macos-environment",
				"GOOS=darwin", "GIT_COMMIT=fixture", "VERSION=fixture"}
			cmd := exec.Command(makePath, append(args, test.args...)...)
			for _, entry := range os.Environ() {
				key, _, _ := strings.Cut(entry, "=")
				switch key {
				case "MACOSX_DEPLOYMENT_TARGET", "CGO_CFLAGS", "CGO_CXXFLAGS", "CGO_LDFLAGS", "MAKEFLAGS", "MFLAGS", "MAKEOVERRIDES", "MAKELEVEL":
					continue
				}
				cmd.Env = append(cmd.Env, entry)
			}
			cmd.Env = append(cmd.Env, test.flags...)
			if test.target != "" {
				target := test.envTarget
				if target == "" {
					target = test.target
				}
				cmd.Env = append(cmd.Env, "MACOSX_DEPLOYMENT_TARGET="+target)
			}
			// Probe the real Makefile's exported environment without invoking Go,
			// Git, Docker, or any build recipes. Preserve linker quoting literally.
			cmd.Stdin = strings.NewReader(`
.PHONY: inspect-macos-environment
inspect-macos-environment:
	@printf '%s\n' "TARGET=$${MACOSX_DEPLOYMENT_TARGET-}" "CGO_CFLAGS=$${CGO_CFLAGS-}" "CGO_CXXFLAGS=$${CGO_CXXFLAGS-}" "CGO_LDFLAGS=$${CGO_LDFLAGS-}"
	@printf '%s\n' 'LINK=$(LOCAL_LDFLAGS)'
`)
			output, err := cmd.CombinedOutput()
			require.NoError(t, err, "%s", output)
			values := map[string]string{}
			for _, line := range strings.Split(strings.TrimSpace(string(output)), "\n") {
				key, value, _ := strings.Cut(line, "=")
				values[key] = value
			}
			require.Equal(t, test.target, values["TARGET"])
			require.Contains(t, values["LINK"], "-sectcreate __TEXT __info_plist linuxkit.Info.plist")
			require.Contains(t, values["LINK"], "-Wl,-no_warn_duplicate_libraries")
			for _, supplied := range append(test.flags, test.args...) {
				key, value, _ := strings.Cut(supplied, "=")
				if strings.HasPrefix(key, "CGO_") {
					require.Contains(t, values[key], value)
				}
			}
			for _, key := range []string{"CGO_CFLAGS", "CGO_CXXFLAGS", "CGO_LDFLAGS", "LINK"} {
				if test.target == "" {
					require.NotContains(t, values[key], "-mmacosx-version-min")
				} else {
					require.Contains(t, values[key], "-mmacosx-version-min="+test.target)
				}
			}
		})
	}
}
