package sign

import (
	"bufio"
	"encoding/json"
	"fmt"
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
	"github.com/google/go-tpm/tpm2/transport"
	"golang.org/x/sys/unix"

	"github.com/joeseverino/severino-hq/controller/host"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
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
// go-tpm-tools), and a signer whose keys it holds.
func tpm(t *testing.T) (*simulator.Simulator, *Signer) {
	t.Helper()
	sim, err := simulator.Get()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { sim.Close() })
	device := kept{transport.FromReadWriter(sim)}
	return sim, &Signer{
		Config: config, Keys: t.TempDir(), Now: time.Now,
		Open: func() (transport.TPMCloser, error) { return device, nil },
	}
}

// sockets listens as severino-hq-sign.socket does, in one directory per
// client under a directory of the test's own.
func sockets(t *testing.T) string {
	t.Helper()
	// Short, since a socket path is bounded at about a hundred bytes.
	dir, err := os.MkdirTemp("/tmp", "sign")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	return dir
}

// ask sends request on the socket of client under dir and returns the answer
// the signer gives on the connection it accepted there.
func ask(t *testing.T, signer *Signer, dir, socket, request string) Answer {
	t.Helper()
	path := filepath.Join(dir, socket, host.SignSocketName)
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		t.Fatal(err)
	}
	listener, err := new(net.ListenConfig).Listen(t.Context(), "unix", path)
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	conn, err := new(net.Dialer).DialContext(t.Context(), "unix", path)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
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
	stdin := os.NewFile(uintptr(fd), "stdin")
	defer stdin.Close()
	if _, err := conn.Write([]byte(request + "\n")); err != nil {
		t.Fatal(err)
	}
	var out strings.Builder
	client, err := caller(stdin, dir, os.Getuid())
	if err != nil {
		write(&out, Answer{Refused: err.Error()})
	} else {
		write(&out, signer.Serve(client, stdin))
	}
	var answer Answer
	if err := json.NewDecoder(bufio.NewReader(strings.NewReader(out.String()))).Decode(&answer); err != nil {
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
	if claims.Expiry.Time().Sub(claims.IssuedAt.Time()) != Lifetime || claims.ID == "" {
		t.Errorf("the assertion stands from %v to %v with jti %q", claims.IssuedAt, claims.Expiry, claims.ID)
	}
	return claims
}

func TestEachSocketsClientGetsAnAssertionSignedInTheTPMByItsOwnKey(t *testing.T) {
	_, signer := tpm(t)
	dir := sockets(t)

	kids := map[string]bool{}
	for _, each := range []struct {
		socket, subject string
	}{{"web", config.SignIn}, {"controller", config.Manager}} {
		registered := ask(t, signer, dir, each.socket, Registration)
		if registered.Refused != "" {
			t.Fatal(registered.Refused)
		}
		if registered.Issuer != config.Origin || registered.Subject != each.subject || registered.Audience != config.Issuer {
			t.Errorf("%s registers %+v", each.socket, registered)
		}
		if !strings.HasPrefix(registered.HeldBy, "TPM 2.0") {
			t.Errorf("%s's key is held by %q", each.socket, registered.HeldBy)
		}
		var jwk map[string]string
		if err := json.Unmarshal(registered.Key, &jwk); err != nil {
			t.Fatal(err)
		}
		// The simulator implements P-521 and SHA-512, the strongest suite.
		if jwk["kty"] != "EC" || jwk["crv"] != "P-521" || jwk["alg"] != "ES512" || jwk["use"] != "sig" || jwk["d"] != "" {
			t.Errorf("%s's public key is %v", each.socket, jwk)
		}
		kids[jwk["kid"]] = true

		first := ask(t, signer, dir, each.socket, Assertion)
		second := ask(t, signer, dir, each.socket, Assertion)
		if first.Refused != "" || second.Refused != "" {
			t.Fatal(first.Refused, second.Refused)
		}
		if verified(t, first.Assertion, registered).ID == verified(t, second.Assertion, registered).ID {
			t.Errorf("%s's assertions share a jti", each.socket)
		}
	}
	if len(kids) != 2 {
		t.Error("the sign-in and the manager share a key")
	}
	// What a key file holds is only what this TPM wrapped.
	data, err := os.ReadFile(filepath.Join(signer.Keys, "web.tpm"))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := parse(data); err != nil {
		t.Error(err)
	}
}

// The socket unit listens for each client where hq-host sign names it, and
// tmpfiles makes each directory the containers' account's alone.
func TestEachClientsSocketIsWhereTheSignerNamesIt(t *testing.T) {
	deploy := filepath.Join("..", "..", "..", "deploy")
	unit, err := os.ReadFile(filepath.Join(deploy, "systemd", "severino-hq-sign.socket"))
	if err != nil {
		t.Fatal(err)
	}
	rules, err := os.ReadFile(filepath.Join(deploy, "tmpfiles", "severino-hq.conf"))
	if err != nil {
		t.Fatal(err)
	}
	var listens []string
	for line := range strings.SplitSeq(string(unit), "\n") {
		if value, ok := strings.CutPrefix(line, "ListenStream="); ok {
			listens = append(listens, value)
		}
	}
	var want []string
	for _, client := range Clients {
		dir := filepath.Join(host.SignSocketDir, string(client))
		want = append(want, filepath.Join(dir, host.SignSocketName))
		rule := fmt.Sprintf("d %s 0700 %d %d -", dir, hostcore.WebUID, hostcore.WebGID)
		if !slices.Contains(strings.Split(string(rules), "\n"), rule) {
			t.Errorf("no tmpfiles rule %q", rule)
		}
	}
	if !slices.Equal(listens, want) {
		t.Errorf("the socket listens on %v, the signer names %v", listens, want)
	}
}

func TestARequestCarriesNoClaimsAndAnotherSocketReachesNoKey(t *testing.T) {
	_, signer := tpm(t)
	dir := sockets(t)

	if answer := ask(t, signer, dir, "web", `assertion {"sub":"example-manager","exp":4102444800}`); answer.Refused == "" || answer.Assertion != "" {
		t.Errorf("a request with claims of its own is answered %+v", answer)
	}
	if answer := ask(t, signer, dir, "other", Assertion); answer.Refused == "" || answer.Assertion != "" {
		t.Errorf("a socket of no client's is answered %+v", answer)
	}
	if entries, _ := os.ReadDir(signer.Keys); len(entries) != 0 {
		t.Errorf("a refused request made a key: %v", entries)
	}
}

func TestATPMThatNoLongerLoadsTheKeySaysToRenewItAndKeepsTheFile(t *testing.T) {
	sim, signer := tpm(t)
	dir := sockets(t)
	if answer := ask(t, signer, dir, "web", Assertion); answer.Refused != "" {
		t.Fatal(answer.Refused)
	}
	path := filepath.Join(signer.Keys, "web.tpm")
	before, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}

	// A cleared TPM: new seeds, so the owner hierarchy derives another SRK.
	if err := sim.ManufactureReset(); err != nil {
		t.Fatal(err)
	}
	answer := ask(t, signer, dir, "web", Assertion)

	if answer.Assertion != "" || !strings.Contains(answer.Refused, "hq-host sign --renew web") {
		t.Errorf("a key the TPM no longer loads is answered %+v", answer)
	}
	if after, _ := os.ReadFile(path); string(after) != string(before) {
		t.Error("the key file was replaced without the operator asking")
	}
}
