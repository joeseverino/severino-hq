// Package sign holds HQ's two client keys for Pocket ID in this host's TPM
// and mints the client assertions (RFC 7523) they sign:
//
//	hq-host sign --provision CLIENT   make CLIENT's key, when it has none, and print its registration
//	hq-host sign --renew CLIENT       make CLIENT a new key in place of its old one, and print it
//	hq-host sign --serve CLIENT       answer one request on CLIENT's socket
//	hq-host sign --probe CLIENT       prove the TPM signs and loads CLIENT's key (Probe)
//
// The CLIENT is web, for HQ's browser sign-in, or controller, for its
// manager. Each has an account of its own on the host (deploy/sysusers),
// which alone owns that client's key and reaches the TPM through the tss
// group, and never root: each socket's service runs as it, as does the
// probe, and --provision and --renew, run as root, give root up for it
// (Become) before they touch the TPM or a key. So a flaw in the signer
// reaches one client's key, and neither the other's nor what root owns.
//
// Each client has a socket of its own (severino-hq-sign-web.socket and
// severino-hq-sign-controller.socket) in a directory of its own, root's and
// entered only by a group only that client's container is given, which
// mounts it read-only. The kernel decides who connects, and no caller can
// unlink the socket or bind one of its own in its place, so the answer a
// container reads is always its own service's. Which key a request reaches
// is the unit systemd started for the socket, never anything the request
// says. The peer's account is checked last (admitted), for a process of
// another account that holds the group all the same.
//
// A request is one word, `assertion` or `registration`, read within
// readLimit, and the answer one line of JSON (Answer), logged to the journal
// as one line without the assertion. The signer mints the whole assertion:
// its issuer (HQ's address), subject (the client) and audience (Pocket ID's
// issuer) are the host's configuration (host.SignerConfig), its times this
// clock's and its jti fresh. A caller that could have bytes of its own signed
// could mint an assertion that stood for years, which is the key exported in
// all but name. Each stands for runtime.AssertionLifetime: one token request, with Pocket ID's
// own leeway for the clocks, and replay protection spends its jti.
//
// Only --provision and --renew make a key, never a request, with the
// strongest of P-521, P-384 and P-256 ECDSA the TPM implements (choose),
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
	"io/fs"
	"log/slog"
	"os"
	"os/user"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"time"

	jose "github.com/go-jose/go-jose/v4"
	"github.com/go-jose/go-jose/v4/jwt"
	"github.com/google/go-tpm/tpm2/transport"
	"golang.org/x/sys/unix"

	"github.com/joeseverino/severino-hq/controller/host"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// Client is a caller of the signer, by the name of its directories.
type Client string

// SignIn is the web's, for HQ's browser sign-in; Manager the controller's,
// for HQ's manager client.
const (
	SignIn  Client = host.SignWeb
	Manager Client = host.SignController
)

// Clients are the callers, each with a socket and a key of its own.
var Clients = []Client{SignIn, Manager}

// Requests are what a caller may ask.
const (
	Assertion    = "assertion"
	Registration = "registration"
)

const (
	// requestLimit bounds one request line, its newline included.
	requestLimit = 64
	// readLimit bounds the wait for it, so a caller that connects and says
	// nothing holds no instance of root's open.
	readLimit = 5 * time.Second
)

// Answer is the one line a request is answered with: an assertion, or what
// an operator registers at Pocket ID and what holds the key; else why not,
// and the command on the host that fixes it when one does.
type Answer struct {
	Assertion string          `json:"assertion,omitempty"`
	Issuer    string          `json:"issuer,omitempty"`
	Subject   string          `json:"subject,omitempty"`
	Audience  string          `json:"audience,omitempty"`
	Key       json.RawMessage `json:"key,omitempty"`
	HeldBy    string          `json:"held_by,omitempty"`
	Refused   string          `json:"refused,omitempty"`
	Command   string          `json:"command,omitempty"`
}

// Signer answers for the keys in Keys, signed by the TPM Open reaches.
type Signer struct {
	// Config is the host's signer configuration; nil is a host that names
	// none, which signs nothing.
	Config *host.SignerConfig
	// Keys is the directory of the wrapped keys (host.SignKeyDir).
	Keys string
	// Device is the TPM's device (host.TPMDevice), and Open reaches it.
	Device string
	Open   func() (transport.TPMCloser, error)
	// Notify tells the service manager a state (host.Notify), which keeps
	// a probe's STATUS for hq-host check to read.
	Notify func(state string) error
	Now    func() time.Time
	// Log is the journal: one line an answer.
	Log *slog.Logger
	// Caller is the one account a request may come from: the containers'
	// (hostcore.WebUID).
	Caller int
	// Become gives up root for the account that owns a client's key
	// directory, before --provision or --renew touches the TPM or a key.
	Become func(dir string) error
	// Former is the files that held a client's key before the TPM did
	// (host.Machine.FormerKeys), which --provision and --renew remove.
	Former func(client Client) ([]string, error)
}

