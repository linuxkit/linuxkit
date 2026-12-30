package main

import (
	"bytes"
	"crypto/sha256"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	v1 "github.com/google/go-containerregistry/pkg/v1"
	"github.com/google/go-containerregistry/pkg/v1/empty"
	"github.com/google/go-containerregistry/pkg/v1/mutate"
	"github.com/google/go-containerregistry/pkg/v1/random"
	"github.com/google/go-containerregistry/pkg/v1/types"
	"github.com/stretchr/testify/require"
)

func TestRemoteTagFromLabel(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	t.Setenv(envVarMirror, "")
	const label = "org.mobyproject.linuxkit.kernel.buildimage"
	for _, test := range []struct {
		name, sdk, failure string
		single, nested     bool
		missing, mismatch  bool
	}{
		{name: "reused-6.6-alpine", sdk: "alpine"},
		{name: "reused-6.12-alpine", sdk: "alpine", nested: true},
		{name: "rebuilt-6.18-gcc", sdk: "gcc"},
		{name: "single-platform", sdk: "gcc", single: true},
		{name: "missing-label", sdk: "alpine", missing: true, failure: "missing label"},
		{name: "mixed-builders", sdk: "alpine", mismatch: true, failure: "inconsistent label"},
	} {
		t.Run(test.name, func(t *testing.T) {
			type metadata struct {
				body []byte
				kind types.MediaType
			}
			var mu sync.Mutex
			manifests := map[string]metadata{}
			configs := map[string][]byte{}
			var written []byte
			layerRequests := 0
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				mu.Lock()
				defer mu.Unlock()
				switch {
				case r.URL.Path == "/v2/":
					w.WriteHeader(http.StatusOK)
				case strings.Contains(r.URL.Path, "/manifests/"):
					if r.Method == http.MethodPut {
						var err error
						written, err = io.ReadAll(r.Body)
						if err != nil {
							http.Error(w, err.Error(), http.StatusBadRequest)
							return
						}
						w.WriteHeader(http.StatusCreated)
						return
					}
					key := r.URL.Path[strings.LastIndex(r.URL.Path, "/")+1:]
					m, ok := manifests[key]
					if !ok {
						w.WriteHeader(http.StatusNotFound)
						return
					}
					w.Header().Set("Content-Type", string(m.kind))
					w.Header().Set("Content-Length", fmt.Sprint(len(m.body)))
					digest := sha256.Sum256(m.body)
					w.Header().Set("Docker-Content-Digest", fmt.Sprintf("sha256:%x", digest))
					if r.Method != http.MethodHead {
						_, _ = w.Write(m.body)
					}
				case strings.Contains(r.URL.Path, "/blobs/"):
					key := r.URL.Path[strings.LastIndex(r.URL.Path, "/")+1:]
					body, ok := configs[key]
					if !ok {
						layerRequests++
						w.WriteHeader(http.StatusNotFound)
						return
					}
					w.Header().Set("Content-Length", fmt.Sprint(len(body)))
					if r.Method != http.MethodHead {
						_, _ = w.Write(body)
					}
				default:
					w.WriteHeader(http.StatusNotFound)
				}
			}))
			t.Cleanup(server.Close)
			host := strings.TrimPrefix(server.URL, "http://")
			mu.Lock()
			addImage := func(arch, builder, kind string, kernel bool) v1.Image {
				image := empty.Image
				var err error
				if kernel {
					// No layer endpoint is provided: metadata resolution must not
					// download the large kernel payload to find its SDK label.
					image, err = random.Image(1024, 1)
					require.NoError(t, err)
				}
				config, err := image.ConfigFile()
				require.NoError(t, err)
				config.OS, config.Architecture = "linux", arch
				config.Config.Labels = map[string]string{"test-kind": kind}
				if builder != "" {
					config.Config.Labels[label] = builder
				}
				image, err = mutate.ConfigFile(image, config)
				require.NoError(t, err)
				digest, err := image.Digest()
				require.NoError(t, err)
				raw, err := image.RawManifest()
				require.NoError(t, err)
				mediaType, err := image.MediaType()
				require.NoError(t, err)
				manifests[digest.String()] = metadata{raw, mediaType}
				configDigest, err := image.ConfigName()
				require.NoError(t, err)
				configs[configDigest.String()], err = image.RawConfigFile()
				require.NoError(t, err)
				return image
			}
			addIndex := func(index v1.ImageIndex) metadata {
				raw, err := index.RawManifest()
				require.NoError(t, err)
				digest, err := index.Digest()
				require.NoError(t, err)
				mediaType, err := index.MediaType()
				require.NoError(t, err)
				m := metadata{raw, mediaType}
				manifests[digest.String()] = m
				return m
			}
			addendum := func(image v1.Image, arch string) mutate.IndexAddendum {
				return mutate.IndexAddendum{Add: image, Descriptor: v1.Descriptor{Platform: &v1.Platform{OS: "linux", Architecture: arch}}}
			}
			sdk := mutate.AppendManifests(empty.Index,
				addendum(addImage("amd64", "", test.sdk, false), "amd64"),
				addendum(addImage("arm64", "", test.sdk, false), "arm64"))
			want := addIndex(sdk)
			manifests[test.sdk] = want
			builder := host + "/sdk:" + test.sdk
			amd64 := addImage("amd64", builder, "kernel", true)
			armBuilder := builder
			if test.missing {
				armBuilder = ""
			} else if test.mismatch {
				armBuilder = host + "/sdk:different"
			}
			arm64 := addImage("arm64", armBuilder, "kernel", true)
			// BuildKit attestations have no builder label and must be ignored.
			attestation := addImage("unknown", "", "attestation", false)
			index := mutate.AppendManifests(empty.Index, addendum(amd64, "amd64"), addendum(arm64, "arm64"),
				mutate.IndexAddendum{Add: attestation, Descriptor: v1.Descriptor{Annotations: map[string]string{"vnd.docker.reference.type": "attestation-manifest"}}})
			m := addIndex(index)
			if test.nested {
				m = addIndex(mutate.AppendManifests(empty.Index, mutate.IndexAddendum{Add: index}))
			} else if test.single {
				digest, err := amd64.Digest()
				require.NoError(t, err)
				m = manifests[digest.String()]
			}
			manifests["original"] = m
			mu.Unlock()
			root := newCmd()
			var output bytes.Buffer
			root.SetOut(&output)
			root.SetErr(&output)
			root.SetArgs([]string{"pkg", "remote-tag", "--from-label", label, host + "/kernel:original", host + "/kernel:builder"})
			err := root.Execute()
			mu.Lock()
			defer mu.Unlock()
			if test.failure != "" {
				require.ErrorContains(t, err, test.failure)
				require.Empty(t, written, "invalid metadata must not change the alias")
			} else {
				require.NoError(t, err)
				require.Equal(t, want.body, written, "copy the complete recorded SDK index, not the kernel or today's compiler")
			}
			require.Zero(t, layerRequests)
		})
	}
}
