package sign

import (
	"bytes"
	"crypto"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/mldsa"
	"crypto/rand"
	"crypto/sha256"
	"crypto/sha512"
	"crypto/x509"
	"encoding/base64"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"io/fs"
	"log/slog"
	"math/big"
	"net"
	"os"
	"os/user"
	"path/filepath"
	"slices"
	"strconv"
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
	signer := &Signer{
		Config: config, Keys: t.TempDir(), Now: time.Now,
		Device: os.DevNull,
		Open:   func() (transport.TPMCloser, error) { return device, nil },
		Notify: func(string) error { return nil },
		Log:    slog.New(slog.NewTextHandler(journal, nil)),
		Caller: os.Getuid(),
		Become: func(string) error { return nil },
		Former: func(Client) ([]string, error) { return nil, nil },
	}
	// Each client's directory, as the install's tmpfiles rule makes it.
	for _, client := range Clients {
		if err := os.Mkdir(signer.dir(client), 0o700); err != nil {
			t.Fatal(err)
		}
	}
	return sim, signer, journal
}

// stored is every key file under signer's directories.
func stored(t *testing.T, signer *Signer) []string {
	t.Helper()
	files, err := filepath.Glob(filepath.Join(signer.Keys, "*", "*"))
	if err != nil {
		t.Fatal(err)
	}
	return files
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
	if entries := stored(t, signer); len(entries) != 0 {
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

// --provision removes, as root before it gives root up, each file that held
// the client's key before the TPM, and names the key each held as the
// identity provider registered it, so the operator removes it there; a host
// that names no signer makes no key and keeps its files.
func TestProvisioningRetiresTheKeyFilesItReplaces(t *testing.T) {
	_, signer, _ := tpm(t)
	dir := t.TempDir()
	web, controller := filepath.Join(dir, "sign-in-key.pem"), filepath.Join(dir, "manager.seed")
	ec, err := ecdsa.GenerateKey(elliptic.P521(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	der, err := x509.MarshalPKCS8PrivateKey(ec)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(web, pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: der}), 0o600); err != nil {
		t.Fatal(err)
	}
	seeded, err := mldsa.GenerateKey(mldsa.MLDSA65())
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(controller, seeded.Bytes(), 0o600); err != nil {
		t.Fatal(err)
	}
	var steps []string
	signer.Former = func(client Client) ([]string, error) {
		steps = append(steps, "former "+string(client))
		return map[Client][]string{SignIn: {web}, Manager: {controller}}[client], nil
	}
	signer.Become = func(dir string) error {
		steps = append(steps, "become "+filepath.Base(dir))
		return nil
	}
	// The kid as HQ's web names its key: RFC 7638's members of the JWK,
	// in order, hashed.
	width := (ec.Curve.Params().BitSize + 7) / 8
	members := fmt.Sprintf(`{"crv":"P-521","kty":"EC","x":%q,"y":%q}`,
		base64.RawURLEncoding.EncodeToString(ec.X.FillBytes(make([]byte, width))),
		base64.RawURLEncoding.EncodeToString(ec.Y.FillBytes(make([]byte, width))))
	digest := sha256.Sum256([]byte(members))
	webKid := base64.RawURLEncoding.EncodeToString(digest[:])
	thumbprint, err := (&jose.JSONWebKey{Key: seeded.PublicKey(), Algorithm: string(jose.MLDSA65)}).Thumbprint(crypto.SHA256)
	if err != nil {
		t.Fatal(err)
	}
	managerKid := base64.RawURLEncoding.EncodeToString(thumbprint)

	configured := signer.Config
	signer.Config = nil
	var out, errs bytes.Buffer
	if code := Main([]string{"--provision", string(SignIn)}, nil, &out, &errs, signer); code != 1 || !strings.Contains(errs.String(), "names no signer") || len(steps) != 0 {
		t.Errorf("a host that names no signer provisions %d, %v: %s", code, steps, errs.String())
	}
	if _, err := os.Stat(web); err != nil {
		t.Errorf("a host that names no signer lost its key file: %v", err)
	}
	signer.Config = configured

	for client, retired := range map[Client]struct{ path, kid string }{SignIn: {web, webKid}, Manager: {controller, managerKid}} {
		steps = nil
		out.Reset()
		errs.Reset()
		if code := Main([]string{"--provision", string(client)}, nil, &out, &errs, signer); code != 0 {
			t.Fatalf("%s provisions %d: %s", client, code, errs.String())
		}
		if !slices.Equal(steps, []string{"former " + string(client), "become " + string(client)}) {
			t.Errorf("%s's provisioning ran %v", client, steps)
		}
		if _, err := os.Stat(retired.path); !errors.Is(err, fs.ErrNotExist) {
			t.Errorf("%s's former key file is still there: %v", client, err)
		}
		if said := "Removed " + retired.path + ", which held the key " + retired.kid + ": remove that key from HQ's " + string(client) + " client"; !strings.Contains(out.String(), said) {
			t.Errorf("%s's provisioning lacks %q:\n%s", client, said, out.String())
		}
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
	if entries := stored(t, signer); len(entries) != 0 {
		t.Errorf("a key was made as root: %v", entries)
	}

	// The account is the directory's owner, never root, and in the group
	// that opens the TPM, else the command that makes it so is named.
	primary, err := user.LookupGroupId(strconv.Itoa(os.Getgid()))
	if err != nil {
		t.Fatal(err)
	}
	if _, _, _, err := ownerOf("/", primary.Name); err == nil {
		t.Error("a directory root owns names an account to become")
	}
	if os.Getuid() != 0 {
		uid, gid, groups, err := ownerOf(t.TempDir(), primary.Name)
		if err != nil || uid != os.Getuid() || gid != os.Getgid() || !slices.Contains(groups, gid) {
			t.Errorf("the owner of a directory of this account's is %d:%d %v (%v)", uid, gid, groups, err)
		}
		others, err := user.LookupGroupId("0")
		if err != nil {
			t.Fatal(err)
		}
		if _, _, _, err := ownerOf(t.TempDir(), others.Name); err == nil || !strings.Contains(err.Error(), "is not in "+others.Name) || !strings.Contains(err.Error(), install) {
			t.Errorf("an account outside the TPM's group is become: %v", err)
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
// journals each step, makes and changes nothing, and says it in the one line
// its unit keeps; a key not yet made, one another account could read, or one
// the TPM made without its promises fails that client's alone, naming the
// command that makes it right.
func TestTheProbeProvesTheTPMAndEachKeyWithoutChangingAnything(t *testing.T) {
	sim, signer, journal := tpm(t)
	device := transport.FromReadWriter(sim)
	var status string
	signer.Notify = func(state string) error { status = state; return nil }
	probe := func(client Client) (int, string) {
		var out, errs bytes.Buffer
		journal.Reset()
		status = ""
		code := Main([]string{"--probe", string(client)}, nil, &out, &errs, signer)
		if said := strings.TrimSpace(out.String() + strings.TrimPrefix(errs.String(), "hq-host sign: ")); status != "STATUS="+said && said != "" {
			t.Errorf("the probe said %q and its unit keeps %q", said, status)
		}
		return code, out.String() + errs.String()
	}

	for _, client := range Clients {
		code, said := probe(client)
		if code != host.SignProbeUnprovisioned || !strings.Contains(said, "not provisioned") || !strings.Contains(said, command("--provision", client)) {
			t.Fatalf("a signer with no %s key probes %d: %s", client, code, said)
		}
		for _, line := range []string{
			"step=\"derive the storage root key\" client=" + string(client) + " outcome=ok",
			"step=\"sign with a key that is never stored\" client=" + string(client) + " outcome=ok",
			"step=\"load the key\" client=" + string(client) + " outcome=failed",
		} {
			if !strings.Contains(journal.String(), line) {
				t.Errorf("the journal lacks %s:\n%s", line, journal)
			}
		}
	}
	if entries := stored(t, signer); len(entries) != 0 {
		t.Errorf("the probe stored a key: %v", entries)
	}

	provisioned(t, signer, SignIn)
	provisioned(t, signer, Manager)
	before, err := os.ReadFile(signer.path(SignIn))
	if err != nil {
		t.Fatal(err)
	}
	for _, client := range Clients {
		if code, said := probe(client); code != 0 || strings.Contains(journal.String(), "failed") ||
			!strings.Contains(said, "loads HQ's "+string(client)+" key (kid ") {
			t.Fatalf("a TPM with both keys fails %s's probe (%d): %s\n%s", client, code, said, journal)
		}
	}
	if after, _ := os.ReadFile(signer.path(SignIn)); !bytes.Equal(before, after) {
		t.Error("the probe changed a key")
	}

	if err := os.Chmod(signer.path(SignIn), 0o640); err != nil {
		t.Fatal(err)
	}
	if code, said := probe(SignIn); code != 1 || !strings.Contains(said, errAsMade.Error()) || !strings.Contains(said, command("--renew", SignIn)) {
		t.Errorf("a key its group may read probes %d: %s", code, said)
	}
	if err := os.Chmod(signer.path(SignIn), 0o600); err != nil {
		t.Fatal(err)
	}

	s, err := strongest(device)
	if err != nil {
		t.Fatal(err)
	}
	for name, weaken := range weakened(s) {
		storeWeakened(t, device, signer, Manager, s, weaken, name)
		code, said := probe(Manager)
		if code != 1 || !strings.Contains(said, errBroken.Error()) || !strings.Contains(said, command("--renew", Manager)) {
			t.Errorf("a key made with %s probes %d: %s", name, code, said)
		}
		if code, said := probe(SignIn); code != 0 {
			t.Errorf("a weakened manager key fails the sign-in key's probe (%d): %s", code, said)
		}
	}

	if err := sim.ManufactureReset(); err != nil {
		t.Fatal(err)
	}
	if code, said := probe(SignIn); code != 1 || !strings.Contains(said, "TPM_RC_") || !strings.Contains(said, command("--renew", SignIn)) {
		t.Errorf("a cleared TPM probes %d: %s", code, said)
	}
}

// Where the host names no signer, a TPM is told its keys are in files, as
// a pass its unit counts a success, and no TPM is told nothing; where it
// names one, no TPM, or one the signer's account may not open, fails and
// says what makes it right.
func TestTheProbeTellsAHostWhereItsKeysAreAndWhyItsTPMIsOutOfReach(t *testing.T) {
	_, signer, _ := tpm(t)
	run := func() (int, string) {
		var out, errs bytes.Buffer
		code := Main([]string{"--probe", string(SignIn)}, nil, &out, &errs, signer)
		return code, out.String() + errs.String()
	}
	configured := signer.Config

	signer.Config = nil
	if code, said := run(); code != host.SignProbeInFile || !strings.Contains(said, "keeps HQ's web key in a file: add signer to "+host.ConfigFile) {
		t.Errorf("a TPM with its keys in files probes %d: %s", code, said)
	}
	signer.Device = filepath.Join(t.TempDir(), "tpmrm0")
	if code, said := run(); code != 0 || said != "" {
		t.Errorf("a host with no TPM and no signer probes %d: %s", code, said)
	}

	signer.Config = configured
	if code, said := run(); code != 1 || !strings.Contains(said, "names a signer, and this host has no TPM") {
		t.Errorf("a signer with no TPM probes %d: %s", code, said)
	}

	signer.Device = os.DevNull
	signer.Open = func() (transport.TPMCloser, error) {
		return nil, &fs.PathError{Op: "open", Path: signer.Device, Err: fs.ErrPermission}
	}
	if code, said := run(); code != 1 || !strings.Contains(said, "may not open "+os.DevNull) || !strings.Contains(said, "mode 0660") || !strings.Contains(said, "sudo "+host.HostProgram+" install") {
		t.Errorf("a TPM the signer's account may not open probes %d: %s", code, said)
	}
}

// A key directory its signer's account cannot enter, behind a directory that
// shuts the account out, is told as that, naming the directory and the
// install that makes it right, by a request, the probe and --provision
// alike, and never as the TPM's refusal.
func TestAKeyOutOfItsSignersReachIsToldAsThatWithTheInstall(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("root enters every directory")
	}
	_, signer, _ := tpm(t)
	provisioned(t, signer, SignIn)
	if err := os.Chmod(signer.Keys, 0o600); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.Chmod(signer.Keys, 0o700) })
	install := "sudo " + host.HostProgram + " install"
	told := func(said string) bool {
		return strings.Contains(said, signer.dir(SignIn)) && strings.Contains(said, install) && !strings.Contains(said, "TPM")
	}

	if answer := ask(t, signer, SignIn, Assertion); !told(answer.Refused + " " + answer.Command) {
		t.Errorf("a request is answered %+v", answer)
	}
	var out, errs bytes.Buffer
	if code := Main([]string{"--probe", string(SignIn)}, nil, &out, &errs, signer); code != 1 || !told(errs.String()) {
		t.Errorf("the probe exits %d: %s", code, errs.String())
	}
	if _, err := signer.Provision(SignIn, false); err == nil || !told(err.Error()) {
		t.Errorf("provisioning is refused with %v", err)
	}
}