// usage is how `hq-host sign` is run.
const usage = "usage: hq-host sign --provision|--renew|--serve|--probe web|controller"

// Main runs `hq-host sign`. --serve exits 0 once it has answered, whatever
// the answer; --provision and --renew exit 0 with the registration printed,
// and --probe once every step passed, or host.SignProbeInFile, each 1 with
// why not, the probe host.SignProbeUnprovisioned for a key not yet made;
// anything else is 2.
func Main(args []string, stdin *os.File, stdout, stderr io.Writer, signer *Signer) int {
	if len(args) != 2 || !slices.Contains(Clients, Client(args[1])) {
		fmt.Fprintln(stderr, usage)
		return 2
	}
	client := Client(args[1])
	switch args[0] {
	case "--probe":
		said, inFile, err := signer.Probe(client)
		if err != nil {
			said = err.Error()
		}
		if said != "" {
			_ = signer.Notify("STATUS=" + said)
		}
		switch {
		case err != nil:
			fmt.Fprintf(stderr, "hq-host sign: %s\n", said)
			if errors.Is(err, errNotProvisioned) {
				return host.SignProbeUnprovisioned
			}
			return 1
		case said != "":
			fmt.Fprintln(stdout, said)
		}
		if inFile {
			return host.SignProbeInFile
		}
		return 0
	case "--serve":
		uid, err := admitted(stdin, signer.Caller)
		if err != nil {
			signer.Log.Info("hq-host sign", "client", client, "peer", uid, "outcome", "refused", "error", err)
			write(stdout, Answer{Refused: "the request came from an account that may not ask"})
			return 0
		}
		write(stdout, signer.Serve(client, stdin))
		return 0
	case "--provision", "--renew":
		answer, err := signer.provisioned(client, args[0] == "--renew", stdout)
		if err != nil {
			fmt.Fprintf(stderr, "hq-host sign: %v\n", err)
			return 1
		}
		printRegistration(stdout, client, answer)
		return 0
	}
	fmt.Fprintln(stderr, usage)
	return 2
}

// admitted is nil when the connection on stdin is a local socket's from the
// account caller, its reads then bounded; else why not, with the peer's uid
// where the kernel named one.
func admitted(stdin *os.File, caller int) (int, error) {
	// Read in place: net.FileConn would dup the descriptor and make the open
	// file it shares with stdin nonblocking, as package unit says.
	raw, err := stdin.SyscallConn()
	if err != nil {
		return -1, err
	}
	uid, err := runtime.PeerUIDOf(raw)
	switch {
	case err != nil:
		return -1, err
	case uid != caller:
		return uid, fmt.Errorf("the peer's account is %d, and only %d may ask", uid, caller)
	}
	return uid, runtime.ReadTimeoutOf(raw, readLimit)
}

// served is what the journal says of one answer: what the page is never
// told (why the TPM refused) among it.
type served struct {
	request, kid, jti string
	expires           time.Time
	detail            error
}

// Serve reads one request for client and answers it.
func (s *Signer) Serve(client Client, in io.Reader) Answer {
	var record served
	answer := s.serve(client, in, &record)
	outcome := "answered"
	if answer.Refused != "" {
		outcome = answer.Refused
	}
	attrs := []any{"client", client, "request", record.request, "kid", record.kid, "jti", record.jti, "outcome", outcome}
	if !record.expires.IsZero() {
		attrs = append(attrs, "exp", record.expires.Unix())
	}
	if record.detail != nil {
		attrs = append(attrs, "error", record.detail)
	}
	s.Log.Info("hq-host sign", attrs...)
	return answer
}

func (s *Signer) serve(client Client, in io.Reader, record *served) Answer {
	line, err := bufio.NewReaderSize(io.LimitReader(in, requestLimit), requestLimit).ReadString('\n')
	if err != nil && !errors.Is(err, io.EOF) {
		return Answer{Refused: "the request could not be read"}
	}
	record.request = strings.TrimSuffix(line, "\n")
	if record.request != Assertion && record.request != Registration {
		record.request = ""
		return Answer{Refused: "a request is `assertion` or `registration`"}
	}
	if s.Config == nil {
		return Answer{Refused: "this host's configuration names no signer (signer in " + host.ConfigFile + ")"}
	}
	answer, err := s.answer(client, record)
	if err != nil {
		record.detail = err
		return refusal(client, err)
	}
	return answer
}

