package providers

import (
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
	"github.com/google/go-tpm-tools/simulator"
	"github.com/google/go-tpm/tpm2"
	"github.com/google/go-tpm/tpm2/transport"

	"github.com/joeseverino/severino-hq/controller/host"
	"github.com/joeseverino/severino-hq/controller/host/sign"
	"github.com/joeseverino/severino-hq/controller/providers/pocketidapi"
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
			_ = json.NewEncoder(conn).Encode(signer.Serve(client, conn))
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

	credential := func(registered sign.Answer) map[string]any {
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

	client, err := runtime.NewHTTPClient("")
	if err != nil {
		t.Fatal(err)
	}
	r := New(runtime.Environment{ACMEDir: t.TempDir(), ClientKey: "tpm:" + controllerSocket}, supplied(), client)
	grants := map[string]any{
		walkAgent:  map[string]any{"delegated": true, "machine": []any{"view_infrastructure"}},
		walkPublic: map[string]any{"delegated": true, "machine": []any{"view_infrastructure"}},
		walkPhone:  map[string]any{"delegated": true},
	}
	spec := Object{
		"manager": pocketIDManager, "origin": walkOrigin, "issuer": issuer, "resource": resource, "name": "Severino HQ",
		"device": map[string]any{"name": "Own device", "description": "Marks a client as a person's own device"},
		"permissions": map[string]any{
			"view_infrastructure": map[string]any{"name": "View infrastructure", "description": "List hosts"},
			"run_operation":       map[string]any{"name": "Run operation", "description": "Run an operation"},
		},
		"grants": grants,
	}

	before, err := r.runAction(ctx, runtime.ResourceKindPocketIDAPI, "reconcile", spec, nil, true)
	if err != nil {
		t.Fatalf("an apply before the manager is registered: %v", err)
	}
	if status := before.Status.(PocketIDAPIStatus); status.Registered || status.KeyID == "" || len(before.Conditions) != 1 || before.Conditions[0].Type != runtime.ConditionReady {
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
	agent := admin.do("POST", "/api/admin/clients", map[string]any{"id": walkAgent, "name": "Example agent", "isPublic": false}, http.StatusCreated)
	secret, _ := agent["createdSecret"].(map[string]any)
	if secret == nil {
		t.Fatal("Pocket ID made no secret for a client created confidential")
	}
	for _, id := range []string{walkPublic, walkPhone} {
		admin.do("POST", "/api/admin/clients", map[string]any{"id": id, "name": id, "isPublic": true, "callbackURLs": []any{"http://127.0.0.1/callback"}}, http.StatusCreated)
	}
	step(t, started, "registered the manager Public, then Confidential with its credential, and granted it %s As itself", runtime.PocketIDManagerScopes)

	key, err := r.pocketIDManagerKeyOf(pocketIDClaims{origin: walkOrigin, manager: pocketIDManager, issuer: issuer}, false)
	if err != nil {
		t.Fatal(err)
	}
	applied, err := r.runAction(ctx, runtime.ResourceKindPocketIDAPI, "reconcile", spec, Object{"key_id": before.Status.(PocketIDAPIStatus).KeyID}, true)
	if err != nil {
		t.Fatalf("pocketIDReconcile: %v", err)
	}
	status := applied.Status.(PocketIDAPIStatus)
	if !applied.Changed || !status.Registered || !strings.HasPrefix(status.HeldBy, "TPM 2.0") {
		t.Fatalf("the apply answered %+v", applied)
	}
	if kept, _ := os.ReadDir(r.Env.ACMEDir); len(kept) != 0 {
		t.Errorf("the controller kept a key of its own: %v", kept)
	}
	step(t, started, "pocketIDReconcile applied: %s (held by %s)", applied.Message, status.HeldBy)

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
	if !slices.Equal(keysHeld, []string{"own_device", "run_operation", "view_infrastructure"}) {
		t.Errorf("Pocket ID holds permissions %v", keysHeld)
	}
	if api["allowCimdClients"] != true || !slices.Equal(documents, []string{"run_operation", "view_infrastructure"}) {
		t.Errorf("metadata documents admitted %v at %v", api["allowCimdClients"], documents)
	}
	everyone := []string{"run_operation", "view_infrastructure"}
	if delegated, machine := admin.grantOn(apiID, walkAgent, keyOf); !slices.Equal(delegated, everyone) || !slices.Equal(machine, []string{"view_infrastructure"}) {
		t.Errorf("the agent holds %v for people, %v As itself", delegated, machine)
	}
	if delegated, machine := admin.grantOn(apiID, walkPublic, keyOf); !slices.Equal(delegated, everyone) || len(machine) != 0 {
		t.Errorf("the public agent holds %v for people, %v As itself", delegated, machine)
	}
	step(t, started, "read back: permissions %v, metadata documents at %v, the agent's ceiling, the public agent's none As itself", keysHeld, documents)

	// An administrator gives the phone its standing, which HQ never takes.
	admin.do("PUT", "/api/admin/apis/"+apiID+"/clients/"+walkPhone, map[string]any{
		"userDelegatedAccess": true, "userDelegatedPermissionIds": []any{idOf["own_device"], idOf["run_operation"], idOf["view_infrastructure"]},
	}, http.StatusOK)
	held := Object{"key_id": status.KeyID, "registered": true, "granted": []any{walkAgent, walkPhone, walkPublic}}
	again, err := r.runAction(ctx, runtime.ResourceKindPocketIDAPI, "reconcile", spec, held, true)
	if err != nil || again.Changed {
		t.Fatalf("a second apply answered %+v, %v", again, err)
	}
	if public := again.Status.(PocketIDAPIStatus).Public; !slices.Equal(public, []string{walkPhone, walkPublic}) {
		t.Errorf("the public clients reported %v", public)
	}
	step(t, started, "pocketIDReconcile again, a public agent and the phone's standing beside it: %s", again.Message)

	answer, err := client.Request(ctx, issuer+"/api/oidc/token", "POST", nil, url.Values{
		"grant_type": {"client_credentials"}, "client_id": {walkAgent}, "client_secret": {secret["secret"].(string)},
		"resource": {resource}, "scope": {"view_infrastructure"},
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
		Kid string `json:"kid"`
	}
	_ = json.Unmarshal(header, &kid)
	keys := admin.do("GET", "/.well-known/jwks.json", nil, http.StatusOK)
	var jwk []byte
	for _, each := range keys["keys"].([]any) {
		if each.(map[string]any)["kid"] == kid.Kid {
			jwk, _ = json.Marshal(each)
		}
	}
	aud := hq(t, issuer, checkAudience, "WALK_TOKEN="+token.AccessToken, "WALK_JWK="+string(jwk))
	step(t, started, "the agent's token, checked by HQ's tokens.decode against SEVERINO_API_RESOURCE: %s", aud)

	changed := maps.Clone(spec)
	changed["grants"] = map[string]any{walkAgent: map[string]any{"machine": []any{"run_operation"}}, walkPublic: grants[walkPublic]}
	plan, err := r.runAction(ctx, runtime.ResourceKindPocketIDAPI, "reconcile", changed, held, false)
	if err != nil || !plan.Changed {
		t.Fatalf("a plan saw nothing to do: %+v, %v", plan, err)
	}
	if delegated, machine := admin.grantOn(apiID, walkAgent, keyOf); !slices.Equal(delegated, everyone) || !slices.Equal(machine, []string{"view_infrastructure"}) {
		t.Errorf("a plan wrote the agent's grant: %v, %v", delegated, machine)
	}
	if _, err := r.runAction(ctx, runtime.ResourceKindPocketIDAPI, "reconcile", changed, held, true); err != nil {
		t.Fatal(err)
	}
	if delegated, machine := admin.grantOn(apiID, walkPhone, keyOf); !slices.Equal(delegated, []string{"own_device"}) || len(machine) != 0 {
		t.Errorf("the phone, no longer declared, holds %v and %v", delegated, machine)
	}
	step(t, started, "a plan wrote nothing, and the apply took the phone's grant back to its own_device")

	managed, err := r.pocketIDToken(ctx, key, pocketIDManager, issuer)
	if err != nil {
		t.Fatal(err)
	}
	walkReadings(t, started, admin, r.pocketIDAt(issuer, managed), credential(manager))

	reserved := maps.Clone(spec)
	reserved["permissions"] = map[string]any{"openid": map[string]any{"name": "Openid"}}
	_, err = r.runAction(ctx, runtime.ResourceKindPocketIDAPI, "reconcile", reserved, held, true)
	if err == nil || !strings.Contains(err.Error(), "reserved") {
		t.Fatalf("a permission Pocket ID keeps: %v", err)
	}
	step(t, started, "a permission Pocket ID keeps for itself, refused in its words: %v", err)

	minted := signer.Serve(sign.Manager, strings.NewReader(sign.Assertion+"\n")).Assertion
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
		minted := other.Serve(sign.Manager, strings.NewReader(sign.Assertion+"\n")).Assertion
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
	refused, err := r.runAction(ctx, runtime.ResourceKindPocketIDAPI, "reconcile", spec, held, true)
	if err != nil {
		t.Fatal(err)
	}
	if status := refused.Status.(PocketIDAPIStatus); !status.Refused || !status.Registered || len(refused.Conditions) != 1 || refused.Conditions[0].Type != runtime.ConditionDegraded {
		t.Fatalf("a key Pocket ID took and refuses now answered %+v", refused)
	}
	step(t, started, "its credential removed, a key Pocket ID took before reads as a fault: %s", refused.Message)

	code, verifier := authorizationCode(t, admin)
	step(t, started, "a person signed in and Pocket ID issued an authorization code for the sign-in client")
	out := hq(t, issuer, signInExchange, "SEVERINO_CLIENT_KEY=tpm:"+webSocket, "WALK_CODE="+code, "WALK_VERIFIER="+verifier, "WALK_REDIRECT="+walkCallback)
	step(t, started, "HQ's sign-in exchange (HQOIDCAuthenticationBackend.get_token): %s", out)
}

const checkAudience = `
import json, os
import jwt
from django.conf import settings
from hq.platform.application import tokens
claims = tokens.decode(
    os.environ["WALK_TOKEN"], jwt.PyJWK(json.loads(os.environ["WALK_JWK"])),
    audience=settings.SEVERINO_API_RESOURCE, types=tokens.ACCESS_TOKEN_TYPES,
)
print("aud", claims["aud"])
`

const signInExchange = `
import os
from hq.platform.core import outbound_allowed
from hq.platform.core.oidc import HQOIDCAuthenticationBackend
payload = {
    "client_id": os.environ["SEVERINO_OIDC_CLIENT_ID"], "client_secret": None, "grant_type": "authorization_code",
    "code": os.environ["WALK_CODE"], "redirect_uri": os.environ["WALK_REDIRECT"], "code_verifier": os.environ["WALK_VERIFIER"],
}
with outbound_allowed.allowed("oidc"):
    token = HQOIDCAuthenticationBackend().get_token(payload)
print("Pocket ID answered with", ", ".join(sorted(token)))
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

// walkReading is what the manager's read permissions return of Pocket ID's
// own settings: each client's credentials and restrictions, the default
// claim-mapping policy's mappings, and the settings a reader would act on.
type walkReading struct {
	clients  map[string]pocketidapi.ClientWithAllowedGroupsDto
	policy   pocketidapi.ClaimMappingPolicyDto
	settings map[string]pocketidapi.AppConfigVariableDto
}

func readWalk(t *testing.T, client *pocketidapi.ClientWithResponses) walkReading {
	t.Helper()
	ctx := t.Context()
	read := walkReading{clients: map[string]pocketidapi.ClientWithAllowedGroupsDto{}, settings: map[string]pocketidapi.AppConfigVariableDto{}}
	listed, err := json200(client.GETApiAdminClientsWithResponse(ctx, &pocketidapi.GETApiAdminClientsParams{PaginationLimit: new(pocketIDPerPage)}))
	if err != nil {
		t.Fatalf("the clients, with clients:read: %v", err)
	}
	for _, each := range deref(listed.Data) {
		read.clients[each.ID] = each
	}
	policies, err := json200(client.GETApiAdminClaimMappingPoliciesWithResponse(ctx, &pocketidapi.GETApiAdminClaimMappingPoliciesParams{PaginationLimit: new(pocketIDPerPage)}))
	if err != nil {
		t.Fatalf("the claim-mapping policies, with claim-mapping-policies:read: %v", err)
	}
	for _, each := range deref(policies.Data) {
		if each.IsDefault {
			if read.policy, err = json200(client.GETApiAdminClaimMappingPoliciesIDWithResponse(ctx, each.ID)); err != nil {
				t.Fatalf("the default policy: %v", err)
			}
		}
	}
	settings, err := json200(client.GETApiAdminApplicationConfigurationWithResponse(ctx))
	if err != nil {
		t.Fatal(err)
	}
	for _, each := range settings {
		read.settings[each.Key] = each
	}
	return read
}

// credentialOf is a client's one federated credential: its keys and whether
// Pocket ID spends each assertion once.
func credentialOf(t *testing.T, client pocketidapi.ClientWithAllowedGroupsDto) (keys []any, replay bool) {
	t.Helper()
	identities := deref(client.Credentials.FederatedIdentities)
	if len(identities) != 1 {
		t.Fatalf("%s lists %d federated credentials", client.ID, len(identities))
	}
	return deref(identities[0].PublicKeys), deref(identities[0].ReplayProtection)
}

// toAccessToken is whether a policy puts claim, under scope, in access tokens.
func toAccessToken(policy pocketidapi.ClaimMappingPolicyDto, claim, scope string) bool {
	for _, mapping := range deref(policy.ClaimMappings) {
		if mapping.ClaimName == claim && deref(mapping.AccessToken) && slices.Contains(deref(mapping.Scope), scope) {
			return true
		}
	}
	return false
}

// walkReadings reads Pocket ID with the manager's token as it stands, then
// with each drift staged as an administrator would make it.
func walkReadings(t *testing.T, started time.Time, admin walkAdmin, client *pocketidapi.ClientWithResponses, registered map[string]any) {
	t.Helper()
	read := readWalk(t, client)
	keys, replay := credentialOf(t, read.clients[pocketIDManager])
	signInKeys, signInReplay := credentialOf(t, read.clients[walkSignIn])
	if len(keys) != 1 || !replay || len(signInKeys) != 1 || !signInReplay {
		t.Fatalf("the two clients read %d keys, replay %v; %d keys, replay %v", len(keys), replay, len(signInKeys), signInReplay)
	}
	if secrets := deref(read.clients[walkSignIn].Credentials.Secrets); len(secrets) != 0 {
		t.Errorf("the sign-in client reads %d secrets", len(secrets))
	}
	if secrets := deref(read.clients[walkAgent].Credentials.Secrets); len(secrets) != 1 || deref(secrets[0].Prefix) == "" {
		t.Errorf("the agent's secret reads %+v", secrets)
	}
	if read.policy.ID == nil || *read.policy.ID != builtInAPI || toAccessToken(read.policy, "groups", "groups") {
		t.Errorf("the default policy reads %+v", read.policy)
	}
	shown := []string{}
	for _, name := range []string{"allowUserSignups", "emailLoginCodes", "emailLoginCodesForAdmins", "webauthnUserVerification", "webauthnAttestation", "webauthnAllowSyncedPasskeys", "webauthnAuthenticatorAttachment", "deviceLoginEnabled", "autoCreateClientSecret", "cimdUrlAllowlist"} {
		setting, ok := read.settings[name]
		if !ok {
			t.Fatalf("config:read lists no %s", name)
		}
		shown = append(shown, name+"="+setting.Value)
	}
	phone := read.clients[walkPhone]
	step(t, started, "read with the manager's token: %d clients; the manager's and the sign-in's one key each, Replay protection on; the agent's secret by its prefix; the default policy %q, groups in no access token; a client's device code %v, group restriction %v, own policy %q; settings %s",
		len(read.clients), read.policy.Name, phone.DeviceCodeEnabled, phone.IsGroupRestricted, phone.ClaimMappingPolicyID, strings.Join(shown, " "))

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
	admin.do("PUT", "/api/admin/clients/"+walkPhone, map[string]any{
		"name": walkPhone, "isPublic": true, "callbackURLs": []any{"http://127.0.0.1/callback"}, "deviceCodeEnabled": false,
	}, http.StatusOK)
	mappings := []any{}
	for _, mapping := range deref(read.policy.ClaimMappings) {
		if mapping.ClaimName == "groups" || mapping.ClaimName == "email" || mapping.ClaimName == "email_verified" {
			mapping.AccessToken = new(true)
		}
		mappings = append(mappings, mapping)
	}
	admin.do("POST", "/api/admin/claim-mapping-policies", map[string]any{"name": "Example agents", "isDefault": true, "claimMappings": mappings}, http.StatusCreated)
	admin.do("PATCH", "/api/admin/application-configuration", map[string]any{
		"allowUserSignups": "open", "webauthnAttestation": "l3",
		// Pocket ID sends a login code only by mail, so it takes the code only with mail on.
		"smtpEnabled": "true", "smtpHost": "mail.example.com", "smtpPort": "587", "smtpFrom": "id@example.com", "emailLoginCodes": "enabled",
	}, http.StatusOK)

	again := readWalk(t, client)
	keys, replay = credentialOf(t, again.clients[pocketIDManager])
	kids := []string{}
	for _, each := range keys {
		kids = append(kids, fmt.Sprint(each.(map[string]any)["kid"]))
	}
	if len(keys) != 2 || replay || !slices.Contains(kids, public.KeyID) {
		t.Errorf("a stale key beside HQ's and Replay protection off read keys %v, replay %v", kids, replay)
	}
	if again.clients[walkPhone].DeviceCodeEnabled {
		t.Error("device code turned off reads on")
	}
	if deref(again.policy.ID) == builtInAPI || !toAccessToken(again.policy, "groups", "groups") || !toAccessToken(again.policy, "email", "email") || !toAccessToken(again.policy, "email_verified", "email") {
		t.Errorf("the copied default reads %+v", again.policy)
	}
	for name, want := range map[string]string{"allowUserSignups": "open", "emailLoginCodes": "enabled", "webauthnAttestation": "l3"} {
		if got := again.settings[name].Value; got != want {
			t.Errorf("%s set to %s reads %s", name, want, got)
		}
	}
	step(t, started, "each drift staged and read: the manager's %d keys with Replay protection %v, device code %v, the default policy %q putting groups, email and email_verified in access tokens, signups %s, email login codes %s, attestation %s",
		len(keys), replay, again.clients[walkPhone].DeviceCodeEnabled, again.policy.Name, again.settings["allowUserSignups"].Value, again.settings["emailLoginCodes"].Value, again.settings["webauthnAttestation"].Value)

	admin.do("PUT", "/api/admin/clients/"+pocketIDManager, map[string]any{"name": "Severino HQ manager", "isPublic": false, "credentials": registered}, http.StatusOK)
	admin.do("PATCH", "/api/admin/application-configuration", map[string]any{"allowUserSignups": "disabled", "emailLoginCodes": "disabled", "smtpEnabled": "false", "webauthnAttestation": "none"}, http.StatusOK)
}
