package sign

import (
	"bytes"
	"crypto/ecdsa"
	"crypto/sha256"
	"crypto/sha512"
	"encoding/base64"
	"encoding/json"
	"errors"
	"log/slog"
	"math/big"
	"net"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	jose "github.com/go-jose/go-jose/v4"
	"github.com/go-jose/go-jose/v4/jwt"
	"github.com/google/go-tpm-tools/simulator"
	"github.com/google/go-tpm/tpm2"
	"github.com/google/go-tpm/tpm2/transport"
	"golang.org/x/sys/unix"

	"github.com/joeseverino/severino-hq/controller/host"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

var config = &host.SignerConfig{
	Origin: "https://hq.example.com", Issuer: "https://id.example.com",
	SignIn: "example-sign-in", Manager: "example-manager",
}

// kept is the one simulated TPM a test's requests reach, each request
// opening and closing it as `hq-host sign` opens and closes the device.
type kept struct{ transport.TPM }

func (kept) Close() error { return nil }

// tpm is a simulated TPM (Microsoft's reference implementation, through
// go-tpm-tools), and a signer whose keys it holds, whose journal is journal.
func tpm(t *testing.T) (*simulator.Simulator, *Signer, *bytes.Buffer) {
	t.Helper()
	sim, err := simulator.Get()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { sim.Close() })
	device := kept{transport.FromReadWriter(sim)}
	journal := new(bytes.Buffer)
	return sim, &Signer{
		Config: config, Keys: t.TempDir(), Now: time.Now,
		Open:   func() (transport.TPMCloser, error) { return device, nil },
		Log:    slog.New(slog.NewTextHandler(journal, nil)),
		Caller: os.Getuid(),
		Become: func(string) error { return nil },
	}, journal
}

// provisioned is client's registration once --provision has made its key.
func provisioned(t *testing.T, signer *Signer, client Client) Answer {
	t.Helper()
	registered, err := signer.Provision(client, false)
	if err != nil {
		t.Fatal(err)
	}
	return registered
}

// connected is the accepted end of a Unix socket connection, as systemd
// hands it to a service on its standard input, and the caller's end.
func connected(t *testing.T) (stdin *os.File, caller net.Conn) {
	t.Helper()
	// Short, since a socket path is bounded at about a hundred bytes.
	dir, err := os.MkdirTemp("/tmp", "sign")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	path := filepath.Join(dir, host.SignSocketName)
	listener, err := new(net.ListenConfig).Listen(t.Context(), "unix", path)
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	caller, err = new(net.Dialer).DialContext(t.Context(), "unix", path)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { caller.Close() })
	accepted, err := listener.Accept()
	if err != nil {
		t.Fatal(err)
	}
	defer accepted.Close()
	file, err := accepted.(*net.UnixConn).File()
	if err != nil {
		t.Fatal(err)
	}
	defer file.Close()
	fd, err := unix.Dup(int(file.Fd()))
	if err != nil {
		t.Fatal(err)
	}
	stdin = os.NewFile(uintptr(fd), "stdin")
	t.Cleanup(func() { stdin.Close() })
	return stdin, caller
}

// ask is the signer's answer to request on client's socket, from a caller
// of this test's own account, which stands for the containers'.
func ask(t *testing.T, signer *Signer, client Client, request string) Answer {
	t.Helper()
	stdin, caller := connected(t)
	if _, err := caller.Write([]byte(request + "\n")); err != nil {
		t.Fatal(err)
	}
	var out, errs bytes.Buffer
	if code := Main([]string{"--serve", string(client)}, stdin, &out, &errs, signer); code != 0 {
		t.Fatalf("exit %d: %s", code, errs.String())
	}
	var answer Answer
	if err := json.Unmarshal(out.Bytes(), &answer); err != nil {
		t.Fatal(err)
	}
	return answer
}

