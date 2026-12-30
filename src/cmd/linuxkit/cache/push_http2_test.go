package cache

import (
	"bytes"
	"context"
	"encoding/pem"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	v1 "github.com/google/go-containerregistry/pkg/v1"
	"github.com/google/go-containerregistry/pkg/v1/empty"
	"github.com/google/go-containerregistry/pkg/v1/layout"
	"github.com/google/go-containerregistry/pkg/v1/mutate"
	"github.com/google/go-containerregistry/pkg/v1/random"
	"github.com/linuxkit/linuxkit/src/cmd/linuxkit/registry"
	"github.com/stretchr/testify/require"
)

func TestPushRegistryHTTP2Policy(t *testing.T) {
	t.Setenv("GODEBUG", "http2client=1")
	t.Cleanup(func() { registry.SetHTTP2Enabled(true) })
	for _, test := range []struct {
		name, protocol string
		http2, index   bool
		archTags       bool
	}{
		{"default-image", "HTTP/2.0", true, false, false},
		{"http1-image", "HTTP/1.1", false, false, false},
		{"http1-index", "HTTP/1.1", false, true, false},
		{"http1-architecture-tags", "HTTP/1.1", false, true, true},
	} {
		t.Run(test.name, func(t *testing.T) {
			registry.SetHTTP2Enabled(test.http2)
			p, err := NewProvider(t.TempDir())
			require.NoError(t, err)
			image, err := random.Image(1024, 1)
			require.NoError(t, err)
			const source = "example.test/kernel:protocol"
			annotation := layout.WithAnnotations(map[string]string{"org.opencontainers.image.ref.name": source})
			if test.index {
				index := mutate.AppendManifests(empty.Index,
					mutate.IndexAddendum{Add: image, Descriptor: v1.Descriptor{Platform: &v1.Platform{OS: "linux", Architecture: "arm64"}}},
					mutate.IndexAddendum{Add: image, Descriptor: v1.Descriptor{Platform: &v1.Platform{OS: "linux", Architecture: "amd64"}}})
				require.NoError(t, p.cache.AppendIndex(index, annotation))
			} else {
				require.NoError(t, p.cache.AppendImage(image, annotation))
			}
			r := &progressRegistry{blobs: map[string][]byte{}, sessions: map[string][]byte{}, manifests: map[string][]byte{}}
			var mu sync.Mutex
			var protocols []string
			var tokenRequests, patches int
			var server *httptest.Server
			server = httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
				mu.Lock()
				protocols = append(protocols, req.Proto)
				if req.URL.Path == "/token" {
					tokenRequests++
				}
				if req.Method == http.MethodPatch {
					patches++
				}
				mu.Unlock()
				if req.URL.Path == "/token" {
					w.Header().Set("Content-Type", "application/json")
					_, _ = io.WriteString(w, `{"token":"test-token","expires_in":3600}`)
					return
				}
				if req.Header.Get("Authorization") != "Bearer test-token" {
					w.Header().Set("WWW-Authenticate", fmt.Sprintf(`Bearer realm="%s/token",service="test-registry"`, server.URL))
					w.WriteHeader(http.StatusUnauthorized)
					return
				}
				r.serve(w, req)
			}))
			server.EnableHTTP2 = true
			server.StartTLS()
			t.Cleanup(server.Close)
			registry.AddCert(pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: server.Certificate().Raw}))
			var trace bytes.Buffer
			ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
			defer cancel()
			target := strings.TrimPrefix(server.URL, "https://") + "/test:tag"
			require.NoError(t, p.PushWithOptions(ctx, source, target, test.archTags, true,
				PushOptions{Progress: PushProgressPlain, TraceUpload: true, TraceWriter: &trace}))
			mu.Lock()
			defer mu.Unlock()
			require.Positive(t, tokenRequests, "exercise the authentication transport too")
			require.Positive(t, patches)
			for _, protocol := range protocols {
				require.Equal(t, test.protocol, protocol)
			}
			records := traceRecords(t, trace.Bytes())
			require.Equal(t, test.http2, lastTraceEvent(t, records, "push_start")["registry_http2"])
			require.Equal(t, "success", lastTraceEvent(t, records, "push_end")["outcome"])
			require.Contains(t, trace.String(), `"http_protocol":"`+test.protocol+`"`)
			if test.archTags {
				r.mu.Lock()
				defer r.mu.Unlock()
				require.Contains(t, r.manifests, "tag-arm64")
				require.Contains(t, r.manifests, "tag-amd64")
			}
		})
	}
}
