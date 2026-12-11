// Package sign holds HQ's two client keys for Pocket ID in this host's TPM
// and mints the client assertions (RFC 7523) they sign:
//
//	hq-host sign --serve
//
// It runs as root on the host and answers one request read from its standard
// input, the connection severino-hq-sign.socket accepted. The socket listens
// in one directory per caller, named for it (Clients): the web container
// mounts web/ alone and reaches the sign-in key, the controller's mounts
// controller/ alone and reaches the manager key. Which key a request reaches
// is the socket the kernel says it was accepted on, never anything the
// request says, so the web can never obtain a manager assertion.
//
// A request is one word, `assertion` or `registration`, and the answer one
// line of JSON (Answer). The signer mints the whole assertion: its issuer
// (HQ's address), subject (the client), audience (Pocket ID's issuer) are the
// host's configuration (host.SignerConfig), its times this clock's and its
// jti fresh. A caller that could have bytes of its own signed could mint an
// assertion that stood for years, which is the key exported in all but name.
// Each stands for Lifetime: one token request, with Pocket ID's own leeway
// for the clocks, and replay protection spends its jti.
//
// Each key is made in the TPM on its first request, with the strongest of
// P-521, P-384 and P-256 ECDSA the TPM implements (template, strongest),
// under the TCG's ECC storage root key, derived again from the owner seed on
// each use. Its file in host.SignKeyDir holds only what the TPM wrapped,
// which only this TPM loads. So a copy of the disk, a backup or the VM's
// image carries no usable key, and neither container holds a key or the
// device. Root on the running host can use the device and the files, and an
// administrator of the hypervisor holds the virtual TPM's state: neither is
// what a TPM stops (docs/Security.md#sign-in-key).
package sign