// verified is the assertion's claims, checked against the key registered.
func verified(t *testing.T, assertion string, registered Answer) jwt.Claims {
	t.Helper()
	var public jose.JSONWebKey
	if err := public.UnmarshalJSON(registered.Key); err != nil {
		t.Fatal(err)
	}
	token, err := jwt.ParseSigned(assertion, []jose.SignatureAlgorithm{jose.SignatureAlgorithm(public.Algorithm)})
	if err != nil {
		t.Fatal(err)
	}
	if token.Headers[0].KeyID != public.KeyID {
		t.Errorf("the assertion names key %q, the registered key is %q", token.Headers[0].KeyID, public.KeyID)
	}
	var claims jwt.Claims
	if err := token.Claims(public.Key, &claims); err != nil {
		t.Fatalf("the registered key does not verify the assertion: %v", err)
	}
	if err := claims.Validate(jwt.Expected{
		Issuer: registered.Issuer, Subject: registered.Subject, AnyAudience: jwt.Audience{registered.Audience}, Time: time.Now(),
	}); err != nil {
		t.Error(err)
	}
	if claims.Expiry.Time().Sub(claims.IssuedAt.Time()) != runtime.AssertionLifetime || claims.ID == "" {
		t.Errorf("the assertion stands from %v to %v with jti %q", claims.IssuedAt, claims.Expiry, claims.ID)
	}
	return claims
}

// thumbprint is RFC 7638's for an EC key, computed here from its members in
// the order section 3.2 fixes, apart from go-jose's own.
func thumbprint(t *testing.T, key json.RawMessage) string {
	t.Helper()
	var members struct{ Crv, X, Y string }
	if err := json.Unmarshal(key, &members); err != nil {
		t.Fatal(err)
	}
	canonical := `{"crv":"` + members.Crv + `","kty":"EC","x":"` + members.X + `","y":"` + members.Y + `"}`
	sum := sha256.Sum256([]byte(canonical))
	return base64.RawURLEncoding.EncodeToString(sum[:])
}

func TestEachClientGetsAssertionsSignedInTheTPMByItsOwnProvisionedKey(t *testing.T) {
	_, signer, journal := tpm(t)

	kids := map[string]bool{}
	for client, subject := range map[Client]string{SignIn: config.SignIn, Manager: config.Manager} {
		made := provisioned(t, signer, client)
		registered := ask(t, signer, client, Registration)
		if registered.Refused != "" || string(registered.Key) != string(made.Key) {
			t.Fatalf("%s registers %+v, provisioned %+v", client, registered, made)
		}
		if registered.Issuer != config.Origin || registered.Subject != subject || registered.Audience != config.Issuer {
			t.Errorf("%s registers %+v", client, registered)
		}
		if !strings.HasPrefix(registered.HeldBy, "TPM 2.0") {
			t.Errorf("%s's key is held by %q", client, registered.HeldBy)
		}
		var jwk map[string]string
		if err := json.Unmarshal(registered.Key, &jwk); err != nil {
			t.Fatal(err)
		}
		if jwk["kty"] != "EC" || jwk["use"] != "sig" || jwk["d"] != "" || jwk["kid"] != thumbprint(t, registered.Key) {
			t.Errorf("%s's public key is %v, its thumbprint %s", client, jwk, thumbprint(t, registered.Key))
		}
		kids[jwk["kid"]] = true

		first := ask(t, signer, client, Assertion)
		second := ask(t, signer, client, Assertion)
		if first.Refused != "" || second.Refused != "" {
			t.Fatal(first.Refused, second.Refused)
		}
		claims := verified(t, first.Assertion, registered)
		if claims.ID == verified(t, second.Assertion, registered).ID {
			t.Errorf("%s's assertions share a jti", client)
		}
		// One line an answer, naming what was signed and never the assertion.
		if strings.Contains(journal.String(), first.Assertion) || !strings.Contains(journal.String(), "jti="+claims.ID) ||
			!strings.Contains(journal.String(), "kid="+jwk["kid"]) {
			t.Errorf("the journal reads %s", journal)
		}
	}
	if len(kids) != 2 {
		t.Error("the sign-in and the manager share a key")
	}
	if lines := strings.Count(journal.String(), "\n"); lines != 6 {
		t.Errorf("six answers wrote %d journal lines", lines)
	}
	again := provisioned(t, signer, SignIn)
	if kid := thumbprint(t, again.Key); !kids[kid] {
		t.Error("provisioning a client again replaced its key")
	}
}

