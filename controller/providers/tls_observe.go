package providers

import (
	"context"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"encoding/hex"
	"encoding/pem"
	"errors"
	"io"
	"net"
	"net/http"
	"slices"
	"strconv"
	"syscall"
	"time"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// TLSDialer reads the leaf certificate a host serves for one name, verified
// against the system roots and the controller's CA bundle, and has question,
// where there is one, asked over the same connection.
type TLSDialer interface {
	Peer(ctx context.Context, domain, connectHost string, question question) TLSPeer
}

// question is what a site is asked through its open connection: whether it
// answers, nil where that does not tell.
type question func(ctx context.Context, door http.RoundTripper) *bool

// NetTLSDialer reads a peer certificate over TCP.
type NetTLSDialer struct {
	Roots *x509.CertPool
}

func (d NetTLSDialer) Peer(ctx context.Context, domain, connectHost string, question question) TLSPeer {
	return d.peerAt(ctx, domain, net.JoinHostPort(connectHost, strconv.Itoa(tlsPort)), question)
}

// peerAt reads the leaf address serves for domain, verified chain and name. A
// site whose certificate is refused is asked nothing, so whether it answers is
// not known.
func (d NetTLSDialer) peerAt(ctx context.Context, domain, address string, question question) TLSPeer {
	ctx, cancel := context.WithTimeout(ctx, tlsDialTimeout)
	defer cancel()
	conn, err := (&net.Dialer{}).DialContext(ctx, "tcp", address)
	if err != nil {
		return TLSPeer{err: dialFailure(err), answers: new(false)}
	}
	defer conn.Close()
	asksWho := false
	client := tls.Client(conn, &tls.Config{
		ServerName: domain, RootCAs: d.Roots, MinVersion: tls.VersionTLS12,
		GetClientCertificate: func(*tls.CertificateRequestInfo) (*tls.Certificate, error) {
			asksWho = true
			return &tls.Certificate{}, nil
		},
	})
	peer := TLSPeer{answers: new(false)}
	if err := client.HandshakeContext(ctx); err != nil {
		peer.err = handshakeFailure(err)
		if refused, ok := errors.AsType[*tls.CertificateVerificationError](err); ok {
			peer.leaf, peer.answers = refused.UnverifiedCertificates[0], nil
		}
	} else {
		peer.leaf = client.ConnectionState().PeerCertificates[0]
		if question != nil {
			peer.answers = question(ctx, &http.Transport{
				DisableKeepAlives: true, MaxResponseHeaderBytes: siteHeaderLimit,
				DialTLSContext: func(context.Context, string, string) (net.Conn, error) { return client, nil },
			})
		}
	}
	// A server that asks for a client's certificate may be refusing HQ alone.
	if asksWho && peer.answers != nil && !*peer.answers {
		peer.answers = nil
	}
	return peer
}

// tlsReadError is a failed TLS reading: why, in a few words, with the cause.
type tlsReadError struct {
	reason string
	err    error
}

func (e *tlsReadError) Error() string { return e.reason }
func (e *tlsReadError) Unwrap() error { return e.err }

// transportFailureReason is the reset/timeout policy shared by TCP and TLS.
func transportFailureReason(err error, fallback string) string {
	var netErr net.Error
	switch {
	case errors.Is(err, syscall.ECONNRESET):
		return "connection reset"
	case errors.Is(err, context.DeadlineExceeded), errors.As(err, &netErr) && netErr.Timeout():
		return "timed out"
	default:
		return fallback
	}
}

// dialFailure names why a TCP connection to a consumer failed.
func dialFailure(err error) *tlsReadError {
	var dnsErr *net.DNSError
	reason := ""
	switch {
	case errors.As(err, &dnsErr):
		reason = "name does not resolve"
	case errors.Is(err, syscall.ECONNREFUSED):
		reason = "connection refused"
	default:
		reason = transportFailureReason(err, "connection failed")
	}
	return &tlsReadError{reason: reason, err: err}
}

// handshakeFailure names why a TLS handshake with a consumer failed.
func handshakeFailure(err error) *tlsReadError {
	var verify *tls.CertificateVerificationError
	var hostname x509.HostnameError
	var authority x509.UnknownAuthorityError
	var invalid x509.CertificateInvalidError
	var answered *net.OpError
	reason := ""
	switch {
	case errors.As(err, &verify), errors.As(err, &hostname), errors.As(err, &authority), errors.As(err, &invalid):
		reason = "certificate not trusted for this name"
	case errors.As(err, &answered) && answered.Op == "remote error":
		reason = "the server refused TLS for this name"
	case errors.Is(err, io.EOF), errors.Is(err, io.ErrUnexpectedEOF):
		reason = "connection closed during handshake"
	default:
		reason = transportFailureReason(err, "handshake failed")
	}
	return &tlsReadError{reason: reason, err: err}
}

// tlsReading is what one consumer served for one name, the certificate itself
// and when its authority issued it.
type tlsReading struct {
	runtime.TLSObservation
	pem, notBefore string
}

// TLSPeer is the certificate a server showed for one name, nil for none, why
// it is not trusted for it, and whether the name's site answered, nil where
// that is not known.
type TLSPeer struct {
	leaf    *x509.Certificate
	err     error
	answers *bool
}

// peersAt is what the machine ref connects to serves for each of domains,
// whatever each resolves to, and that machine's address, each asked its own of
// questions where there are any. They are read at once, so one that stopped
// answering costs one timeout.
func (r *Registry) peersAt(ctx context.Context, ref string, domains []string, questions ...question) (string, []TLSPeer, error) {
	target, err := r.Supplied.SSH(ref)
	if err != nil {
		return "", nil, err
	}
	peers := make([]TLSPeer, len(domains))
	_ = eachTogether(len(domains), func(i int) error {
		var asks question
		if len(questions) > 0 {
			asks = questions[i]
		}
		peers[i] = r.TLS.Peer(ctx, domains[i], target.Host, asks)
		return nil // each keeps its own error in peers
	})
	return target.Host, peers, nil
}

// readingOf is a certificate as served for domain.
func readingOf(domain string, certificate *x509.Certificate) tlsReading {
	digest := sha256.Sum256(certificate.Raw)
	sans := append([]string{}, certificate.DNSNames...)
	slices.Sort(sans)
	return tlsReading{runtime.TLSObservation{
		Domain:            domain,
		NotAfter:          stamp(certificate.NotAfter.Truncate(time.Second)),
		FingerprintSha256: hex.EncodeToString(digest[:]),
		Issuer:            issuerName(certificate),
		Sans:              sans,
	}, string(pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: certificate.Raw})), stamp(certificate.NotBefore)}
}

// issuerName is the issuer's organization, else its common name, as the last
// value of each the certificate carries.
func issuerName(certificate *x509.Certificate) string {
	organizations := certificate.Issuer.Organization
	if len(organizations) > 0 && organizations[len(organizations)-1] != "" {
		return organizations[len(organizations)-1]
	}
	if certificate.Issuer.CommonName != "" {
		return certificate.Issuer.CommonName
	}
	return "Unknown"
}
