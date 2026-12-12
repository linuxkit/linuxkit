package cache

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/containerd/containerd/v2/pkg/reference"
	"github.com/stretchr/testify/require"
)

// registryWithManifestStatus serves /v2/ and answers every manifest lookup with status.
func registryWithManifestStatus(t *testing.T, status int) string {
	t.Helper()
	s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		if req.URL.Path == "/v2/" {
			w.WriteHeader(http.StatusOK)
			return
		}
		w.WriteHeader(status)
	}))
	t.Cleanup(s.Close)
	return strings.TrimPrefix(s.URL, "http://")
}

func imageInRegistry(t *testing.T, host string) (bool, error) {
	t.Helper()
	ref, err := reference.Parse(host + "/test/pkg:tag")
	require.NoError(t, err)
	return (&Provider{}).ImageInRegistry(&ref, "", "amd64")
}

func TestImageInRegistryNotFound(t *testing.T) {
	exists, err := imageInRegistry(t, registryWithManifestStatus(t, http.StatusNotFound))
	require.NoError(t, err)
	require.False(t, exists)
}

// Docker Hub answers 401 for a repository that does not exist.
func TestImageInRegistryUnauthorized(t *testing.T) {
	exists, err := imageInRegistry(t, registryWithManifestStatus(t, http.StatusUnauthorized))
	require.NoError(t, err)
	require.False(t, exists)
}

func TestImageInRegistryServerError(t *testing.T) {
	_, err := imageInRegistry(t, registryWithManifestStatus(t, http.StatusInternalServerError))
	require.Error(t, err)
}

func TestImageInRegistryUnreachable(t *testing.T) {
	s := httptest.NewServer(http.NotFoundHandler())
	host := strings.TrimPrefix(s.URL, "http://")
	s.Close()
	_, err := imageInRegistry(t, host)
	require.Error(t, err)
}