// The production TPM lists NIST P-256, NIST P-384 and BN P-256, with digests
// up to SHA-384: the choice is P-384 and ES384, and the simulator signs with
// it in JWS's fixed width, a short r or s padded to the curve's 48 bytes.
func TestTheProductionTPMsListChoosesES384AndItsSignaturesArePadded(t *testing.T) {
	chosen, err := choose(
		[]tpm2.TPMECCCurve{tpm2.TPMECCNistP256, tpm2.TPMECCNistP384, tpm2.TPMECCBNP256},
		[]tpm2.TPMAlgID{tpm2.TPMAlgRSA, tpm2.TPMAlgSHA1, tpm2.TPMAlgSHA256, tpm2.TPMAlgSHA384, tpm2.TPMAlgECC, tpm2.TPMAlgECDSA},
	)
	if err != nil || chosen.alg != jose.ES384 {
		t.Fatalf("the production TPM's list chooses %v, %v", chosen.alg, err)
	}
	sim, _, _ := tpm(t)
	device := transport.FromReadWriter(sim)
	k, err := create(device, chosen)
	if err != nil {
		t.Fatal(err)
	}
	_, public, err := k.suite()
	if err != nil {
		t.Fatal(err)
	}
	handle, flush, err := k.loaded(device)
	if err != nil {
		t.Fatal(err)
	}
	defer flush()
	digest := sha512.Sum384([]byte("example"))
	// One value in 128 has a leading zero byte in r or s.
	for range 4096 {
		signature, err := signWith(device, handle, chosen, 48, digest[:])
		if err != nil {
			t.Fatal(err)
		}
		if len(signature) != 96 {
			t.Fatalf("a P-384 signature is %d bytes", len(signature))
		}
		r, s := new(big.Int).SetBytes(signature[:48]), new(big.Int).SetBytes(signature[48:])
		if !ecdsa.Verify(public, digest[:], r, s) {
			t.Fatal("the TPM's signature does not verify")
		}
		if signature[0] == 0 || signature[48] == 0 {
			return
		}
	}
	t.Error("no signature with a short r or s came in 4096")
}

// The key's public area, read back from the TPM, is fixed to it and its
// parent, made inside it, and signs only; a key the TPM made without those
// is refused for every use, registration among them.
func TestOnlyAKeyMadeToStayInTheTPMAndOnlySignIsUsed(t *testing.T) {
	sim, signer, _ := tpm(t)
	device := transport.FromReadWriter(sim)
	made := provisioned(t, signer, SignIn)
	if made.Refused != "" {
		t.Fatal(made.Refused)
	}

	s, err := strongest(device)
	if err != nil {
		t.Fatal(err)
	}
	for name, weaken := range weakened(s) {
		storeWeakened(t, device, signer, SignIn, s, weaken, name)
		if answer := ask(t, signer, SignIn, Registration); answer.Key != nil || answer.Command != command("--renew", SignIn) {
			t.Errorf("a key made with %s is answered %+v", name, answer)
		}
		if answer := ask(t, signer, SignIn, Assertion); answer.Assertion != "" {
			t.Errorf("a key made with %s signed", name)
		}
	}

	// An ECC key the TPM makes is always generated inside it; one without
	// SensitiveDataOrigin could only be imported, which promised refuses.
	outside := template(s)
	outside.ObjectAttributes.SensitiveDataOrigin = false
	parent, flush, err := srk(device)
	if err != nil {
		t.Fatal(err)
	}
	defer flush()
	if _, err := (tpm2.Create{ParentHandle: parent, InPublic: tpm2.New2B(outside)}).Execute(device); !errors.Is(err, tpm2.TPMRCAttributes) {
		t.Errorf("the TPM made a key whose private part came from outside: %v", err)
	}
	if err := promised(tpm2.New2B(outside)); !errors.Is(err, errBroken) {
		t.Errorf("a key made outside the TPM is taken: %v", err)
	}
}

