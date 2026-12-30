package registry

import (
	"crypto/tls"
	"crypto/x509"
	"fmt"
	"net/http"
	"sync"

	"github.com/google/go-containerregistry/pkg/v1/remote"
)

var transportConfig = struct {
	sync.Mutex
	http2Enabled bool
	certs        [][]byte
	shared       *http.Transport
}{http2Enabled: true}

// SetHTTP2Enabled controls HTTP/2 negotiation for subsequently created registry
// clients. Existing clients are not modified. Disabling HTTP/2 still uses HTTPS.
func SetHTTP2Enabled(enabled bool) {
	transportConfig.Lock()
	defer transportConfig.Unlock()
	if transportConfig.http2Enabled != enabled {
		transportConfig.http2Enabled = enabled
		invalidateTransport()
	}
}

// HTTP2Enabled reports whether registry clients may negotiate HTTP/2. Go's
// GODEBUG=http2client=0 setting can additionally disable it.
func HTTP2Enabled() bool {
	transportConfig.Lock()
	defer transportConfig.Unlock()
	return transportConfig.http2Enabled
}

// AddCert augments the system certificate roots for new registry clients.
func AddCert(cert []byte) {
	transportConfig.Lock()
	defer transportConfig.Unlock()
	transportConfig.certs = append(transportConfig.certs, append([]byte(nil), cert...))
	invalidateTransport()
}

// invalidateTransport is called with transportConfig locked.
func invalidateTransport() {
	if transportConfig.shared != nil {
		transportConfig.shared.CloseIdleConnections()
		transportConfig.shared = nil
	}
}

// NewTransport returns an independent registry transport, including the CLI's
// protocol policy and extra CAs. Callers can wrap it for tracing and close its
// idle connections without affecting other registry clients.
func NewTransport() (*http.Transport, error) {
	base, err := defaultTransport()
	if err != nil {
		return nil, err
	}
	return base.Clone(), nil
}

// defaultTransport shares connection pools between ordinary registry requests.
func defaultTransport() (*http.Transport, error) {
	transportConfig.Lock()
	defer transportConfig.Unlock()
	if transportConfig.shared != nil {
		return transportConfig.shared, nil
	}
	base := remote.DefaultTransport.(*http.Transport).Clone()
	// Clone can inherit HTTP/2 handlers and ALPN settings installed lazily on
	// the library default. Let this client's initialization negotiate afresh,
	// including honoring Go's GODEBUG=http2client setting.
	delete(base.TLSNextProto, "h2")
	if len(base.TLSNextProto) == 0 {
		base.TLSNextProto = nil
	}
	if base.TLSClientConfig != nil {
		protos := make([]string, 0, len(base.TLSClientConfig.NextProtos))
		for _, proto := range base.TLSClientConfig.NextProtos {
			if proto != "h2" {
				protos = append(protos, proto)
			}
		}
		base.TLSClientConfig.NextProtos = protos
	}
	if !transportConfig.http2Enabled {
		base.Protocols = new(http.Protocols)
		base.Protocols.SetHTTP1(true)
		base.ForceAttemptHTTP2 = false
		// The library's default transport may already have negotiated HTTP/2.
		// Do not inherit its installed handler or advertise h2 through ALPN.
		base.TLSNextProto = make(map[string]func(string, *tls.Conn) http.RoundTripper)
		if base.TLSClientConfig != nil {
			base.TLSClientConfig.NextProtos = []string{"http/1.1"}
		}
	}
	if len(transportConfig.certs) != 0 {
		roots, err := x509.SystemCertPool()
		if err != nil || roots == nil {
			roots = x509.NewCertPool()
		}
		for _, cert := range transportConfig.certs {
			if !roots.AppendCertsFromPEM(cert) {
				return nil, fmt.Errorf("failed to append CA certificate")
			}
		}
		if base.TLSClientConfig == nil {
			base.TLSClientConfig = new(tls.Config)
		}
		base.TLSClientConfig.RootCAs = roots
	}
	transportConfig.shared = base
	return base, nil
}
