package main

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"

	"github.com/linuxkit/linuxkit/src/cmd/linuxkit/registry"
	"github.com/stretchr/testify/require"
)

func TestPkgPlanUsesPackageIdentityWithoutDockerOrCache(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	t.Setenv(envVarMirror, "")
	t.Setenv(envVarPkgOrg, "")
	t.Setenv("DOCKER_HOST", "unix:///not-a-docker-socket")
	var paths []string
	var mu sync.Mutex
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		paths = append(paths, r.URL.Path)
		mu.Unlock()
		if r.URL.Path == "/v2/" {
			w.WriteHeader(http.StatusOK)
			return
		}
		w.Header().Set("Content-Type", "application/vnd.oci.image.index.v1+json")
		_, _ = w.Write([]byte(`{"schemaVersion":2,"manifests":[]}`))
	}))
	t.Cleanup(server.Close)
	host := strings.TrimPrefix(server.URL, "http://")
	directory := t.TempDir()
	require.NoError(t, os.WriteFile(filepath.Join(directory, "build.yml"), []byte("org: "+host+"\nimage: test\narches: [amd64, arm64]\n"), 0600))
	cmd := newCmd()
	var output bytes.Buffer
	cmd.SetOut(&output)
	cachePath := filepath.Join(t.TempDir(), "cache-must-not-exist")
	cmd.SetArgs([]string{"--cache", cachePath, "pkg", "plan", directory, "--hash", "input-hash", "--tag", "v-{{.Hash}}"})
	require.NoError(t, cmd.Execute())
	var result struct {
		Images []registry.ImageAvailability `json:"images"`
	}
	require.NoError(t, json.Unmarshal(output.Bytes(), &result))
	require.Len(t, result.Images, 1)
	require.Equal(t, host+"/test:v-input-hash", result.Images[0].Reference)
	require.Len(t, result.Images[0].Platforms, 2)
	require.False(t, result.Images[0].Platforms[0].Exists)
	require.NotEmpty(t, result.Images[0].RootDigest)
	mu.Lock()
	require.Contains(t, paths, "/v2/test/manifests/v-input-hash")
	mu.Unlock()
	_, err := os.Stat(cachePath)
	require.True(t, os.IsNotExist(err))
}
