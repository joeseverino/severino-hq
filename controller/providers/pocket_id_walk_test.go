package providers

import (
	"bufio"
	"bytes"
	"context"
	"crypto"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"maps"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/exec"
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

	"github.com/joeseverino/severino-hq/controller/host"
	"github.com/joeseverino/severino-hq/controller/host/sign"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// The walk runs HQ's own code against Pocket ID's own release (test:pocket-id
// starts it), so what HQ assumes of Pocket ID is held to what Pocket ID does.
// The fake in pocket_id_test.go stands in only where the real server cannot
// stage a case.

const (
	walkOrigin   = "https://hq.example.com"
	walkSignIn   = "severino-hq"
	walkCallback = "https://hq.example.com/oidc/callback/"
	// As an operator may write it: Pocket ID stores it without the slash.
	walkDeclared = "https://hq.example.com/api/"
	walkAgent    = "example-agent"
	walkWaiting  = "example-waiting-agent"
	walkPublic   = "example-public-agent"
	walkPhone    = "example-phone"
	builtInAPI   = "00000000-0000-0000-0000-000000000000"
)

// walkTPM is the simulator listing the curves the production TPM lists
// (P-256, P-384 and BN P-256, as TestTheProductionTPMsListChoosesES384...
// in host/sign gives the signer), so the signer chooses what production does.
type walkTPM struct{ transport.TPM }

func (walkTPM) Close() error { return nil }

func (w walkTPM) Send(command []byte) ([]byte, error) {
	const header = 10
	if len(command) >= header+4 && tpm2.TPMCC(binary.BigEndian.Uint32(command[6:header])) == tpm2.TPMCCGetCapability &&
		tpm2.TPMCap(binary.BigEndian.Uint32(command[header:header+4])) == tpm2.TPMCapECCCurves {
		curves := []tpm2.TPMECCCurve{tpm2.TPMECCNistP256, tpm2.TPMECCNistP384, tpm2.TPMECCBNP256}
		body := binary.BigEndian.AppendUint32([]byte{0}, uint32(tpm2.TPMCapECCCurves))
		body = binary.BigEndian.AppendUint32(body, uint32(len(curves)))
		for _, curve := range curves {
			body = binary.BigEndian.AppendUint16(body, uint16(curve))
		}
		answer := binary.BigEndian.AppendUint16(nil, uint16(tpm2.TPMSTNoSessions))
		answer = binary.BigEndian.AppendUint32(answer, uint32(header+len(body)))
		answer = binary.BigEndian.AppendUint32(answer, 0)
		return append(answer, body...), nil
	}
	return w.TPM.Send(command)
}

type walkAdmin struct {
	t      *testing.T
	issuer string
	key    string
}

func (a walkAdmin) do(method, path string, body any, want int) map[string]any {
	a.t.Helper()
	var reader io.Reader
	if body != nil {
		encoded, _ := json.Marshal(body)
		reader = bytes.NewReader(encoded)
	}
	request, _ := http.NewRequestWithContext(a.t.Context(), method, a.issuer+path, reader)
	request.Header.Set("X-API-Key", a.key)
	request.Header.Set("Content-Type", "application/json")
	answer, err := http.DefaultClient.Do(request)
	if err != nil {
		a.t.Fatal(err)
	}
	defer answer.Body.Close()
	read, _ := io.ReadAll(answer.Body)
	if answer.StatusCode != want {
		a.t.Fatalf("%s %s answered %d: %s", method, path, answer.StatusCode, read)
	}
	out := map[string]any{}
	_ = json.Unmarshal(read, &out)
	return out
}

// grantOn is one client's grant on an API, by permission key, for people and as itself.
func (a walkAdmin) grantOn(api, client string, keyOf map[string]string) (delegated, machine []string) {
	a.t.Helper()
	listed := a.do("GET", "/api/admin/apis/"+api+"/clients", nil, http.StatusOK)
	for _, each := range listed["data"].([]any) {
		grant := each.(map[string]any)
		if grant["client"].(map[string]any)["id"] != client {
			continue
		}
		for _, id := range asList(grant["userDelegatedPermissionIds"]) {
			delegated = append(delegated, keyOf[id.(string)])
		}
		for _, id := range asList(grant["clientPermissionIds"]) {
			machine = append(machine, keyOf[id.(string)])
		}
	}
	slices.Sort(delegated)
	slices.Sort(machine)
	return delegated, machine
}

func served(t *testing.T, signer *sign.Signer, client sign.Client) string {
	t.Helper()
	dir, err := os.MkdirTemp("/tmp", "walk")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	path := filepath.Join(dir, "sign.sock")
	listener, err := new(net.ListenConfig).Listen(t.Context(), "unix", path)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { listener.Close() })
	go func() {
		for {
			conn, err := listener.Accept()
			if err != nil {
				return
			}
			request, _ := bufio.NewReader(conn).ReadString('\n')
			runtime.AnswerLine(conn, signer.Serve(client, strings.TrimSuffix(request, "\n")))
			conn.Close()
		}
	}()
	return path
}

type fixedKey struct {
	pocketIDManagerKey
	minted string
}