// Only --provision makes a key: a request for a client with none is told the
// command, and makes nothing.
func TestARequestNeverMakesAKey(t *testing.T) {
	_, signer, _ := tpm(t)

	for _, request := range []string{Assertion, Registration} {
		answer := ask(t, signer, Manager, request)
		if answer.Assertion != "" || answer.Command != command("--provision", Manager) {
			t.Errorf("%s with no key is answered %+v", request, answer)
		}
	}
	if answer := ask(t, signer, SignIn, `assertion {"sub":"example-manager","exp":4102444800}`); answer.Refused == "" {
		t.Errorf("a request with claims of its own is answered %+v", answer)
	}
	if entries, _ := os.ReadDir(signer.Keys); len(entries) != 0 {
		t.Errorf("a request made a key: %v", entries)
	}
}

// A request from any account but the containers', root's among them, is
// refused before it is read; the containers' is answered (ask).
func TestAnotherAccountsRequestIsRefused(t *testing.T) {
	_, signer, journal := tpm(t)
	provisioned(t, signer, SignIn)
	if answer := ask(t, signer, SignIn, Assertion); answer.Assertion == "" {
		t.Fatalf("the containers' account is refused: %+v", answer)
	}
	journal.Reset()
	signer.Caller = os.Getuid() + 1
	stdin, caller := connected(t)
	if _, err := caller.Write([]byte(Assertion + "\n")); err != nil {
		t.Fatal(err)
	}
	var out, errs bytes.Buffer
	if code := Main([]string{"--serve", string(SignIn)}, stdin, &out, &errs, signer); code != 0 {
		t.Fatalf("exit %d: %s", code, errs.String())
	}
	var answer Answer
	if err := json.Unmarshal(out.Bytes(), &answer); err != nil {
		t.Fatal(err)
	}
	if answer.Assertion != "" || !strings.Contains(answer.Refused, "account") {
		t.Errorf("another account is answered %+v", answer)
	}
	if lines := strings.Split(strings.TrimSpace(journal.String()), "\n"); len(lines) != 1 || !strings.Contains(lines[0], "outcome=refused") {
		t.Errorf("a refused peer is journaled as %q", journal.String())
	}
}

// --provision and --renew give root up for the account that owns the
// client's key directory before they reach the TPM or a key, so a key is
// never made or replaced as root: a step that cannot give it up makes none.
func TestAKeyIsMadeOnlyAsItsSignersAccount(t *testing.T) {
	_, signer, _ := tpm(t)
	var became []string
	signer.Become = func(dir string) error {
		became = append(became, dir)
		return errors.New("example: the directory is root's")
	}
	for _, verb := range []string{"--provision", "--renew"} {
		var out, errs bytes.Buffer
		if code := Main([]string{verb, string(Manager)}, nil, &out, &errs, signer); code != 1 || !strings.Contains(errs.String(), "root's") {
			t.Errorf("%s that could not give up root exits %d: %s", verb, code, errs.String())
		}
	}
	if !slices.Equal(became, []string{signer.dir(Manager), signer.dir(Manager)}) {
		t.Errorf("gave root up for %v, not the manager's key directory", became)
	}
	if entries, _ := os.ReadDir(signer.Keys); len(entries) != 0 {
		t.Errorf("a key was made as root: %v", entries)
	}

	// The account is the directory's owner, never root.
	if _, _, _, err := ownerOf("/"); err == nil {
		t.Error("a directory root owns names an account to become")
	}
	if os.Getuid() != 0 {
		uid, gid, groups, err := ownerOf(t.TempDir())
		if err != nil || uid != os.Getuid() || gid != os.Getgid() || !slices.Contains(groups, gid) {
			t.Errorf("the owner of a directory of this account's is %d:%d %v (%v)", uid, gid, groups, err)
		}
		if err := Become(t.TempDir()); err == nil || !strings.Contains(err.Error(), "sudo") {
			t.Errorf("an account that is not root gives up root: %v", err)
		}
	}
}

