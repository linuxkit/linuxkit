package main

import (
	"bytes"
	"testing"

	"github.com/linuxkit/linuxkit/src/cmd/linuxkit/registry"
	"github.com/spf13/cobra"
	"github.com/stretchr/testify/require"
)

func TestRegistryHTTP2FlagInheritedByPushCommands(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	t.Setenv(envVarMirror, "")
	t.Cleanup(func() { registry.SetHTTP2Enabled(true) })
	for _, args := range [][]string{
		{"cache", "push", "--registry-http2=false", "example.test/kernel:tag"},
		{"cache", "push", "--registry-http2=false", "--remote-name", "example.test/kernel:release", "example.test/kernel:tag"},
		{"cache", "push", "--registry-http2=false", "--with-arch-tags", "example.test/kernel:tag"},
		{"pkg", "build", "--push", "--registry-http2=false", "pkg/example"},
		{"pkg", "build", "--push", "--nobuild", "--release", "test", "--registry-http2=false", "pkg/example"},
		{"pkg", "push", "--registry-http2=false", "pkg/example"},
		{"pkg", "remote-tag", "--registry-http2=false", "example.test/a:tag", "example.test/b:tag"},
	} {
		t.Run(args[0]+"/"+args[1], func(t *testing.T) {
			root := newCmd()
			var output bytes.Buffer
			root.SetOut(&output)
			root.SetErr(&output)
			path := args[:2]
			if args[0] == "pkg" && args[1] == "push" {
				// Keep the real alias forwarding; replace only the build action.
				path = []string{"pkg", "build"}
			}
			target, _, err := root.Find(path)
			require.NoError(t, err)
			called := false
			target.RunE = func(_ *cobra.Command, _ []string) error {
				called = true
				require.False(t, registry.HTTP2Enabled())
				return nil
			}
			root.SetArgs(args)
			require.NoError(t, root.Execute())
			require.True(t, called)
		})
	}

	// A fresh command's default must not inherit a previous invocation's false.
	root := newCmd()
	flag := root.PersistentFlags().Lookup("registry-http2")
	require.Equal(t, "true", flag.DefValue)
	require.Contains(t, flag.Usage, "pushes are slow")
	version, _, err := root.Find([]string{"version"})
	require.NoError(t, err)
	version.RunE = func(_ *cobra.Command, _ []string) error {
		require.True(t, registry.HTTP2Enabled())
		return nil
	}
	root.SetArgs([]string{"version"})
	require.NoError(t, root.Execute())
}