import (
	"bufio"
	"crypto/rand"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"time"

	jose "github.com/go-jose/go-jose/v4"
	"github.com/go-jose/go-jose/v4/jwt"
	"github.com/google/go-tpm/tpm2/transport"

	"github.com/joeseverino/severino-hq/controller/host"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// Client is a caller of the signer, by the name of its socket's directory.
type Client string

// SignIn is the web's, for HQ's browser sign-in; Manager the controller's,
// for HQ's manager client.
const (
	SignIn  Client = "web"
	Manager Client = "controller"
)

// Clients are the callers, each with a directory and a key of its own.
var Clients = []Client{SignIn, Manager}

// Requests are what a caller may ask.
const (
	Assertion    = "assertion"
	Registration = "registration"
)

// Lifetime is how long an assertion stands.
const Lifetime = time.Minute

// requestLimit bounds one request line, its newline included.
const requestLimit = 64

// Answer is the one line a request is answered with: an assertion, or what
// an operator registers at Pocket ID and what holds the key; else why not.
type Answer struct {
	Assertion string          `json:"assertion,omitempty"`
	Issuer    string          `json:"issuer,omitempty"`
	Subject   string          `json:"subject,omitempty"`
	Audience  string          `json:"audience,omitempty"`
	Key       json.RawMessage `json:"key,omitempty"`
	HeldBy    string          `json:"held_by,omitempty"`
	Refused   string          `json:"refused,omitempty"`
}

// Signer answers for the keys in Keys, signed by the TPM Open reaches.
type Signer struct {
	// Config is the host's signer configuration; nil is a host that names
	// none, which signs nothing.
	Config *host.SignerConfig
	// Keys is the directory of the wrapped keys (host.SignKeyDir).
	Keys string
	// Open reaches the TPM (host.TPMDevice on a host).
	Open func() (transport.TPMCloser, error)
	Now  func() time.Time
}

// Main serves `hq-host sign --serve`: one request on stdin, its answer on
// stdout, for the client whose socket it came in on. It exits 0 once it has
// answered, whatever the answer; 2 when asked for anything but --serve.
func Main(args []string, stdin *os.File, stdout io.Writer, signer *Signer) int {
	if !slices.Equal(args, []string{"--serve"}) {
		write(stdout, Answer{Refused: "usage: hq-host sign --serve"})
		return 2
	}
	client, err := caller(stdin, host.SignSocketDir, 0, hostcore.WebUID)
	if err != nil {
		write(stdout, Answer{Refused: err.Error()})
		return 0
	}
	write(stdout, signer.Serve(client, stdin))
	return 0
}

// caller is the client whose socket under dir the connection on stdin was
// accepted on, refusing a peer whose account is not one of admitted: root and
// the containers' account.
func caller(stdin *os.File, dir string, admitted ...int) (Client, error) {
	// Read in place: net.FileConn would dup the descriptor and make the open
	// file it shares with stdin nonblocking, as package unit says.
	raw, err := stdin.SyscallConn()
	if err != nil {
		return "", errors.New("the request's connection could not be read")
	}
	uid, err := runtime.PeerUIDOf(raw)
	if err != nil {
		return "", errors.New("the request did not come over a local socket")
	}
	if !slices.Contains(admitted, uid) {
		return "", errors.New("the request came from an account that may not ask")
	}
	local, err := runtime.LocalPathOf(raw)
	if err != nil {
		return "", errors.New("the request's socket could not be named")
	}
	for _, client := range Clients {
		if local == filepath.Join(dir, string(client), host.SignSocketName) {
			return client, nil
		}
	}
	return "", errors.New("the request came in on a socket that holds no key")
}

// Serve reads one request for client and answers it.
func (s *Signer) Serve(client Client, in io.Reader) Answer {
	line, err := bufio.NewReaderSize(io.LimitReader(in, requestLimit), requestLimit).ReadString('\n')
	if err != nil && !errors.Is(err, io.EOF) {
		return Answer{Refused: "the request could not be read"}
	}
	request := strings.TrimSuffix(line, "\n")
	if request != Assertion && request != Registration {
		return Answer{Refused: "a request is `assertion` or `registration`"}
	}
	if s.Config == nil {
		return Answer{Refused: "this host's configuration names no signer (signer in /etc/severino-hq/host.json)"}
	}
	tpm, err := s.Open()
	if err != nil {
		return Answer{Refused: "the TPM could not be opened: " + err.Error()}
	}
	defer tpm.Close()
	k, err := s.key(tpm, client)
	if err != nil {
		return Answer{Refused: err.Error()}
	}
	public, err := k.jwk()
	if err != nil {
		return Answer{Refused: err.Error()}
	}
	issuer, subject, audience := s.claims(client)
	if request == Registration {
		encoded, err := public.MarshalJSON()
		if err != nil {
			return Answer{Refused: err.Error()}
		}
		return Answer{Issuer: issuer, Subject: subject, Audience: audience, Key: encoded, HeldBy: heldBy(tpm)}
	}
	assertion, err := s.mint(tpm, k, public, client)
	if errors.Is(err, errUnloadable) {
		return Answer{Refused: fmt.Sprintf("the TPM no longer loads HQ's %s key; run `hq-host sign --renew %s` on the host and register the key it prints", client, client)}
	}
	if err != nil {
		return Answer{Refused: err.Error()}
	}
	return Answer{Assertion: assertion}
}

// claims are the issuer, subject and audience of client's assertions.
func (s *Signer) claims(client Client) (issuer, subject, audience string) {
	subject = s.Config.SignIn
	if client == Manager {
		subject = s.Config.Manager
	}
	return s.Config.Origin, subject, s.Config.Issuer
}

// key is client's key, made in the TPM first when there is none.
func (s *Signer) key(tpm transport.TPM, client Client) (key, error) {
	path := filepath.Join(s.Keys, string(client)+".tpm")
	k, found, err := readKey(path)
	if err != nil || found {
		return k, err
	}
	made, err := create(tpm)
	if err != nil {
		return key{}, err
	}
	return keep(path, made)
}

// mint is one assertion of client, signed in the TPM.
func (s *Signer) mint(tpm transport.TPM, k key, public jose.JSONWebKey, client Client) (string, error) {
	signer, err := jose.NewSigner(
		jose.SigningKey{Algorithm: jose.SignatureAlgorithm(public.Algorithm), Key: opaque{tpm: tpm, key: k, public: public}},
		(&jose.SignerOptions{}).WithType("JWT").WithHeader("kid", public.KeyID),
	)
	if err != nil {
		return "", err
	}
	issuer, subject, audience := s.claims(client)
	now := s.Now()
	return jwt.Signed(signer).Claims(jwt.Claims{
		Issuer:   issuer,
		Subject:  subject,
		Audience: jwt.Audience{audience},
		IssuedAt: jwt.NewNumericDate(now),
		Expiry:   jwt.NewNumericDate(now.Add(Lifetime)),
		ID:       rand.Text(),
	}).Serialize()
}

// opaque is the TPM's key as go-jose signs with one it cannot hold
// (go-jose v4.1.9 opaque.go, OpaqueSigner): handed the JWS signing input,
// it returns the signature as JWS writes it.
type opaque struct {
	tpm    transport.TPM
	key    key
	public jose.JSONWebKey
}

func (o opaque) Public() *jose.JSONWebKey { return &o.public }

func (o opaque) Algs() []jose.SignatureAlgorithm {
	return []jose.SignatureAlgorithm{jose.SignatureAlgorithm(o.public.Algorithm)}
}

func (o opaque) SignPayload(payload []byte, alg jose.SignatureAlgorithm) ([]byte, error) {
	s, _, err := o.key.suite()
	if err != nil {
		return nil, err
	}
	if alg != s.alg {
		return nil, jose.ErrUnsupportedAlgorithm
	}
	digest := s.sum.New()
	digest.Write(payload)
	return o.key.sign(o.tpm, digest.Sum(nil))
}

func write(out io.Writer, answer Answer) {
	encoder := json.NewEncoder(out)
	encoder.SetEscapeHTML(false)
	_ = encoder.Encode(answer)
}