// A cleared TPM no longer loads the key: registration and assertions alike
// say to renew it and keep its file, and --renew makes one that loads. Any
// other trouble is the TPM's at the moment, and never offers renewal.
func TestOnlyAKeyTheTPMRefusesAsNotItsOwnIsOfferedRenewal(t *testing.T) {
	sim, signer, journal := tpm(t)
	old := provisioned(t, signer, SignIn)
	path := signer.path(SignIn)
	before, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}

	// A file the TPM does not get as far as unwrapping is its trouble.
	short, err := parse(before)
	if err != nil {
		t.Fatal(err)
	}
	short.private.Buffer = short.private.Buffer[:8]
	if err := store(path, short, true); err != nil {
		t.Fatal(err)
	}
	// The page is told one fixed sentence and where to read why; what the
	// TPM said is the journal's alone.
	journal.Reset()
	answer := ask(t, signer, SignIn, Assertion)
	if answer.Refused == "" || answer.Command != journalOf(SignIn) || strings.Contains(answer.Refused, "TPM_RC") {
		t.Errorf("a key the TPM could not read is answered %+v", answer)
	}
	if !strings.Contains(journal.String(), "TPM_RC") {
		t.Errorf("the journal does not say what the TPM answered: %s", journal)
	}
	if err := os.WriteFile(path, before, 0o600); err != nil {
		t.Fatal(err)
	}

	// A cleared TPM: new seeds, so the owner hierarchy derives another SRK.
	if err := sim.ManufactureReset(); err != nil {
		t.Fatal(err)
	}
	for _, request := range []string{Assertion, Registration} {
		if answer := ask(t, signer, SignIn, request); answer.Key != nil || answer.Assertion != "" || answer.Command != command("--renew", SignIn) {
			t.Errorf("%s with a key the TPM no longer loads is answered %+v", request, answer)
		}
	}
	if _, err := signer.Provision(SignIn, false); err == nil || !strings.Contains(err.Error(), command("--renew", SignIn)) {
		t.Errorf("provisioning over a key the TPM no longer loads: %v", err)
	}
	if after, _ := os.ReadFile(path); !bytes.Equal(after, before) {
		t.Error("the key file was replaced without the operator asking")
	}

	renewed, err := signer.Provision(SignIn, true)
	if err != nil {
		t.Fatal(err)
	}
	if thumbprint(t, renewed.Key) == thumbprint(t, old.Key) {
		t.Error("renewing kept the old key")
	}
	verified(t, ask(t, signer, SignIn, Assertion).Assertion, renewed)
}

// weakened are the templates the TPM still makes a key of, each lacking one
// promise template makes.
func weakened(s suite) map[string]func(*tpm2.TPMTPublic) {
	return map[string]func(*tpm2.TPMTPublic){
		// The TPM keeps a child of a parent fixed to it fixed too, unless the
		// child may leave its parent.
		"FixedTPM and FixedParent": func(p *tpm2.TPMTPublic) {
			p.ObjectAttributes.FixedTPM, p.ObjectAttributes.FixedParent = false, false
		},
		// The TPM makes a key that signs and decrypts only with no scheme
		// fixed.
		"Decrypt": func(p *tpm2.TPMTPublic) {
			p.ObjectAttributes.Decrypt = true
			p.Parameters = tpm2.NewTPMUPublicParms(tpm2.TPMAlgECC, &tpm2.TPMSECCParms{
				Scheme: tpm2.TPMTECCScheme{Scheme: tpm2.TPMAlgNull}, CurveID: s.curve,
			})
		},
		// A signing key with no scheme fixed signs whatever scheme a caller
		// names.
		"no scheme": func(p *tpm2.TPMTPublic) {
			p.Parameters = tpm2.NewTPMUPublicParms(tpm2.TPMAlgECC, &tpm2.TPMSECCParms{
				Scheme: tpm2.TPMTECCScheme{Scheme: tpm2.TPMAlgNull}, CurveID: s.curve,
			})
		},
		// ECDSA over a digest other than the one its curve's JOSE algorithm
		// names.
		"another digest": func(p *tpm2.TPMTPublic) {
			other := tpm2.TPMAlgSHA256
			if s.hash == other {
				other = tpm2.TPMAlgSHA384
			}
			p.Parameters = tpm2.NewTPMUPublicParms(tpm2.TPMAlgECC, &tpm2.TPMSECCParms{
				Scheme: tpm2.TPMTECCScheme{
					Scheme:  tpm2.TPMAlgECDSA,
					Details: tpm2.NewTPMUAsymScheme(tpm2.TPMAlgECDSA, &tpm2.TPMSSigSchemeECDSA{HashAlg: other}),
				},
				CurveID: s.curve,
			})
		},
	}
}

