package sign

import (
	"bytes"
	"cmp"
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

	"github.com/joeseverino/severino-hq/controller/host"
	"github.com/joeseverino/severino-hq/controller/host/hosttest"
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
func provisioned(t *testing.T, signer *Signer, client Client) host.SignAnswer {
	t.Helper()
	registered, err := signer.Provision(client, false)
	if err != nil {
		t.Fatal(err)
	}
	return registered
}

// ask is the signer's answer to request on client's socket, from a caller
// of this test's own account, which stands for the containers'.
func ask(t *testing.T, signer *Signer, client Client, request string) host.SignAnswer {
	t.Helper()
	caller, stdin := hosttest.Connection(t)
	if _, err := caller.Write([]byte(request + "\n")); err != nil {
		t.Fatal(err)
	}
	var out, errs bytes.Buffer
	if code := Main("--serve", client, stdin, &out, &errs, signer); code != 0 {
		t.Fatalf("exit %d: %s", code, errs.String())
	}
	var answer host.SignAnswer
	if err := json.Unmarshal(out.Bytes(), &answer); err != nil {
		t.Fatal(err)
	}
	return answer
}

// verified is the assertion's claims, checked against the key registered.
func verified(t *testing.T, assertion string, registered host.SignAnswer) jwt.Claims {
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

// A request from any account but the containers', root's among them, is
// refused before it is read; the containers' is answered (ask), and one with
// claims of its own is no request.
func TestAnotherAccountsRequestIsRefused(t *testing.T) {
	_, signer, journal := tpm(t)
	provisioned(t, signer, SignIn)
	if answer := ask(t, signer, SignIn, `assertion {"sub":"example-manager","exp":4102444800}`); answer.Refused == "" {
		t.Errorf("a request with claims of its own is answered %+v", answer)
	}
	if answer := ask(t, signer, SignIn, Assertion); answer.Assertion == "" {
		t.Fatalf("the containers' account is refused: %+v", answer)
	}
	journal.Reset()
	signer.Caller = os.Getuid() + 1
	answer := ask(t, signer, SignIn, Assertion)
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
	if code, said := ran(signer, "--provision", SignIn); code != 1 || !strings.Contains(said, "names no signer") || len(steps) != 0 {
		t.Errorf("a host that names no signer provisions %d, %v: %s", code, steps, said)
	}
	if _, err := os.Stat(web); err != nil {
		t.Errorf("a host that names no signer lost its key file: %v", err)
	}
	signer.Config = configured

	for client, retired := range map[Client]struct{ path, kid string }{SignIn: {web, webKid}, Manager: {controller, managerKid}} {
		steps = nil
		code, out := ran(signer, "--provision", client)
		if code != 0 {
			t.Fatalf("%s provisions %d: %s", client, code, out)
		}
		if !slices.Equal(steps, []string{"former " + string(client), "become " + string(client)}) {
			t.Errorf("%s's provisioning ran %v", client, steps)
		}
		if _, err := os.Stat(retired.path); !errors.Is(err, fs.ErrNotExist) {
			t.Errorf("%s's former key file is still there: %v", client, err)
		}
		if said := "Removed " + retired.path + ", which held the key " + retired.kid + ": remove that key from HQ's " + string(client) + " client"; !strings.Contains(out, said) {
			t.Errorf("%s's provisioning lacks %q:\n%s", client, said, out)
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
		if code, said := ran(signer, verb, Manager); code != 1 || !strings.Contains(said, "root's") {
			t.Errorf("%s that could not give up root exits %d: %s", verb, code, said)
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

// ran is one run of `hq-host sign verb` for client: its exit, and what it
// printed on either output.
func ran(signer *Signer, verb string, client Client) (int, string) {
	var out, errs bytes.Buffer
	code := Main(verb, client, nil, &out, &errs, signer)
	return code, out.String() + errs.String()
}

// A TPM's key the signer does not hold as provisioning made it, or cannot
// reach, signs nothing and is offered to nobody, through every door the same:
// a request, a provisioning and the probe each name the one command that
// makes it right, none changes a file, and the other client's key is its own.
// The page is told a fixed sentence; what the TPM said is the journal's.
func TestAKeyThatIsNotAsItWasMadeIsUsedThroughNoDoor(t *testing.T) {
	spoil := func(weaken func(*tpm2.TPMTPublic, suite)) func(*testing.T, *simulator.Simulator, *Signer) {
		return func(t *testing.T, sim *simulator.Simulator, signer *Signer) { storeWeakened(t, sim, signer, weaken) }
	}
	for name, c := range map[string]struct {
		spoil func(*testing.T, *simulator.Simulator, *Signer)
		// fix is the command each door names, and page what a request names
		// where only the journal says more.
		fix, page string
		// probe is what the probe says of it beside.
		probe string
		// requests sign with it all the same: only the probe reads its file's mode.
		signs bool
		// everyone's: the other client's key is as badly off.
		everyones bool
	}{
		"none yet": {spoil: func(t *testing.T, _ *simulator.Simulator, signer *Signer) {
			if err := os.Remove(signer.path(SignIn)); err != nil {
				t.Fatal(err)
			}
		}, fix: command("--provision", SignIn), probe: errNotProvisioned.Error()},
		// The TPM keeps a child of a parent fixed to it fixed too, unless the
		// child may leave its parent.
		"one a copy of could exist": {spoil: spoil(func(p *tpm2.TPMTPublic, _ suite) {
			p.ObjectAttributes.FixedTPM, p.ObjectAttributes.FixedParent = false, false
		}), fix: command("--renew", SignIn), probe: errBroken.Error()},
		// The TPM makes a key that signs and decrypts only with no scheme fixed.
		"one that decrypts": {spoil: spoil(func(p *tpm2.TPMTPublic, s suite) {
			p.ObjectAttributes.Decrypt = true
			p.Parameters = ecdsaOver(s, tpm2.TPMAlgNull)
		}), fix: command("--renew", SignIn), probe: errBroken.Error()},
		"one that signs in any scheme": {spoil: spoil(func(p *tpm2.TPMTPublic, s suite) {
			p.Parameters = ecdsaOver(s, tpm2.TPMAlgNull)
		}), fix: command("--renew", SignIn), probe: errBroken.Error()},
		// A digest other than the one its curve's JOSE algorithm names.
		"one over another digest": {spoil: spoil(func(p *tpm2.TPMTPublic, s suite) {
			other := tpm2.TPMAlgSHA256
			if s.hash == other {
				other = tpm2.TPMAlgSHA384
			}
			p.Parameters = ecdsaOver(s, other)
		}), fix: command("--renew", SignIn), probe: errBroken.Error()},
		// New seeds, so the owner hierarchy derives another root key.
		"one of a cleared TPM": {spoil: func(t *testing.T, sim *simulator.Simulator, _ *Signer) {
			if err := sim.ManufactureReset(); err != nil {
				t.Fatal(err)
			}
		}, fix: command("--renew", SignIn), probe: "TPM_RC_", everyones: true},
		// The TPM does not get as far as unwrapping it: its trouble at the
		// moment, which never offers a renewal.
		"one cut short": {spoil: func(t *testing.T, _ *simulator.Simulator, signer *Signer) {
			short, err := readKey(signer.path(SignIn))
			if err != nil {
				t.Fatal(err)
			}
			short.private.Buffer = short.private.Buffer[:8]
			if err := store(signer.path(SignIn), short, true); err != nil {
				t.Fatal(err)
			}
		}, page: journalOf(SignIn), probe: "TPM_RC_"},
		"one its group may read": {spoil: func(t *testing.T, _ *simulator.Simulator, signer *Signer) {
			if err := os.Chmod(signer.path(SignIn), 0o640); err != nil {
				t.Fatal(err)
			}
		}, fix: command("--renew", SignIn), probe: errAsMade.Error(), signs: true},
		// Behind a directory that shuts the account out, which is not the
		// TPM's refusal.
		"one out of its account's reach": {spoil: func(t *testing.T, _ *simulator.Simulator, signer *Signer) {
			if os.Geteuid() == 0 {
				t.Skip("root enters every directory")
			}
			if err := os.Chmod(signer.Keys, 0o600); err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { _ = os.Chmod(signer.Keys, 0o700) })
		}, fix: "sudo " + host.HostProgram + " install", probe: "cannot enter ", everyones: true},
	} {
		t.Run(name, func(t *testing.T) {
			sim, signer, journal := tpm(t)
			provisioned(t, signer, SignIn)
			provisioned(t, signer, Manager)
			c.spoil(t, sim, signer)
			before, _ := os.ReadFile(signer.path(SignIn))

			for _, request := range []string{Assertion, Registration} {
				journal.Reset()
				answer := ask(t, signer, SignIn, request)
				if c.signs {
					if answer.Refused != "" {
						t.Errorf("%s is refused: %+v", request, answer)
					}
					continue
				}
				if answer.Assertion != "" || answer.Key != nil || answer.Refused == "" || answer.Command != cmp.Or(c.page, c.fix) || strings.Contains(answer.Refused, "TPM_RC") {
					t.Errorf("%s is answered %+v", request, answer)
				}
				if c.page != "" && !strings.Contains(journal.String(), c.probe) {
					t.Errorf("the journal does not say what the TPM answered: %s", journal)
				}
			}
			if !c.signs && name != "none yet" {
				if _, err := signer.Provision(SignIn, false); err == nil || !strings.Contains(err.Error(), c.fix) {
					t.Errorf("provisioning over it ends %v", err)
				}
			}
			want := 1
			if name == "none yet" {
				want = host.SignProbeUnprovisioned
			}
			if code, said := ran(signer, "--probe", SignIn); code != want || !strings.Contains(said, c.probe) || !strings.Contains(said, c.fix) {
				t.Errorf("probes %d: %s", code, said)
			}
			if code, said := ran(signer, "--probe", Manager); (code == 0) == c.everyones {
				t.Errorf("the other client's key probes %d: %s", code, said)
			}
			if after, _ := os.ReadFile(signer.path(SignIn)); !bytes.Equal(after, before) {
				t.Error("the key's file was changed without the operator asking")
			}

			if c.fix != command("--renew", SignIn) {
				return
			}
			spoiled, err := parse(before)
			if err != nil {
				t.Fatal(err)
			}
			old, err := spoiled.jwk()
			if err != nil {
				t.Fatal(err)
			}
			renewed, err := signer.Provision(SignIn, true)
			if err != nil || thumbprint(t, renewed.Key) == old.KeyID {
				t.Fatalf("renewing it ended %v with the key %s", err, renewed.Key)
			}
			verified(t, ask(t, signer, SignIn, Assertion).Assertion, renewed)
		})
	}
}

// ecdsaOver is s's curve with ECDSA fixed over digest, or with no scheme
// fixed for TPM_ALG_NULL.
func ecdsaOver(s suite, digest tpm2.TPMAlgID) tpm2.TPMUPublicParms {
	scheme := tpm2.TPMTECCScheme{Scheme: tpm2.TPMAlgNull}
	if digest != tpm2.TPMAlgNull {
		scheme = tpm2.TPMTECCScheme{Scheme: tpm2.TPMAlgECDSA, Details: tpm2.NewTPMUAsymScheme(tpm2.TPMAlgECDSA, &tpm2.TPMSSigSchemeECDSA{HashAlg: digest})}
	}
	return tpm2.NewTPMUPublicParms(tpm2.TPMAlgECC, &tpm2.TPMSECCParms{Scheme: scheme, CurveID: s.curve})
}

// storeWeakened stores, as the web's key, one the TPM still makes of the
// signer's template with a promise of it weakened.
func storeWeakened(t *testing.T, sim *simulator.Simulator, signer *Signer, weaken func(*tpm2.TPMTPublic, suite)) {
	t.Helper()
	device := transport.FromReadWriter(sim)
	s, err := strongest(device)
	if err != nil {
		t.Fatal(err)
	}
	weak := template(s)
	weaken(&weak, s)
	parent, flush, err := srk(device)
	if err != nil {
		t.Fatal(err)
	}
	defer flush()
	made, err := tpm2.Create{ParentHandle: parent, InPublic: tpm2.New2B(weak)}.Execute(device)
	if err != nil {
		t.Fatal(err)
	}
	if err := store(signer.path(SignIn), key{public: made.OutPublic, private: made.OutPrivate}, true); err != nil {
		t.Fatal(err)
	}
}

// An ECC key the TPM makes is always generated inside it; one without
// SensitiveDataOrigin could only be imported, which the TPM and the signer
// each refuse.
func TestAKeyMadeOutsideTheTPMIsRefused(t *testing.T) {
	sim, _, _ := tpm(t)
	device := transport.FromReadWriter(sim)
	s, err := strongest(device)
	if err != nil {
		t.Fatal(err)
	}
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

// The probe says what it found in the one line its unit keeps and each step
// in the journal, and stores nothing: that the TPM signs and loads the key,
// that a host without a signer keeps its keys in files, or what makes a TPM
// out of its reach right.
func TestTheProbeSaysWhatHoldsAHostsKeys(t *testing.T) {
	var status string
	for name, c := range map[string]struct {
		change func(*Signer)
		exit   int
		says   []string
	}{
		"a TPM with its key": {func(*Signer) {}, 0, []string{"the TPM signs and loads HQ's web key (kid "}},
		"a TPM and its keys in files": {func(s *Signer) { s.Config = nil }, host.SignProbeInFile,
			[]string{"keeps HQ's web key in a file: add signer to " + host.ConfigFile}},
		"neither a TPM nor a signer": {func(s *Signer) { s.Config, s.Device = nil, filepath.Join(s.Keys, "tpmrm0") }, 0, nil},
		"a signer with no TPM": {func(s *Signer) { s.Device = filepath.Join(s.Keys, "tpmrm0") }, 1,
			[]string{"names a signer, and this host has no TPM"}},
		"a TPM its account may not open": {func(s *Signer) {
			s.Open = func() (transport.TPMCloser, error) {
				return nil, &fs.PathError{Op: "open", Path: s.Device, Err: fs.ErrPermission}
			}
		}, 1, []string{"may not open " + os.DevNull, "mode 0660", "sudo " + host.HostProgram + " install"}},
	} {
		t.Run(name, func(t *testing.T) {
			_, signer, journal := tpm(t)
			provisioned(t, signer, SignIn)
			before := stored(t, signer)
			status = ""
			signer.Notify = func(state string) error { status = state; return nil }
			c.change(signer)
			journal.Reset()

			code, said := ran(signer, "--probe", SignIn)

			if code != c.exit || (c.says == nil) != (said == "") {
				t.Errorf("probes %d: %s", code, said)
			}
			for _, want := range c.says {
				if !strings.Contains(said, want) {
					t.Errorf("the probe does not say %q: %s", want, said)
				}
			}
			if line := strings.TrimPrefix(strings.TrimSpace(said), "hq-host sign: "); line != "" && status != "STATUS="+line {
				t.Errorf("the probe said %q and its unit keeps %q", line, status)
			}
			if steps := strings.Count(journal.String(), "outcome=ok"); name == "a TPM with its key" && steps != 3 || strings.Contains(journal.String(), "outcome=failed") != (c.exit == 1) {
				t.Errorf("the journal reads %s", journal)
			}
			if after := stored(t, signer); !slices.Equal(before, after) {
				t.Errorf("the probe left %v", after)
			}
		})
	}
}
