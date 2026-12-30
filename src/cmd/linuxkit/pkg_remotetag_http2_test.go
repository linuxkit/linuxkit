package main

import (
	"bytes"
	"encoding/pem"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"

	"github.com/google/go-containerregistry/pkg/v1/empty"
	"github.com/linuxkit/linuxkit/src/cmd/linuxkit/registry"
	"github.com/stretchr/testify/require"
)

func TestRemoteTagRegistryHTTP2Policy(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	t.Setenv(envVarMirror, "")
	t.Setenv("GODEBUG", "http2client=1")
	t.Cleanup(func() { registry.SetHTTP2Enabled(true) })
	manifest, err := empty.Image.RawManifest()
	require.NoError(t, err)
	config, err := empty.Image.RawConfigFile()
	require.NoError(t, err)
	for _, target := range []string{"source:copy", "destination:copy"} {
		t.Run(target, func(t *testing.T) {
			var mu sync.Mutex
			var protocols []string
			stored := map[string][]byte{"/v2/source/manifests/original": manifest}
			server := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				mu.Lock()
				defer mu.Unlock()
				protocols = append(protocols, r.Proto)
				switch {
				case r.URL.Path == "/v2/":
					w.WriteHeader(http.StatusOK)
				case strings.Contains(r.URL.Path, "/blobs/"):
					w.Header().Set("Content-Type", "application/json")
					if r.Method != http.MethodHead {
						_, _ = w.Write(config)
					}
				case strings.Contains(r.URL.Path, "/manifests/"):
					if r.Method == http.MethodPut {
						body, err := io.ReadAll(r.Body)
						if err != nil {
							http.Error(w, err.Error(), http.StatusBadRequest)
							return
						}
						stored[r.URL.Path] = body
						w.WriteHeader(http.StatusCreated)
						return
					}
					body, exists := stored[r.URL.Path]
					if !exists {
						w.WriteHeader(http.StatusNotFound)
						return
					}
					w.Header().Set("Content-Type", "application/vnd.docker.distribution.manifest.v2+json")
					_, _ = w.Write(body)
				default:
					w.WriteHeader(http.StatusNotFound)
				}
			}))
			server.EnableHTTP2 = true
			server.StartTLS()
			t.Cleanup(server.Close)
			certFile := filepath.Join(t.TempDir(), "registry.pem")
			require.NoError(t, os.WriteFile(certFile, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: server.Certificate().Raw}), 0600))
			root := newCmd()
			var output bytes.Buffer
			root.SetOut(&output)
			root.SetErr(&output)
			host := strings.TrimPrefix(server.URL, "https://")
			root.SetArgs([]string{"pkg", "remote-tag", "--registry-http2=false", "--cert-file", certFile, host + "/source:original", host + "/" + target})
			require.NoError(t, root.Execute())
			mu.Lock()
			defer mu.Unlock()
			require.Equal(t, manifest, stored["/v2/"+strings.Replace(target, ":", "/manifests/", 1)])
			for _, protocol := range protocols {
				require.Equal(t, "HTTP/1.1", protocol)
			}
		})
	}
}