// answer is the answer to record's request, signed in the TPM.
func (s *Signer) answer(client Client, record *served) (Answer, error) {
	tpm, err := s.Open()
	if err != nil {
		return Answer{}, fmt.Errorf("%w: %w", errUnopened, err)
	}
	defer tpm.Close()
	k, err := readKey(s.path(client))
	if err != nil {
		return Answer{}, err
	}
	public, err := k.jwk()
	if err != nil {
		return Answer{}, err
	}
	record.kid = public.KeyID
	if record.request == Registration {
		return s.registrationOf(tpm, client, k)
	}
	assertion, err := s.mint(tpm, k, public, client, record)
	return Answer{Assertion: assertion}, err
}

// errUnopened is a TPM this account could not open.
var errUnopened = errors.New("the TPM could not be opened")

// unreachable is a key directory this account cannot enter, missing or shut
// by a directory on its path, which the install's tmpfiles rule makes right.
type unreachable struct{ account, dir string }

func (u *unreachable) Error() string {
	return fmt.Sprintf("%s cannot enter %s", u.account, u.dir)
}

// unread is why the key at path could not be read (err): its directory out of
// this account's reach, as access(2) answers for the process's own account;
// no key made yet; or err itself.
func unread(path string, err error) error {
	dir := filepath.Dir(path)
	if unix.Access(dir, unix.X_OK) != nil {
		return &unreachable{account: me(), dir: dir}
	}
	if errors.Is(err, fs.ErrNotExist) {
		return errNotProvisioned
	}
	return err
}

// me is this process's account by name, or by number where the account
// database has none.
func me() string {
	if account, err := user.Current(); err == nil {
		return account.Username
	}
	return strconv.Itoa(os.Getuid())
}

// refusal is the one fixed sentence a page is told for each kind of refusal,
// with the command on the host that fixes it or says why; what the TPM said
// goes to the journal alone.
func refusal(client Client, err error) Answer {
	if refused, ok := known(client, err); ok {
		return refused
	}
	return Answer{Refused: fmt.Sprintf("this host's TPM did not sign with HQ's %s key", client), Command: journalOf(client)}
}

// known is refusal's sentence for a kind of refusal the signer tells apart,
// with the command that fixes it; false for any other, whose detail only the
// journal of the run that met it holds.
func known(client Client, err error) (Answer, bool) {
	var shut *unreachable
	switch {
	case errors.As(err, &shut):
		return Answer{Refused: fmt.Sprintf("%s, which holds HQ's %s key", shut, client), Command: "sudo " + host.HostProgram + " install"}, true
	case errors.Is(err, errNotProvisioned):
		return Answer{Refused: fmt.Sprintf("HQ's %s key is not provisioned", client), Command: command("--provision", client)}, true
	case errors.Is(err, errUnloadable):
		return Answer{Refused: fmt.Sprintf("this host's TPM no longer loads HQ's %s key", client), Command: command("--renew", client)}, true
	case errors.Is(err, errBroken):
		return Answer{Refused: fmt.Sprintf("HQ's %s key is not one this host's TPM made to stay in it and only sign", client), Command: command("--renew", client)}, true
	case errors.Is(err, errUnopened):
		return Answer{Refused: "this host's TPM could not be opened", Command: journalOf(client)}, true
	}
	return Answer{}, false
}

// journalOf is the host command that shows why client's signer refused.
func journalOf(client Client) string {
	return "journalctl -u 'severino-hq-sign-" + string(client) + "@*'"
}

// command is the host command that runs verb for client, as root runs it:
// the command gives root up for the client's account itself.
func command(verb string, client Client) string {
	return "sudo " + host.HostProgram + " sign " + verb + " " + string(client)
}

// provisioned is --provision's and --renew's whole run, refused where the
// host names no signer: as root, the files that held client's key before the
// TPM are retired, each key's id said on out; then root is given up for the
// account that owns the key's directory, and the key made as it.
func (s *Signer) provisioned(client Client, replace bool, out io.Writer) (Answer, error) {
	if s.Config == nil {
		return Answer{}, fmt.Errorf("%s names no signer: add one, and install again, before a key is made for it", host.ConfigFile)
	}
	if err := s.retire(client, out); err != nil {
		return Answer{}, err
	}
	if err := s.Become(s.dir(client)); err != nil {
		return Answer{}, err
	}
	return s.Provision(client, replace)
}