// storeWeakened stores, as client's key, one the TPM made of template s
// weakened by weaken.
func storeWeakened(t *testing.T, device transport.TPM, signer *Signer, client Client, s suite, weaken func(*tpm2.TPMTPublic), name string) {
	t.Helper()
	weak := template(s)
	weaken(&weak)
	parent, flush, err := srk(device)
	if err != nil {
		t.Fatal(err)
	}
	made, err := tpm2.Create{ParentHandle: parent, InPublic: tpm2.New2B(weak)}.Execute(device)
	flush()
	if err != nil {
		t.Fatalf("with %s the TPM made no key: %v", name, err)
	}
	if err := store(signer.path(client), key{public: made.OutPublic, private: made.OutPrivate}, true); err != nil {
		t.Fatal(err)
	}
}

// The probe proves the TPM signs and loads a client's provisioned key,
// journals each step, and makes and changes nothing; a key the TPM made
// without its promises fails that client's alone, naming the command that
// replaces it.
func TestTheProbeProvesTheTPMAndEachKeyWithoutChangingAnything(t *testing.T) {
	sim, signer, journal := tpm(t)
	device := transport.FromReadWriter(sim)
	probe := func(client Client) (int, string) {
		var out, errs bytes.Buffer
		journal.Reset()
		code := Main([]string{"--probe", string(client)}, nil, &out, &errs, signer)
		return code, errs.String()
	}

	for _, client := range Clients {
		if code, errs := probe(client); code != 0 {
			t.Fatalf("a TPM with no %s key provisioned fails its probe (%d): %s", client, code, errs)
		}
		for _, line := range []string{
			"step=\"derive the storage root key\" client=" + string(client) + " outcome=ok",
			"step=\"sign with a key that is never stored\" client=" + string(client) + " outcome=ok",
			"step=\"load the key\" client=" + string(client) + " outcome=\"not provisioned\"",
		} {
			if !strings.Contains(journal.String(), line) {
				t.Errorf("the journal lacks %s:\n%s", line, journal)
			}
		}
	}
	if entries, _ := os.ReadDir(signer.Keys); len(entries) != 0 {
		t.Errorf("the probe stored a key: %v", entries)
	}

	provisioned(t, signer, SignIn)
	provisioned(t, signer, Manager)
	before, err := os.ReadFile(signer.path(SignIn))
	if err != nil {
		t.Fatal(err)
	}
	for _, client := range Clients {
		if code, errs := probe(client); code != 0 || strings.Contains(journal.String(), "failed") ||
			!strings.Contains(journal.String(), "step=\"load the key\" client="+string(client)+" outcome=ok") {
			t.Fatalf("a TPM with both keys fails %s's probe (%d): %s\n%s", client, code, errs, journal)
		}
	}
	if after, _ := os.ReadFile(signer.path(SignIn)); !bytes.Equal(before, after) {
		t.Error("the probe changed a key")
	}

	s, err := strongest(device)
	if err != nil {
		t.Fatal(err)
	}
	for name, weaken := range weakened(s) {
		storeWeakened(t, device, signer, Manager, s, weaken, name)
		code, errs := probe(Manager)
		if code != 1 || !strings.Contains(errs, errBroken.Error()) || !strings.Contains(errs, command("--renew", Manager)) {
			t.Errorf("a key made with %s probes %d: %s", name, code, errs)
		}
		if code, errs := probe(SignIn); code != 0 {
			t.Errorf("a weakened manager key fails the sign-in key's probe (%d): %s", code, errs)
		}
	}

	if err := sim.ManufactureReset(); err != nil {
		t.Fatal(err)
	}
	if code, errs := probe(SignIn); code != 1 || !strings.Contains(errs, "TPM_RC_") || !strings.Contains(errs, command("--renew", SignIn)) {
		t.Errorf("a cleared TPM probes %d: %s", code, errs)
	}
}