func (k fixedKey) assertion(context.Context, time.Time) (string, error) { return k.minted, nil }

func step(t *testing.T, started time.Time, format string, args ...any) {
	t.Helper()
	t.Logf("%6dms  %s", time.Since(started).Milliseconds(), fmt.Sprintf(format, args...))
}

// hq runs a snippet of HQ's Python with the walk's settings and what env adds.
func hq(t *testing.T, issuer, code string, env ...string) string {
	t.Helper()
	python := exec.CommandContext(t.Context(), "uv", "run", "--quiet", "python", "manage.py", "shell", "-v", "0", "-c", code)
	python.Dir = filepath.Join("..", "..")
	python.Env = append(os.Environ(), append([]string{
		"SEVERINO_SITE_HOST=hq.example.com", "SEVERINO_OIDC_ISSUER=" + issuer, "SEVERINO_OIDC_CLIENT_ID=" + walkSignIn,
		"SEVERINO_API_RESOURCE=" + walkDeclared,
	}, env...)...)
	out, err := python.CombinedOutput()
	if err != nil {
		t.Fatalf("HQ's Python: %v\n%s", err, out)
	}
	return strings.TrimSpace(string(out))
}

func TestPocketIDWalk(t *testing.T) {
	started := time.Now()
	issuer, apiKey := os.Getenv("POCKET_ID_URL"), os.Getenv("POCKET_ID_API_KEY")
	if issuer == "" || apiKey == "" {
		t.Skip("test:pocket-id walks the pinned Pocket ID")
	}
	admin := walkAdmin{t: t, issuer: issuer, key: apiKey}
	ctx := t.Context()

	sim, err := simulator.Get()
	if err != nil {
		t.Fatal(err)
	}
	defer sim.Close()
	device := walkTPM{transport.FromReadWriter(sim)}
	config := &host.SignerConfig{Origin: walkOrigin, Issuer: issuer, SignIn: walkSignIn, Manager: pocketIDManager}
	signer := &sign.Signer{
		Config: config, Keys: t.TempDir(), Now: time.Now, Log: slog.New(slog.NewTextHandler(io.Discard, nil)),
		Open: func() (transport.TPMCloser, error) { return device, nil },
	}
	// Each client's directory, as the install's tmpfiles rule makes it.
	for _, client := range sign.Clients {
		if err := os.Mkdir(filepath.Join(signer.Keys, string(client)), 0o700); err != nil {
			t.Fatal(err)
		}
	}
	signIn, err := signer.Provision(sign.SignIn, false)
	if err != nil {
		t.Fatal(err)
	}
	manager, err := signer.Provision(sign.Manager, false)
	if err != nil {
		t.Fatal(err)
	}
	var alg struct{ Alg, Crv string }
	_ = json.Unmarshal(signIn.Key, &alg)
	if alg.Alg != "ES384" {
		t.Fatalf("the signer chose %s on %s from the production TPM's curves", alg.Alg, alg.Crv)
	}
	step(t, started, "provisioned both keys in the simulated TPM (%s on %s, held by %s)", alg.Alg, alg.Crv, signIn.HeldBy)
	webSocket, controllerSocket := served(t, signer, sign.SignIn), served(t, signer, sign.Manager)

	resource := hq(t, issuer, "from django.conf import settings; print(settings.SEVERINO_API_RESOURCE)")
	step(t, started, "HQ reads SEVERINO_API_RESOURCE=%s as %s", walkDeclared, resource)

	credential := func(registered host.SignAnswer) map[string]any {
		return map[string]any{"federatedIdentities": []any{map[string]any{
			"issuer": registered.Issuer, "subject": registered.Subject, "audience": registered.Audience,
			"publicKeys": []any{registered.Key}, "replayProtection": true,
		}}}
	}
	made := admin.do("POST", "/api/admin/clients", map[string]any{
		"id": walkSignIn, "name": "Severino HQ", "callbackURLs": []any{walkCallback}, "isPublic": false,
		"pkceEnabled": true, "skipConsent": true, "credentials": credential(signIn),
	}, http.StatusCreated)
	if secret, ok := made["createdSecret"].(map[string]any); ok {
		admin.do("DELETE", "/api/admin/clients/"+walkSignIn+"/secrets/"+secret["id"].(string), nil, http.StatusNoContent)
	}
	step(t, started, "registered the sign-in client with its %s key and Replay protection on, its secret removed", alg.Alg)

	client := runtime.NewHTTPClient(nil)
	r := New(runtime.Environment{ACMEDir: t.TempDir(), ClientKey: "tpm:" + controllerSocket}, supplied(), client, nil)
	grants := map[string]any{
		walkAgent:  map[string]any{"delegated": true, "machine": []any{"read"}},
		walkPublic: map[string]any{"delegated": true, "machine": []any{"read"}},
		walkPhone:  map[string]any{"delegated": true},
	}
	signing := hq(t, issuer, "from hq.domains.control_plane.provider_adapters.pocket_id import SIGNING; print(SIGNING)")
	spec := Object{
		"manager": pocketIDManager, "origin": walkOrigin, "issuer": issuer, "resource": resource, "name": "Severino HQ",
		"device": map[string]any{"name": "Own device", "description": "Marks a client as a person's own device"},
		"permissions": map[string]any{
			"read":                  map[string]any{"name": "Read", "description": "Read records"},
			"manage_infrastructure": map[string]any{"name": "Manage infrastructure", "description": "Change what HQ manages"},
		},
		"grants": grants,
		// What Pocket ID signs the API's access tokens with, as HQ declares it.
		"signing": signing,
		// What HQ reads beside its API, as HQ declares it.
		"sign_in": walkSignIn, "reads": json.RawMessage(hq(t, issuer, "from hq.domains.control_plane.provider_adapters.pocket_id import READS; print(READS.model_dump_json())")),
	}

	before, err := r.runAction(ctx, runtime.ResourceKindPocketIDAPI, "reconcile", spec, nil)
	if err != nil {
		t.Fatalf("an apply before the manager is registered: %v", err)
	}
	if status := before.Status.(runtime.PocketIDAPIStatus); status.Registered || status.KeyID == "" || len(before.Conditions) != 1 || before.Conditions[0].Type != runtime.ConditionReady {
		t.Fatalf("a manager never registered answered %+v", before)
	}
	step(t, started, "before registration, an apply reports the key and a setup step, no fault: %s", before.Conditions[0].Message)

	admin.do("POST", "/api/admin/clients", map[string]any{"id": pocketIDManager, "name": "Severino HQ manager", "isPublic": true}, http.StatusCreated)
	admin.do("PUT", "/api/admin/clients/"+pocketIDManager, map[string]any{
		"name": "Severino HQ manager", "isPublic": false, "credentials": credential(manager),
	}, http.StatusOK)
	builtIn := admin.do("GET", "/api/admin/apis/"+builtInAPI, nil, http.StatusOK)
	ids := map[string]string{}
	for _, each := range builtIn["permissions"].([]any) {
		permission := each.(map[string]any)
		ids[permission["key"].(string)] = permission["id"].(string)
	}
	var scopes []string
	for scope := range strings.FieldsSeq(string(runtime.PocketIDManagerScopes)) {
		id, ok := ids[scope]
		if !ok {
			t.Fatalf("Pocket ID's own API lists no %s", scope)
		}
		scopes = append(scopes, id)
	}
	admin.do("PUT", "/api/admin/apis/"+builtInAPI+"/clients/"+pocketIDManager, map[string]any{"clientAccess": true, "clientPermissionIds": scopes}, http.StatusOK)
	// Two agents that sign in as themselves, registered as the Agents page's
	// steps say: Public, then Confidential with a credential HQ's address
	// issues, its Subject and Audience left empty. HQ grants one of them.
	agentKey, _ := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	agentJWK, _ := (&jose.JSONWebKey{Key: agentKey.Public(), KeyID: walkAgent, Algorithm: "ES256", Use: "sig"}).MarshalJSON()
	for _, id := range []string{walkAgent, walkWaiting} {
		admin.do("POST", "/api/admin/clients", map[string]any{"id": id, "name": "Named " + id, "isPublic": true}, http.StatusCreated)
		admin.do("PUT", "/api/admin/clients/"+id, map[string]any{"name": "Named " + id, "isPublic": false, "credentials": map[string]any{
			"federatedIdentities": []any{map[string]any{"issuer": walkOrigin, "publicKeys": []any{json.RawMessage(agentJWK)}, "replayProtection": true}},
		}}, http.StatusOK)
	}
	for _, id := range []string{walkPublic, walkPhone} {
		admin.do("POST", "/api/admin/clients", map[string]any{"id": id, "name": id, "isPublic": true, "callbackURLs": []any{"http://127.0.0.1/callback"}}, http.StatusCreated)
	}
	step(t, started, "registered the manager Public, then Confidential with its credential, and granted it %s As itself", runtime.PocketIDManagerScopes)

	key, err := r.pocketIDManagerKeyOf(pocketIDClaims{origin: walkOrigin, manager: pocketIDManager, issuer: issuer})
	if err != nil {
		t.Fatal(err)
	}
	applied, err := r.runAction(ctx, runtime.ResourceKindPocketIDAPI, "reconcile", spec, Object{"key_id": before.Status.(runtime.PocketIDAPIStatus).KeyID})
	if err != nil {
		t.Fatalf("pocketIDReconcile: %v", err)
	}
	status := applied.Status.(runtime.PocketIDAPIStatus)
	if !applied.Changed || !status.Registered || !strings.HasPrefix(status.HeldBy, "TPM 2.0") {
		t.Fatalf("the apply answered %+v", applied)
	}
	if kept, _ := os.ReadDir(r.Env.ACMEDir); len(kept) != 0 {
		t.Errorf("the controller kept a key of its own: %v", kept)
	}
	if !slices.Equal(status.Public, []string{walkPhone, walkPublic}) {
		t.Errorf("the first apply reported the public clients %v", status.Public)
	}
	step(t, started, "pocketIDReconcile applied: %s (held by %s)", applied.Message, status.HeldBy)
	holds := map[string][]string{}
	for _, agent := range status.Agents {
		if agent.Itself {
			holds[agent.Client] = agent.Holds
		}
	}
	if len(holds) != 2 || len(holds[walkWaiting]) != 0 || !slices.Equal(holds[walkAgent], []string{"read"}) {
		t.Errorf("the agents that sign in as themselves read %v", holds)
	}
	if status.Names[walkWaiting] != "Named "+walkWaiting || status.Names[walkSignIn] != "Severino HQ" {
		t.Errorf("the clients are named %v", status.Names)
	}
	step(t, started, "each agent that signs in as itself listed, one granted nothing yet: %v", holds)

	found := admin.do("GET", "/api/admin/apis?search="+url.QueryEscape("hq.example.com"), nil, http.StatusOK)
	listed := found["data"].([]any)
	if len(listed) != 1 {
		t.Fatalf("Pocket ID lists %d APIs for HQ's resource", len(listed))
	}
	api := admin.do("GET", "/api/admin/apis/"+listed[0].(map[string]any)["id"].(string), nil, http.StatusOK)
	apiID := api["id"].(string)
	var keysHeld, documents []string
	keyOf, idOf := map[string]string{}, map[string]string{}
	for _, each := range api["permissions"].([]any) {
		permission := each.(map[string]any)
		keysHeld = append(keysHeld, permission["key"].(string))
		keyOf[permission["id"].(string)] = permission["key"].(string)
		idOf[permission["key"].(string)] = permission["id"].(string)
		if permission["allowedForCimdClients"] == true {
			documents = append(documents, permission["key"].(string))
		}
	}
	slices.Sort(keysHeld)
	slices.Sort(documents)
	if !slices.Equal(keysHeld, []string{"manage_infrastructure", "own_device", "read"}) {
		t.Errorf("Pocket ID holds permissions %v", keysHeld)
	}
	if api["allowCimdClients"] != true || !slices.Equal(documents, []string{"manage_infrastructure", "read"}) {
		t.Errorf("metadata documents admitted %v at %v", api["allowCimdClients"], documents)
	}
	everyone := []string{"manage_infrastructure", "read"}
	if delegated, machine := admin.grantOn(apiID, walkAgent, keyOf); !slices.Equal(delegated, everyone) || !slices.Equal(machine, []string{"read"}) {
		t.Errorf("the agent holds %v for people, %v As itself", delegated, machine)
	}
	if delegated, machine := admin.grantOn(apiID, walkPublic, keyOf); !slices.Equal(delegated, everyone) || len(machine) != 0 {
		t.Errorf("the public agent holds %v for people, %v As itself", delegated, machine)
	}
	step(t, started, "read back: permissions %v, metadata documents at %v, the agent's ceiling, the public agent's none As itself", keysHeld, documents)
	if api["accessTokenSigningAlg"] != signing || status.Signing != signing || status.SignedBefore != "" || status.SigningSince == "" {
		t.Errorf("Pocket ID signs the API's tokens with %v; the apply reported %q, before it %q, since %q", api["accessTokenSigningAlg"], status.Signing, status.SignedBefore, status.SigningSince)
	}
	step(t, started, "the API's access tokens signed with %s from %s, its default key before", signing, status.SigningSince)

	// An administrator gives the phone its standing, which HQ never takes.
	admin.do("PUT", "/api/admin/apis/"+apiID+"/clients/"+walkPhone, map[string]any{
		"userDelegatedAccess": true, "userDelegatedPermissionIds": []any{idOf["own_device"], idOf["manage_infrastructure"], idOf["read"]},
	}, http.StatusOK)
	held := Object{
		"key_id": status.KeyID, "registered": true, "granted": []any{walkAgent, walkPhone, walkPublic},
		"signing": status.Signing, "signing_since": status.SigningSince,
	}
	again, err := r.runAction(ctx, runtime.ResourceKindPocketIDAPI, "reconcile", spec, held)
	if err != nil || again.Changed {
		t.Fatalf("a second apply answered %+v, %v", again, err)
	}
	if public := again.Status.(runtime.PocketIDAPIStatus).Public; !slices.Equal(public, []string{walkPhone, walkPublic}) {
		t.Errorf("the public clients reported %v", public)
	}
	step(t, started, "pocketIDReconcile again, a public agent and the phone's standing beside it: %s", again.Message)

	signs, err := jose.NewSigner(jose.SigningKey{Algorithm: jose.ES256, Key: jose.JSONWebKey{Key: agentKey, KeyID: walkAgent}}, nil)
	if err != nil {
		t.Fatal(err)
	}
	assertion, err := jwt.Signed(signs).Claims(jwt.Claims{
		Issuer: walkOrigin, Subject: walkAgent, Audience: jwt.Audience{issuer}, ID: rand.Text(), Expiry: jwt.NewNumericDate(time.Now().Add(time.Minute)),
	}).Serialize()
	if err != nil {
		t.Fatal(err)
	}
	answer, err := client.Request(ctx, issuer+"/api/oidc/token", "POST", nil, url.Values{
		"grant_type": {"client_credentials"}, "client_assertion_type": {pocketIDAssertionType}, "client_assertion": {assertion},
		"resource": {resource}, "scope": {"read"},
	})
	if err != nil {
		t.Fatalf("the agent's token: %v", err)
	}
	var token struct {
		AccessToken string `json:"access_token"`
	}
	if err := json.Unmarshal(answer, &token); err != nil || token.AccessToken == "" {
		t.Fatalf("the agent's token answer: %s", answer)
	}
	header, _ := base64.RawURLEncoding.DecodeString(strings.Split(token.AccessToken, ".")[0])
	var kid struct {
		Kid, Alg string
	}
	_ = json.Unmarshal(header, &kid)
	if kid.Alg != signing {
		t.Errorf("Pocket ID signed the agent's token with %s", kid.Alg)
	}
	keys := admin.do("GET", "/.well-known/jwks.json", nil, http.StatusOK)
	var jwk []byte
	for _, each := range keys["keys"].([]any) {
		if each.(map[string]any)["kid"] == kid.Kid {
			jwk, _ = json.Marshal(each)
		}
	}
	declared, _ := json.Marshal(spec)
	reported, _ := json.Marshal(status)
	named := hq(t, issuer, admitted, "WALK_TOKEN="+token.AccessToken, "WALK_JWK="+string(jwk), "WALK_SPEC="+string(declared), "WALK_STATUS="+string(reported))
	if want := walkAgent + " read"; named != want {
		t.Errorf("HQ reads the agent's token as %q, want %q", named, want)
	}
	step(t, started, "the agent's %s token, verified as HQ's door does by what HQ declares and the apply reported: %s", kid.Alg, named)

	changed := maps.Clone(spec)
	changed["grants"] = map[string]any{walkAgent: map[string]any{"machine": []any{"manage_infrastructure"}}, walkPublic: grants[walkPublic]}
	if _, err := r.runAction(ctx, runtime.ResourceKindPocketIDAPI, "reconcile", changed, held); err != nil {
		t.Fatal(err)
	}
	if delegated, machine := admin.grantOn(apiID, walkPhone, keyOf); !slices.Equal(delegated, []string{"own_device"}) || len(machine) != 0 {
		t.Errorf("the phone, no longer declared, holds %v and %v", delegated, machine)
	}
	step(t, started, "the apply took the phone's grant back to its own_device")

	walkReadings(t, started, admin, r, changed, again.Status.(runtime.PocketIDAPIStatus), credential(manager), signIn)

	reserved := maps.Clone(spec)
	reserved["permissions"] = map[string]any{"openid": map[string]any{"name": "Openid"}}
	_, err = r.runAction(ctx, runtime.ResourceKindPocketIDAPI, "reconcile", reserved, held)
	if err == nil || !strings.Contains(err.Error(), "reserved") {
		t.Fatalf("a permission Pocket ID keeps: %v", err)
	}
	step(t, started, "a permission Pocket ID keeps for itself, refused in its words: %v", err)

	unknown := maps.Clone(changed)
	unknown["grants"] = maps.Clone(changed["grants"].(map[string]any))
	unknown["grants"].(map[string]any)["example-unknown"] = map[string]any{"delegated": true, "machine": []any{"manage_infrastructure"}}
	gone, err := r.runAction(ctx, runtime.ResourceKindPocketIDAPI, "reconcile", unknown, held)
	if err != nil {
		t.Fatalf("a grant to a client Pocket ID does not have: %v", err)
	}
	if granted := gone.Status.(runtime.PocketIDAPIStatus).Granted; !slices.Equal(granted, []string{walkAgent, walkPublic}) {
		t.Errorf("beside a grant to a client Pocket ID does not have, granted %v", granted)
	}
	step(t, started, "a grant to a client Pocket ID does not have, left out of the granted, which are applied")

	minted := signer.Serve(sign.Manager, sign.Assertion).Assertion
	if _, err := r.pocketIDToken(ctx, fixedKey{key, minted}, pocketIDManager, issuer); err != nil {
		t.Fatalf("the first use of an assertion: %v", err)
	}
	if _, err := r.pocketIDToken(ctx, fixedKey{key, minted}, pocketIDManager, issuer); !errors.Is(err, errPocketIDUnregistered) {
		t.Fatalf("the same assertion again: %v", err)
	}
	step(t, started, "the same assertion twice: the first took a token, the second was refused")

	for name, wrong := range map[string]host.SignerConfig{
		"issuer":   {Origin: "https://other.example.com", Issuer: issuer, SignIn: walkSignIn, Manager: pocketIDManager},
		"subject":  {Origin: walkOrigin, Issuer: issuer, SignIn: walkSignIn, Manager: "example-other"},
		"audience": {Origin: walkOrigin, Issuer: "https://id.example.com", SignIn: walkSignIn, Manager: pocketIDManager},
	} {
		other := *signer
		other.Config = &wrong
		minted := other.Serve(sign.Manager, sign.Assertion).Assertion
		if minted == "" {
			t.Fatalf("the signer minted nothing with a wrong %s", name)
		}
		if _, err := r.pocketIDToken(ctx, fixedKey{key, minted}, pocketIDManager, issuer); !errors.Is(err, errPocketIDUnregistered) {
			t.Errorf("an assertion with a wrong %s: %v", name, err)
		}
	}
	step(t, started, "assertions with a wrong issuer, subject or audience: each refused")

	admin.do("PUT", "/api/admin/clients/"+pocketIDManager, map[string]any{
		"name": "Severino HQ manager", "isPublic": false, "credentials": map[string]any{"federatedIdentities": []any{}},
	}, http.StatusOK)
	refused, err := r.runAction(ctx, runtime.ResourceKindPocketIDAPI, "reconcile", spec, held)
	if err != nil {
		t.Fatal(err)
	}
	if status := refused.Status.(runtime.PocketIDAPIStatus); !status.Refused || !status.Registered || len(refused.Conditions) != 1 || refused.Conditions[0].Type != runtime.ConditionDegraded {
		t.Fatalf("a key Pocket ID took and refuses now answered %+v", refused)
	}
	step(t, started, "its credential removed, a key Pocket ID took before reads as a fault: %s", refused.Message)

	code, verifier := authorizationCode(t, admin)
	step(t, started, "a person signed in and Pocket ID issued an authorization code for the sign-in client")
	out := hq(t, issuer, signInExchange, "SEVERINO_CLIENT_KEY=tpm:"+webSocket, "WALK_CODE="+code, "WALK_VERIFIER="+verifier, "WALK_REDIRECT="+walkCallback)
	step(t, started, "HQ's sign-in and its session's renewal (HQOIDCAuthenticationBackend.get_token): %s", out)
}

