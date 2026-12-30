package registry

import (
	"encoding/pem"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/google/go-containerregistry/pkg/name"
	"github.com/google/go-containerregistry/pkg/v1/remote"
	"github.com/stretchr/testify/require"
)

func resetTransportConfig(t *testing.T) {
	t.Helper()
	transportConfig.Lock()
	previousHTTP2, previousCerts := transportConfig.http2Enabled, transportConfig.certs
	invalidateTransport()
	transportConfig.http2Enabled, transportConfig.certs = true, nil
	transportConfig.Unlock()
	t.Cleanup(func() {
		transportConfig.Lock()
		defer transportConfig.Unlock()
		invalidateTransport()
		transportConfig.http2Enabled, transportConfig.certs = previousHTTP2, previousCerts
	})
}

func TestRegistryTransportNegotiation(t *testing.T) {
	resetTransportConfig(t)
	t.Setenv("GODEBUG", "http2client=1")
	server := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.WriteString(w, r.Proto)
	}))
	server.EnableHTTP2 = true
	server.StartTLS()
	t.Cleanup(server.Close)
	AddCert(pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: server.Certificate().Raw}))

	// Switching policy must affect new clients without changing old transports,
	// the library default, or its already configured HTTP/2 handler.
	for _, enabled := range []bool{true, false, true} {
		SetHTTP2Enabled(enabled)
		tr, err := NewTransport()
		require.NoError(t, err)
		client := &http.Client{Transport: tr}
		resp, err := client.Get(server.URL)
		require.NoError(t, err)
		body, err := io.ReadAll(resp.Body)
		_ = resp.Body.Close()
		require.NoError(t, err)
		expected := "HTTP/1.1"
		if enabled {
			expected = "HTTP/2.0"
		}
		require.Equal(t, expected, string(body))
		tr.CloseIdleConnections()
	}
	require.True(t, remote.DefaultTransport.(*http.Transport).ForceAttemptHTTP2)
}

func TestRegistryTransportHonorsGoHTTP2Override(t *testing.T) {
	resetTransportConfig(t)
	t.Setenv("GODEBUG", "http2client=0")
	server := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.WriteString(w, r.Proto)
	}))
	server.EnableHTTP2 = true
	server.StartTLS()
	t.Cleanup(server.Close)
	AddCert(pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: server.Certificate().Raw}))
	tr, err := NewTransport()
	require.NoError(t, err)
	t.Cleanup(tr.CloseIdleConnections)
	resp, err := (&http.Client{Transport: tr}).Get(server.URL)
	require.NoError(t, err)
	defer func() { _ = resp.Body.Close() }()
	require.Equal(t, "HTTP/1.1", resp.Proto)
}

func TestRegistryTransportPreservesWrappedClient(t *testing.T) {
	resetTransportConfig(t)
	SetHTTP2Enabled(false)
	seen := 0
	server := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Proto != "HTTP/1.1" {
			t.Errorf("unexpected protocol: %s", r.Proto)
		}
		w.Header().Set("Content-Type", "application/vnd.oci.image.index.v1+json")
		_, _ = io.WriteString(w, `{"schemaVersion":2,"manifests":[]}`)
	}))
	server.EnableHTTP2 = true
	server.StartTLS()
	t.Cleanup(server.Close)
	AddCert(pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: server.Certificate().Raw}))
	tr, err := NewTransport()
	require.NoError(t, err)
	t.Cleanup(tr.CloseIdleConnections)
	wrapped := transportFunc(func(r *http.Request) (*http.Response, error) {
		seen++
		return tr.RoundTrip(r)
	})
	ref, err := name.ParseReference(strings.TrimPrefix(server.URL, "https://") + "/test:tag")
	require.NoError(t, err)
	_, err = GetRemote().Get(ref, remote.WithTransport(wrapped))
	require.NoError(t, err)
	require.Positive(t, seen, "custom CAs must not replace the tracing wrapper")
	// The default registry path must use the configured transport too.
	_, err = GetRemote().Get(ref)
	require.NoError(t, err)
}

type transportFunc func(*http.Request) (*http.Response, error)

func (f transportFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }
