package main

import (
	"io"
	"testing"

	"github.com/stretchr/testify/require"
)

func TestAWSArchBootMode(t *testing.T) {
	tests := []struct {
		arch     string
		uefi     bool
		wantArch string
		wantUEFI bool
	}{
		{"x86_64", false, "x86_64", false},
		{"x86_64", true, "x86_64", true},
		{"amd64", false, "x86_64", false},
		{"arm64", false, "arm64", true},
		{"aarch64", false, "arm64", true},
	}
	for _, tt := range tests {
		arch, uefi, err := awsArchBootMode(tt.arch, tt.uefi)
		require.NoError(t, err, tt.arch)
		require.Equal(t, tt.wantArch, arch, tt.arch)
		require.Equal(t, tt.wantUEFI, uefi, tt.arch)
	}

	_, _, err := awsArchBootMode("s390x", false)
	require.ErrorContains(t, err, `unsupported architecture "s390x"`)
}

func TestPushAWSArchFlag(t *testing.T) {
	flag := pushAWSCmd().Flags().Lookup("arch")
	require.NotNil(t, flag)
	require.Equal(t, "x86_64", flag.DefValue)

	cmd := pushAWSCmd()
	cmd.SetOut(io.Discard)
	cmd.SetErr(io.Discard)
	cmd.SetArgs([]string{"--arch=s390x", "disk.raw"})
	require.ErrorContains(t, cmd.Execute(), "unsupported architecture")

	// arm64 implies uefi, so --tpm is accepted without --uefi and the
	// command gets as far as the bucket check.
	t.Setenv(bucketVar, "")
	cmd = pushAWSCmd()
	cmd.SetOut(io.Discard)
	cmd.SetErr(io.Discard)
	cmd.SetArgs([]string{"--arch=arm64", "--tpm", "disk.raw"})
	require.ErrorContains(t, cmd.Execute(), "please provide the bucket")
}