// admitted reads HQ's API record and the token as agent_admission.admit does, from
// the one table that reading takes, made in this run's empty database.
const admitted = `
import json, os
import jwt
from django.db import connection
from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.provider_adapters.pocket_id import API_KIND, API_RECORD
from hq.platform.application import tokens
from hq.platform.application.agent_access import declared_api
from hq.platform.application.security import API_INTERFACE
with connection.schema_editor() as editor:
    editor.create_model(ManagedResource)
ManagedResource.objects.bulk_create([ManagedResource(
    key=API_RECORD, kind=API_KIND, spec=json.loads(os.environ["WALK_SPEC"]), status=json.loads(os.environ["WALK_STATUS"]),
)])
key = jwt.PyJWK(json.loads(os.environ["WALK_JWK"]))
tokens.KEYS.held = {key.key_id: key}
api = declared_api()
principal = api.held(tokens.verified_principal(os.environ["WALK_TOKEN"], api.signed_with, API_INTERFACE))
print(principal.actor, *sorted(principal.capabilities))
`

const signInExchange = `
import os
from django.http import HttpRequest
from hq.platform.core import outbound_allowed
from hq.platform.core.oidc import HQOIDCAuthenticationBackend
backend = HQOIDCAuthenticationBackend()
backend.request = HttpRequest()
client = {"client_id": os.environ["SEVERINO_OIDC_CLIENT_ID"], "client_secret": None}
with outbound_allowed.allowed("oidc"):
    signed_in = backend.get_token(client | {
        "grant_type": "authorization_code", "code": os.environ["WALK_CODE"],
        "redirect_uri": os.environ["WALK_REDIRECT"], "code_verifier": os.environ["WALK_VERIFIER"],
    })
    renewed = backend.get_token(client | {"grant_type": "refresh_token", "refresh_token": backend.request.refresh_token})
print("signed in with", ", ".join(sorted(signed_in)), "and renewed with", ", ".join(sorted(renewed)))
`

