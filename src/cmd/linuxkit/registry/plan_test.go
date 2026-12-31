package registry

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/google/go-containerregistry/pkg/authn"
	"github.com/google/go-containerregistry/pkg/name"
	v1 "github.com/google/go-containerregistry/pkg/v1"
	"github.com/google/go-containerregistry/pkg/v1/remote"
	"github.com/google/go-containerregistry/pkg/v1/types"
	"github.com/stretchr/testify/require"
)

type planMetadata struct {
	body []byte
	kind types.MediaType
}

type planFixture struct {
	server    *httptest.Server
	manifests map[string]planMetadata
	configs   map[string][]byte
	status    int
	ping      int
	mu        sync.Mutex
	layers    int
	writes    int
}

func newPlanFixture(t *testing.T) *planFixture {
	t.Helper()
	f := &planFixture{manifests: map[string]planMetadata{}, configs: map[string][]byte{}, ping: http.StatusOK}
	f.server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		f.mu.Lock()
		defer f.mu.Unlock()
		if r.Method != http.MethodGet && r.Method != http.MethodHead {
			f.writes++
			w.WriteHeader(http.StatusMethodNotAllowed)
			return
		}
		if r.URL.Path == "/v2/" {
			w.WriteHeader(f.ping)
			return
		}
		key := r.URL.Path[strings.LastIndex(r.URL.Path, "/")+1:]
		if strings.Contains(r.URL.Path, "/manifests/") {
			if key == "tag" && f.status != 0 {
				w.WriteHeader(f.status)
				return
			}
			metadata, exists := f.manifests[key]
			if !exists {
				w.WriteHeader(http.StatusNotFound)
				return
			}
			w.Header().Set("Content-Type", string(metadata.kind))
			hash, size, err := v1.SHA256(bytes.NewReader(metadata.body))
			if err != nil {
				http.Error(w, err.Error(), http.StatusInternalServerError)
				return
			}
			w.Header().Set("Docker-Content-Digest", hash.String())
			w.Header().Set("Content-Length", fmt.Sprint(size))
			_, _ = w.Write(metadata.body)
			return
		}
		if strings.Contains(r.URL.Path, "/blobs/") {
			config, exists := f.configs[key]
			if exists {
				_, _ = w.Write(config)
				return
			}
			f.layers++
		}
		w.WriteHeader(http.StatusNotFound)
	}))
	t.Cleanup(f.server.Close)
	return f
}

func (f *planFixture) metadata(t *testing.T, kind types.MediaType, value interface{}) v1.Descriptor {
	t.Helper()
	raw, err := json.Marshal(value)
	require.NoError(t, err)
	hash, size, err := v1.SHA256(bytes.NewReader(raw))
	require.NoError(t, err)
	f.manifests[hash.String()] = planMetadata{raw, kind}
	return v1.Descriptor{MediaType: kind, Digest: hash, Size: size}
}

func (f *planFixture) image(t *testing.T, arch, variant string) v1.Descriptor {
	t.Helper()
	config := f.metadata(t, types.OCIConfigJSON, v1.ConfigFile{OS: "linux", Architecture: arch, Variant: variant})
	f.configs[config.Digest.String()] = f.manifests[config.Digest.String()].body
	delete(f.manifests, config.Digest.String())
	// The layer is intentionally unavailable: planning must never request it.
	layer, size, err := v1.SHA256(strings.NewReader("large kernel payload"))
	require.NoError(t, err)
	desc := f.metadata(t, types.OCIManifestSchema1, v1.Manifest{SchemaVersion: 2, MediaType: types.OCIManifestSchema1,
		Config: config, Layers: []v1.Descriptor{{MediaType: types.OCILayer, Digest: layer, Size: size}}})
	desc.Platform = &v1.Platform{OS: "linux", Architecture: arch, Variant: variant}
	return desc
}

func (f *planFixture) index(t *testing.T, children ...v1.Descriptor) v1.Descriptor {
	t.Helper()
	return f.metadata(t, types.OCIImageIndex, v1.IndexManifest{SchemaVersion: 2, MediaType: types.OCIImageIndex, Manifests: children})
}

func (f *planFixture) publish(root v1.Descriptor) {
	f.manifests["tag"] = f.manifests[root.Digest.String()]
}

func (f *planFixture) resolve(t *testing.T, requested ...v1.Platform) (ImageAvailability, error) {
	t.Helper()
	ref, err := name.ParseReference(strings.TrimPrefix(f.server.URL, "http://")+"/test:tag", name.Insecure)
	require.NoError(t, err)
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	result, err := ResolvePlatforms(ctx, ref, requested, remote.WithAuth(authn.Anonymous),
		remote.WithRetryBackoff(remote.Backoff{Duration: time.Millisecond, Factor: 1, Steps: 1}))
	f.mu.Lock()
	defer f.mu.Unlock()
	require.Zero(t, f.writes, "planning must be read-only")
	return result, err
}