// Provision makes client's key when it has none, or a new one in its place
// when replace is set, and answers its registration. It is the only way a
// key is made, reached through provisioned.
func (s *Signer) Provision(client Client, replace bool) (Answer, error) {
	path := s.path(client)
	k, err := readKey(path)
	if shut := new(unreachable); errors.As(err, &shut) {
		return Answer{}, refused(client, err)
	}
	tpm, opened := s.Open()
	if opened != nil {
		return Answer{}, fmt.Errorf("the TPM could not be opened: %w", opened)
	}
	defer tpm.Close()
	if replace || errors.Is(err, errNotProvisioned) {
		k, err = s.made(tpm, path, replace)
	}
	var answer Answer
	if err == nil {
		answer, err = s.registrationOf(tpm, client, k)
	}
	if err == nil || replace {
		return answer, err
	}
	return Answer{}, refused(client, err)
}

// refused is err as an operator at the host reads it: a known refusal's
// sentence and the command that fixes it, else err itself, which says more
// than any journal of a run in a terminal.
func refused(client Client, err error) error {
	if refused, ok := known(client, err); ok {
		return fmt.Errorf("%s: run `%s`", refused.Refused, refused.Command)
	}
	return err
}

// made is a new key in tpm, stored at path.
func (s *Signer) made(tpm transport.TPM, path string, replace bool) (key, error) {
	chosen, err := strongest(tpm)
	if err != nil {
		return key{}, err
	}
	k, err := create(tpm, chosen)
	if err != nil {
		return key{}, err
	}
	return k, store(path, k, replace)
}

// registrationOf is what an operator registers for client at Pocket ID, once
// the TPM has loaded its key, so a key it no longer loads is never offered.
func (s *Signer) registrationOf(tpm transport.TPM, client Client, k key) (Answer, error) {
	_, flush, err := k.loaded(tpm)
	if err != nil {
		return Answer{}, err
	}
	flush()
	public, err := k.jwk()
	if err != nil {
		return Answer{}, err
	}
	encoded, err := public.MarshalJSON()
	if err != nil {
		return Answer{}, err
	}
	issuer, subject, audience := s.claims(client)
	return Answer{Issuer: issuer, Subject: subject, Audience: audience, Key: encoded, HeldBy: heldBy(tpm)}, nil
}

// dir is client's key directory, which its signer's account owns.
func (s *Signer) dir(client Client) string {
	return filepath.Join(s.Keys, string(client))
}

func (s *Signer) path(client Client) string {
	return filepath.Join(s.dir(client), string(client)+".tpm")
}

// claims are the issuer, subject and audience of client's assertions.
func (s *Signer) claims(client Client) (issuer, subject, audience string) {
	subject = s.Config.SignIn
	if client == Manager {
		subject = s.Config.Manager
	}
	return s.Config.Origin, subject, s.Config.Issuer
}

// mint is one assertion of client, signed in the TPM.
func (s *Signer) mint(tpm transport.TPM, k key, public jose.JSONWebKey, client Client, record *served) (string, error) {
	signer, err := jose.NewSigner(
		jose.SigningKey{Algorithm: jose.SignatureAlgorithm(public.Algorithm), Key: opaque{tpm: tpm, key: k, public: public}},
		(&jose.SignerOptions{}).WithType("JWT").WithHeader("kid", public.KeyID),
	)
	if err != nil {
		return "", err
	}
	issuer, subject, audience := s.claims(client)
	now := s.Now()
	record.jti, record.expires = rand.Text(), now.Add(runtime.AssertionLifetime)
	return jwt.Signed(signer).Claims(jwt.Claims{
		Issuer:   issuer,
		Subject:  subject,
		Audience: jwt.Audience{audience},
		IssuedAt: jwt.NewNumericDate(now),
		Expiry:   jwt.NewNumericDate(record.expires),
		ID:       record.jti,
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

// purposes say what each client's key signs in, for an operator registering it.
var purposes = map[Client]string{SignIn: "browser sign-in", Manager: "manager"}

// printRegistration is the registration as an operator reads it on the host,
// in the words of Pocket ID's federated credential form.
func printRegistration(out io.Writer, client Client, answer Answer) {
	fmt.Fprintf(out, "HQ's %s key (%s) is held by %s.\n", purposes[client], client, answer.HeldBy)
	fmt.Fprintf(out, "At Pocket ID, add a federated credential to client %s with Replay protection on:\n", answer.Subject)
	fmt.Fprintf(out, "  Issuer:     %s\n  Subject:    %s\n  Audience:   %s\n  Public key: %s\n",
		answer.Issuer, answer.Subject, answer.Audience, answer.Key)
}

func write(out io.Writer, answer Answer) {
	encoder := json.NewEncoder(out)
	encoder.SetEscapeHTML(false)
	_ = encoder.Encode(answer)
}