func authorizationCode(t *testing.T, admin walkAdmin) (code, verifier string) {
	t.Helper()
	user := admin.do("POST", "/api/admin/users", map[string]any{
		"username": "example", "email": "person@example.com", "emailVerified": true, "firstName": "Example", "displayName": "Example",
	}, http.StatusCreated)
	login := admin.do("POST", "/api/admin/users/"+user["id"].(string)+"/one-time-access-token", map[string]any{"ttl": "5m"}, http.StatusCreated)
	plain := &http.Client{CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	var cookies []*http.Cookie
	// send answers with the status, the redirect and the body, the body read and closed.
	send := func(method, address string, body any) (int, string, []byte) {
		var reader io.Reader
		if body != nil {
			encoded, _ := json.Marshal(body)
			reader = bytes.NewReader(encoded)
		}
		request, _ := http.NewRequestWithContext(t.Context(), method, address, reader)
		request.Header.Set("Content-Type", "application/json")
		for _, each := range cookies {
			request.AddCookie(each)
		}
		answer, err := plain.Do(request)
		if err != nil {
			t.Fatal(err)
		}
		defer answer.Body.Close()
		read, _ := io.ReadAll(answer.Body)
		cookies = append(cookies, answer.Cookies()...)
		return answer.StatusCode, answer.Header.Get("Location"), read
	}
	if status, _, read := send("POST", admin.issuer+"/api/one-time-access-token", map[string]any{"token": login["token"]}); status != http.StatusOK {
		t.Fatalf("the login code answered %d: %s", status, read)
	}
	raw := make([]byte, 32)
	_, _ = rand.Read(raw)
	verifier = base64.RawURLEncoding.EncodeToString(raw)
	challenge := sha256.Sum256([]byte(verifier))
	query := url.Values{
		"client_id": {walkSignIn}, "redirect_uri": {walkCallback}, "response_type": {"code"}, "scope": {"openid profile email"},
		"state": {"example-state"}, "nonce": {"example-nonce"},
		"code_challenge": {base64.RawURLEncoding.EncodeToString(challenge[:])}, "code_challenge_method": {"S256"},
	}
	status, redirect, read := send("GET", admin.issuer+"/authorize?"+query.Encode(), nil)
	for range 4 {
		location, err := url.Parse(redirect)
		if err != nil || redirect == "" {
			break
		}
		if got := location.Query().Get("code"); got != "" {
			return got, verifier
		}
		interaction := location.Query().Get("interaction")
		if interaction == "" {
			break
		}
		_, _, session := send("GET", admin.issuer+"/api/oidc/interactions/"+interaction, nil)
		var steps struct {
			CurrentStep string `json:"currentStep"`
		}
		_ = json.Unmarshal(session, &steps)
		send("POST", admin.issuer+"/api/oidc/interactions/"+interaction+"/complete", map[string]any{"step": steps.CurrentStep, "scopes": []string{"openid", "profile", "email"}})
		status, redirect, read = send("GET", admin.issuer+"/authorize?interaction="+interaction, nil)
	}
	t.Fatalf("no code: %d %s %s", status, redirect, read)
	return "", ""
}

// asHeld is a status as the next apply is handed it.
func asHeld(t *testing.T, status runtime.PocketIDAPIStatus) Object {
	t.Helper()
	encoded, _ := runtime.EncodePayload(status)
	held := Object{}
	if err := json.Unmarshal(encoded, &held); err != nil {
		t.Fatal(err)
	}
	return held
}

// judged is what HQ's Python makes of a status: each thing left to set in
// Pocket ID, as a step never taken or a finding where it held before, judged
// against the sign-in key HQ signs with.
func judged(t *testing.T, issuer string, status runtime.PocketIDAPIStatus, signIn string) string {
	t.Helper()
	encoded, _ := runtime.EncodePayload(status)
	return hq(t, issuer, judge, "WALK_STATUS="+string(encoded), "WALK_SIGN_IN_KEY="+signIn)
}

const judge = `
import os
from hq.domains.control_plane.provider_adapters.pocket_id import PocketIDAPIStatus
from hq.platform.application.findings.controller import pocket_id_left
from hq.platform.core.sign_in_key import Standing
status = PocketIDAPIStatus.model_validate_json(os.environ["WALK_STATUS"])
for item in pocket_id_left(status, Standing(held_by="", key_id=os.environ["WALK_SIGN_IN_KEY"])):
    print(("finding: " if item.drifted else "step: ") + item.owner + ": " + item.claim)
`

// walkReadings applies HQ's API and reads what it reports of Pocket ID's own
// settings, then stages each drift an administrator could make, each first
// as never set up and then as a change from what HQ read right, and reads
// what HQ's code makes of it.
func walkReadings(t *testing.T, started time.Time, admin walkAdmin, r *Registry, spec Object, read runtime.PocketIDAPIStatus, registered map[string]any, signIn host.SignAnswer) {
	t.Helper()
	ctx := t.Context()
	var kid struct{ Kid string }
	_ = json.Unmarshal(signIn.Key, &kid)
	apply := func(held runtime.PocketIDAPIStatus) runtime.PocketIDAPIStatus {
		t.Helper()
		applied, err := r.runAction(ctx, runtime.ResourceKindPocketIDAPI, "reconcile", spec, asHeld(t, held))
		if err != nil {
			t.Fatal(err)
		}
		return applied.Status.(runtime.PocketIDAPIStatus)
	}
	if !read.Read || !slices.Equal(read.SignInClient.Keys, []string{kid.Kid}) || !slices.Equal(read.ManagerClient.Keys, []string{read.KeyID}) {
		t.Fatalf("HQ's two clients read %+v and %+v, HQ signing with %s and %s", read.SignInClient, read.ManagerClient, kid.Kid, read.KeyID)
	}
	if !read.SignInClient.Replay || !read.ManagerClient.HeldReplay || len(read.SignInClient.Secrets) != 0 || !read.SignInClient.HeldAlone {
		t.Errorf("HQ's sign-in client read %+v", read.SignInClient)
	}
	var reads runtime.PocketIDReads
	if err := json.Unmarshal(spec["reads"].(json.RawMessage), &reads); err != nil {
		t.Fatal(err)
	}
	if read.Policy.Name != "Built-in Policy" || !slices.Equal(read.Policy.Missing, reads.Claims) || read.Policy.Held {
		t.Errorf("the default policy read %+v", read.Policy)
	}
	agents := map[string]pocketIDClient{}
	for _, agent := range read.Agents {
		agents[agent.Client] = agent
	}
	if len(agents[walkAgent].Secrets) != 0 || !agents[walkAgent].DeviceCode {
		t.Errorf("the agent read %+v", agents[walkAgent])
	}
	shown := []string{}
	for _, setting := range read.Settings {
		shown = append(shown, setting.Key+"="+setting.Value)
	}
	said := judged(t, admin.issuer, read, kid.Kid)
	if said != "step: Pocket ID's default claim-mapping policy: Agents' access tokens lack the claims their role is read from" {
		t.Errorf("HQ made of the first reading: %s", said)
	}
	step(t, started, "the apply read HQ's two clients each pinning HQ's key alone, Replay protection on, no secret; the default policy leaving %v out of access tokens; settings %s; HQ's code: %s",
		read.Policy.Missing, strings.Join(shown, " "), said)

	// The policy put right, then the built-in made default again.
	mappings := []any{}
	builtIn := admin.do("GET", "/api/admin/claim-mapping-policies/"+builtInAPI, nil, http.StatusOK)
	for _, each := range builtIn["claimMappings"].([]any) {
		mapping := each.(map[string]any)
		if slices.Contains(reads.Claims, mapping["claimName"].(string)) {
			mapping["accessToken"] = true
		}
		mappings = append(mappings, mapping)
	}
	admin.do("POST", "/api/admin/claim-mapping-policies", map[string]any{"name": "Agents", "isDefault": true, "claimMappings": mappings}, http.StatusCreated)
	right := apply(read)
	if right.Policy.Name != "Agents" || len(right.Policy.Missing) != 0 || !right.Policy.Held {
		t.Errorf("the copied default read %+v", right.Policy)
	}
	if said := judged(t, admin.issuer, right, kid.Kid); said != "" {
		t.Errorf("HQ made of every reading right: %s", said)
	}
	step(t, started, "the copy of the built-in policy made default, with %v in access tokens: nothing left", reads.Claims)

	stale, _ := ecdsa.GenerateKey(elliptic.P384(), rand.Reader)
	public := jose.JSONWebKey{Key: stale.Public(), Algorithm: "ES384", Use: "sig"}
	thumbprint, _ := public.Thumbprint(crypto.SHA256)
	public.KeyID = base64.RawURLEncoding.EncodeToString(thumbprint)
	staleJWK, _ := public.MarshalJSON()
	drifted := maps.Clone(registered["federatedIdentities"].([]any)[0].(map[string]any))
	drifted["publicKeys"] = append(slices.Clone(drifted["publicKeys"].([]any)), json.RawMessage(staleJWK))
	drifted["replayProtection"] = false
	admin.do("PUT", "/api/admin/clients/"+pocketIDManager, map[string]any{
		"name": "Severino HQ manager", "isPublic": false, "credentials": map[string]any{"federatedIdentities": []any{drifted}},
	}, http.StatusOK)
	admin.do("POST", "/api/admin/clients/"+walkSignIn+"/secrets", map[string]any{}, http.StatusCreated)
	admin.do("PATCH", "/api/admin/claim-mapping-policies/"+builtInAPI, map[string]any{"isDefault": true}, http.StatusOK)
	admin.do("PATCH", "/api/admin/application-configuration", map[string]any{
		"allowUserSignups": "open", "webauthnAttestation": "l3",
		// Pocket ID sends a login code only by mail, so it takes the code only with mail on.
		"smtpEnabled": "true", "smtpHost": "mail.example.com", "smtpPort": "587", "smtpFrom": "id@example.com", "emailLoginCodes": "enabled",
	}, http.StatusOK)
	wrong := apply(right)
	if !slices.Contains(wrong.ManagerClient.Keys, public.KeyID) || wrong.ManagerClient.Replay || len(wrong.SignInClient.Secrets) != 1 ||
		wrong.SignInClient.Secrets[0].Prefix == "" || wrong.SignInClient.Secrets[0].Created == "" {
		t.Errorf("the drifted clients read %+v and %+v", wrong.ManagerClient, wrong.SignInClient)
	}
	values := map[string]string{}
	for _, setting := range wrong.Settings {
		values[setting.Key] = setting.Value
	}
	if values["allowUserSignups"] != "open" || values["emailLoginCodes"] != "enabled" || values["webauthnAttestation"] != "l3" {
		t.Errorf("the changed settings read %v", values)
	}
	said = judged(t, admin.issuer, wrong, kid.Kid)
	for _, want := range []string{
		"finding: HQ's sign-in client: Holds a secret HQ does not use, where it held none before",
		"finding: HQ's manager client: Pocket ID takes a key HQ does not sign with, where it took HQ's key alone before",
		"finding: HQ's manager client: Replay protection is off, where it was on before",
		"finding: Pocket ID's default claim-mapping policy: Agents' access tokens lack the claims their role is read from, which they carried before",
	} {
		if !strings.Contains(said, want) {
			t.Errorf("HQ made of each drift %q, without %q", said, want)
		}
	}
	step(t, started, "each drift staged and read (a key beside the manager's, its Replay protection off, a secret on the sign-in client, the built-in policy default again, signups open, email login codes on, attestation l3); HQ's code: %s",
		strings.ReplaceAll(said, "\n", "; "))

	admin.do("PUT", "/api/admin/clients/"+pocketIDManager, map[string]any{"name": "Severino HQ manager", "isPublic": false, "credentials": registered}, http.StatusOK)
	admin.do("PATCH", "/api/admin/application-configuration", map[string]any{"allowUserSignups": "disabled", "emailLoginCodes": "disabled", "smtpEnabled": "false", "webauthnAttestation": "none"}, http.StatusOK)
}