func TestResolvePlatformsNestedPartialMetadataOnly(t *testing.T) {
	f := newPlanFixture(t)
	amd := f.image(t, "amd64", "")
	arm := f.image(t, "arm64", "")
	arm.Platform = nil // Config must establish the platform when absent in the descriptor.
	attestation := f.image(t, "riscv64", "")
	attestation.Annotations = map[string]string{"vnd.docker.reference.type": "attestation-manifest"}
	nested := f.index(t, amd, arm, attestation)
	root := f.index(t, nested, nested)
	f.publish(root)
	result, err := f.resolve(t, v1.Platform{OS: "linux", Architecture: "amd64"},
		v1.Platform{OS: "linux", Architecture: "arm64"}, v1.Platform{OS: "linux", Architecture: "riscv64"})
	require.NoError(t, err)
	require.Equal(t, root.Digest.String(), result.RootDigest)
	require.True(t, result.Platforms[0].Exists)
	require.Equal(t, amd.Digest.String(), result.Platforms[0].ManifestDigest)
	require.Equal(t, arm.Digest.String(), result.Platforms[1].ManifestDigest)
	require.False(t, result.Platforms[2].Exists, "attestations do not satisfy runtime platform coverage")
	f.mu.Lock()
	defer f.mu.Unlock()
	require.Zero(t, f.layers)
}

func TestResolvePlatformsSingleImageAndVariants(t *testing.T) {
	f := newPlanFixture(t)
	image := f.image(t, "amd64", "v2")
	f.publish(image)
	result, err := f.resolve(t, v1.Platform{OS: "linux", Architecture: "amd64", Variant: "v2"},
		v1.Platform{OS: "linux", Architecture: "arm64"}, v1.Platform{OS: "windows", Architecture: "amd64"})
	require.NoError(t, err)
	require.True(t, result.Platforms[0].Exists)
	require.False(t, result.Platforms[1].Exists)
	require.False(t, result.Platforms[2].Exists)
	root := f.index(t, image, f.image(t, "amd64", "v3"))
	f.publish(root)
	_, err = f.resolve(t, v1.Platform{OS: "linux", Architecture: "amd64"})
	require.ErrorContains(t, err, "multiple runtime manifests")
	result, err = f.resolve(t, v1.Platform{OS: "linux", Architecture: "amd64", Variant: "v3"})
	require.NoError(t, err)
	require.True(t, result.Platforms[0].Exists)
}

func TestResolvePlatformsOnlyRootManifestNotFoundIsAbsence(t *testing.T) {
	for _, status := range []int{404, 401, 403, 429, 500} {
		t.Run(fmt.Sprint(status), func(t *testing.T) {
			f := newPlanFixture(t)
			f.status = status
			result, err := f.resolve(t, v1.Platform{OS: "linux", Architecture: "amd64"})
			if status == 404 {
				require.NoError(t, err)
				require.Empty(t, result.RootDigest)
				require.False(t, result.Platforms[0].Exists)
			} else {
				require.Error(t, err, "lookup failures must not authorize a build")
			}
		})
	}
	for _, missing := range []string{"index", "config", "ping"} {
		t.Run(missing, func(t *testing.T) {
			f := newPlanFixture(t)
			image := f.image(t, "arm64", "")
			index := f.index(t, image)
			root := f.index(t, index)
			f.publish(root)
			switch missing {
			case "index":
				delete(f.manifests, index.Digest.String())
			case "config":
				f.configs = map[string][]byte{}
			case "ping":
				f.ping = http.StatusNotFound
			}
			_, err := f.resolve(t, v1.Platform{OS: "linux", Architecture: "arm64"})
			require.Error(t, err)
		})
	}
}

func TestResolvePlatformsRejectsDescriptorConfigMismatch(t *testing.T) {
	f := newPlanFixture(t)
	image := f.image(t, "arm64", "")
	image.Platform.Architecture = "amd64"
	f.publish(f.index(t, image))
	_, err := f.resolve(t, v1.Platform{OS: "linux", Architecture: "amd64"})
	require.ErrorContains(t, err, "descriptor/config platform mismatch")
}

func TestResolvePlatformsRejectsMalformedMetadataAndTransportFailure(t *testing.T) {
	t.Run("invalid-index-schema", func(t *testing.T) {
		f := newPlanFixture(t)
		f.publish(f.metadata(t, types.OCIImageIndex, v1.IndexManifest{SchemaVersion: 99, MediaType: types.OCIImageIndex}))
		_, err := f.resolve(t, v1.Platform{OS: "linux", Architecture: "amd64"})
		require.ErrorContains(t, err, "invalid image index metadata")
	})
	t.Run("unreachable-registry", func(t *testing.T) {
		f := newPlanFixture(t)
		f.server.Close()
		_, err := f.resolve(t, v1.Platform{OS: "linux", Architecture: "amd64"})
		require.Error(t, err)
	})
	t.Run("canceled", func(t *testing.T) {
		f := newPlanFixture(t)
		ref, err := name.ParseReference(strings.TrimPrefix(f.server.URL, "http://")+"/test:tag", name.Insecure)
		require.NoError(t, err)
		ctx, cancel := context.WithCancel(context.Background())
		cancel()
		_, err = ResolvePlatforms(ctx, ref, []v1.Platform{{OS: "linux", Architecture: "amd64"}}, remote.WithAuth(authn.Anonymous))
		require.Error(t, err)
	})
}
