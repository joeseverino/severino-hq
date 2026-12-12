package providers

import (
	"bufio"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/mldsa"
	crand "crypto/rand"
	"encoding/base64"
	"encoding/json"
	"maps"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	jose "github.com/go-jose/go-jose/v4"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// pocketIDFake is Pocket ID v3's admin API for APIs, answering in the shapes
// of its OpenAPI document (apiResponseDto, paginated apiClientAccessDto,
// problemDto), and its token endpoint, which takes the manager's client
// assertion only as backend/internal/oidc/federated_client_auth.go verifies
// one: for the client registered by that id, signed by a key it pins, issued
// by the URL its federated credential names (its form takes no other) and
// subject the client, for Pocket ID, unexpired and never replayed. It stands
// in only for what the walk against the real release (pocket_id_walk_test.go)
// cannot stage: a controller's own key file, a signer that refuses, and
// clients made from metadata documents.
type pocketIDFake struct {
	mu     sync.Mutex
	issuer string
	writes []string
	token  map[string]string
	api    map[string]any
	// pinned is the public keys the operator registered on the manager client.
	pinned  []map[string]any
	jtis    map[string]bool
	clients map[string]map[string]any
	// allowlist is CIMD_URL_ALLOWLIST, the metadata documents Pocket ID admits.
	allowlist []string
}

const (
	pocketIDManager = "severino-hq-manager"
	// pocketIDOrigin is HQ's address, the Issuer its manager's credential names.
	pocketIDOrigin = "https://hq.example.com"
)

func (f *pocketIDFake) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	f.mu.Lock()
	defer f.mu.Unlock()
	route := r.Method + " " + r.URL.Path
	if r.Method != http.MethodGet && route != "POST /api/oidc/token" {
		f.writes = append(f.writes, route)
	}
	if route != "POST /api/oidc/token" && r.Header.Get("Authorization") != "Bearer issued" {
		writeJSON(w, http.StatusUnauthorized, map[string]any{"title": "Unauthorized", "status": 401, "detail": "no token"})
		return
	}
	switch {
	case route == "POST /api/oidc/token":
		_ = r.ParseForm()
		f.token = map[string]string{}
		for key := range r.PostForm {
			f.token[key] = r.PostForm.Get(key)
		}
		if f.token["client_assertion_type"] != pocketIDAssertionType || !f.verifies(f.token["client_id"], f.token["client_assertion"]) {
			writeJSON(w, http.StatusUnauthorized, map[string]any{"error": "invalid_client"})
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"access_token": "issued", "token_type": "Bearer", "expires_in": 3600})
	case route == "GET /api/admin/application-configuration":
		allowlist, _ := json.Marshal(f.allowlist)
		writeJSON(w, http.StatusOK, []any{
			map[string]any{"key": "smtpPassword", "type": "string", "value": "XXXXXXXXXX", "isPublic": false, "envOverride": false},
			map[string]any{"key": "cimdUrlAllowlist", "type": "string", "value": string(allowlist), "isPublic": false, "envOverride": true},
		})
	// The reads beside each apply, which the walk holds; here they find no
	// client and Pocket ID's own default policy.
	case route == "GET /api/admin/clients":
		writeJSON(w, http.StatusOK, map[string]any{"data": []any{}, "pagination": map[string]any{"currentPage": 1, "itemsPerPage": 100, "totalItems": 0, "totalPages": 1}})
	case route == "GET /api/admin/claim-mapping-policies":
		builtIn := map[string]any{"id": "built-in", "name": "Built-in Policy", "isDefault": true}
		writeJSON(w, http.StatusOK, map[string]any{"data": []any{builtIn}, "pagination": map[string]any{"currentPage": 1, "itemsPerPage": 100, "totalItems": 1, "totalPages": 1}})
	case route == "GET /api/admin/claim-mapping-policies/built-in":
		writeJSON(w, http.StatusOK, map[string]any{"id": "built-in", "name": "Built-in Policy", "isDefault": true, "claimMappings": []any{}})
	case route == "GET /api/admin/apis":
		data := []any{}
		if f.api != nil {
			data = append(data, f.api)
		}
		writeJSON(w, http.StatusOK, map[string]any{"data": data, "pagination": map[string]any{"currentPage": 1, "itemsPerPage": 100, "totalItems": len(data), "totalPages": 1}})
	case route == "POST /api/admin/apis":
		var made map[string]any
		_ = json.NewDecoder(r.Body).Decode(&made)
		// Stored without a trailing slash (backend/internal/api/service.go, Create).
		f.api = map[string]any{"id": "hq", "name": made["name"], "resource": strings.TrimRight(made["resource"].(string), "/"), "permissions": []any{}}
		writeJSON(w, http.StatusCreated, f.api)
	case route == "PUT /api/admin/apis/hq/permissions":
		var body struct {
			Permissions []map[string]any `json:"permissions"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		// A kept key keeps its metadata-document standing; a new one has none.
		admitted := map[string]any{}
		for _, permission := range asList(f.api["permissions"]) {
			admitted[permission.(map[string]any)["id"].(string)] = permission.(map[string]any)["allowedForCimdClients"]
		}
		listed := []any{}
		for _, permission := range body.Permissions {
			permission["id"] = "id-" + permission["key"].(string)
			permission["allowedForCimdClients"] = admitted[permission["id"].(string)] == true
			listed = append(listed, permission)
		}
		f.api["permissions"] = listed
		writeJSON(w, http.StatusOK, f.api)
	case route == "PUT /api/admin/apis/hq/cimd-access":
		var body struct {
			Enabled       bool     `json:"enabled"`
			PermissionIDs []string `json:"permissionIds"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		for _, permission := range asList(f.api["permissions"]) {
			permission.(map[string]any)["allowedForCimdClients"] = slices.Contains(body.PermissionIDs, permission.(map[string]any)["id"].(string))
		}
		f.api["allowCimdClients"] = body.Enabled
		writeJSON(w, http.StatusOK, f.api)
	case route == "GET /api/admin/apis/hq/clients":
		data := []any{}
		for _, id := range slices.Sorted(maps.Keys(f.clients)) {
			data = append(data, f.clients[id])
		}
		writeJSON(w, http.StatusOK, map[string]any{"data": data, "pagination": map[string]any{"currentPage": 1, "itemsPerPage": 100, "totalItems": len(data), "totalPages": 1}})
	case strings.HasPrefix(route, "PUT /api/admin/apis/hq/clients/"):
		id := strings.TrimPrefix(r.URL.Path, "/api/admin/apis/hq/clients/")
		var grant map[string]any
		_ = json.NewDecoder(r.Body).Decode(&grant)
		client, _ := f.clients[id]["client"].(map[string]any)
		if client == nil {
			client = map[string]any{"id": id, "name": id, "clientType": "oidc", "isPublic": false}
		}
		// A public client cannot use client credentials, so its grant As itself
		// is dropped (backend/internal/api/service.go, ChangeAPIClientAccess).
		if client["isPublic"] == true {
			grant["clientAccess"], grant["clientPermissionIds"] = false, []any{}
		}
		grant["client"] = client
		f.clients[id] = grant
		writeJSON(w, http.StatusOK, grant)
	default:
		writeJSON(w, http.StatusNotFound, map[string]any{"title": "Not Found", "status": 404, "detail": "no route"})
	}
}

// verifies checks a client assertion with crypto/mldsa itself, against the
// ML-DSA-65 keys the manager client pins, as RFC 9964 encodes them: the
// controller's own key file's. The walk holds the TPM's EC keys.
func (f *pocketIDFake) verifies(clientID, assertion string) bool {
	parts := strings.Split(assertion, ".")
	if clientID != pocketIDManager || len(parts) != 3 {
		return false
	}
	payload, _ := base64.RawURLEncoding.DecodeString(parts[1])
	signature, _ := base64.RawURLEncoding.DecodeString(parts[2])
	var claims struct {
		Issuer   string `json:"iss"`
		Subject  string `json:"sub"`
		Audience any    `json:"aud"`
		Expiry   int64  `json:"exp"`
		ID       string `json:"jti"`
	}
	if json.Unmarshal(payload, &claims) != nil || claims.Issuer != pocketIDOrigin || claims.Subject != pocketIDManager ||
		!audienceIs(claims.Audience, f.issuer) || time.Unix(claims.Expiry, 0).Before(time.Now()) || f.jtis[claims.ID] {
		return false
	}
	for _, jwk := range f.pinned {
		encoded, _ := base64.RawURLEncoding.DecodeString(jwk["pub"].(string))
		public, err := mldsa.NewPublicKey(mldsa.MLDSA65(), encoded)
		if err == nil && jwk["alg"] == "ML-DSA-65" && mldsa.Verify(public, []byte(parts[0]+"."+parts[1]), signature, nil) == nil {
			f.jtis[claims.ID] = true
			return true
		}
	}
	return false
}

// audienceIs is whether a JWT's aud, one string or a list (RFC 7519 4.1.3),
// names issuer alone.
func audienceIs(aud any, issuer string) bool {
	if list, ok := aud.([]any); ok && len(list) == 1 {
		aud = list[0]
	}
	return aud == issuer
}

// pin registers a public key on the manager client, as the operator does by hand.
func (f *pocketIDFake) pin(t *testing.T, public string) {
	t.Helper()
	var jwk map[string]any
	if err := json.Unmarshal([]byte(public), &jwk); err != nil {
		t.Fatalf("the public key is no JWK: %v", err)
	}
	if _, private := jwk["priv"]; private {
		t.Fatal("the public key carries its private half")
	}
	f.pinned = append(f.pinned, jwk)
}

func newPocketID(t *testing.T) (*Registry, *pocketIDFake, string) {
	t.Helper()
	fake := &pocketIDFake{jtis: map[string]bool{}, clients: map[string]map[string]any{
		// A person's own device, given own_device by an administrator.
		"phone": {"client": map[string]any{"id": "phone"}, "userDelegatedAccess": true, "userDelegatedPermissionIds": []any{"id-own_device"}, "clientAccess": false},
	}}
	server := httptest.NewServer(fake)
	t.Cleanup(server.Close)
	fake.issuer = server.URL
	client, err := runtime.NewHTTPClient("")
	if err != nil {
		t.Fatal(err)
	}
	return New(runtime.Environment{ACMEDir: t.TempDir(), ClientKey: "file"}, supplied(), client), fake, server.URL
}

// registered is a controller whose key the operator registered: its first
// apply makes the key and reports it, and the operator pins it.
func registered(t *testing.T) (*Registry, *pocketIDFake, string) {
	t.Helper()
	r, fake, issuer := newPocketID(t)
	first, err := r.runAction(t.Context(), runtime.ResourceKindPocketIDAPI, "reconcile", pocketIDSpec(issuer), nil, true)
	if err != nil {
		t.Fatal(err)
	}
	fake.pin(t, first.Status.(PocketIDAPIStatus).PublicKey)
	return r, fake, issuer
}

func pocketIDSpec(issuer string) Object {
	return Object{
		"manager": pocketIDManager, "origin": pocketIDOrigin, "issuer": issuer, "resource": "https://hq.example.com/api", "name": "Severino HQ",
		"device":      map[string]any{"name": "Own device", "description": "Marks a client as a person's own device"},
		"permissions": map[string]any{"view_infrastructure": map[string]any{"name": "View infrastructure", "description": "List hosts"}},
	}
}

// Before the operator registers it, the first apply makes the key, reports
// its public half as a step not yet taken, never a fault, and writes nothing; a plan
// makes no key. Once registered, the same key signs, and a second key never
// appears.
func TestPocketIDKeyIsMadeOnceAndWaitsForRegistration(t *testing.T) {
	r, fake, issuer := newPocketID(t)
	plan, err := r.runAction(t.Context(), runtime.ResourceKindPocketIDAPI, "reconcile", pocketIDSpec(issuer), nil, false)
	if err != nil || plan.Status.(PocketIDAPIStatus).KeyID != "" {
		t.Fatalf("a plan made a key: %v %+v", err, plan)
	}
	first, err := r.runAction(t.Context(), runtime.ResourceKindPocketIDAPI, "reconcile", pocketIDSpec(issuer), nil, true)
	if err != nil {
		t.Fatal(err)
	}
	status := first.Status.(PocketIDAPIStatus)
	if status.Registered || status.KeyID == "" || len(first.Conditions) != 1 || first.Conditions[0].Type != runtime.ConditionReady || len(fake.writes) != 0 {
		t.Fatalf("unregistered apply %+v wrote %v", first, fake.writes)
	}
	fake.pin(t, status.PublicKey)
	result, err := r.runAction(t.Context(), runtime.ResourceKindPocketIDAPI, "reconcile", pocketIDSpec(issuer), Object{"key_id": status.KeyID}, true)
	if err != nil {
		t.Fatal(err)
	}
	if after := result.Status.(PocketIDAPIStatus); !after.Registered || after.KeyID != status.KeyID || !result.Changed {
		t.Fatalf("registered apply %+v", result)
	}
	if fake.token["client_id"] != pocketIDManager || fake.token["client_secret"] != "" {
		t.Errorf("token request %v", fake.token)
	}
}

// tpmSigner is root's `hq-host sign --serve controller` as the controller
// reaches it: one request word on a Unix socket, one line of JSON back: the
// registration of a P-384 key, as the production TPM holds, for
// whatever subject the host's configuration names.
type tpmSigner struct {
	mu       sync.Mutex
	public   jose.JSONWebKey
	subject  string
	refused  string
	listener net.Listener
}

func newTPMSigner(t *testing.T, issuer string) (*tpmSigner, string) {
	t.Helper()
	dir, err := os.MkdirTemp("/tmp", "signer")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	key, err := ecdsa.GenerateKey(elliptic.P384(), crand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	s := &tpmSigner{subject: pocketIDManager}
	s.public = jose.JSONWebKey{Key: key.Public(), KeyID: "example-kid", Algorithm: string(jose.ES384), Use: "sig"}
	path := filepath.Join(dir, "sign.sock")
	s.listener, err = new(net.ListenConfig).Listen(t.Context(), "unix", path)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { s.listener.Close() })
	go func() {
		for {
			conn, err := s.listener.Accept()
			if err != nil {
				return
			}
			// Each request reads the registration first, which is all these cases reach.
			_, _ = bufio.NewReader(conn).ReadString('\n')
			s.mu.Lock()
			answer := s.answer(issuer)
			s.mu.Unlock()
			_ = json.NewEncoder(conn).Encode(answer)
			conn.Close()
		}
	}()
	return s, path
}

func (s *tpmSigner) answer(issuer string) map[string]any {
	if s.refused != "" {
		return map[string]any{"refused": s.refused, "command": "hq-host sign --renew controller"}
	}
	encoded, _ := s.public.MarshalJSON()
	return map[string]any{"issuer": pocketIDOrigin, "subject": s.subject, "audience": issuer, "key": json.RawMessage(encoded), "held_by": "TPM 2.0 MSFT"}
}

// A key the host's signer cannot use, or one it signs for another client
// with, leaves Pocket ID as it was and says the command on the host that
// fixes it; a controller told nothing of its key signs nothing. The walk
// (pocket_id_walk_test.go) holds the signer's assertions Pocket ID takes.
func TestAManagerKeyTheHostsSignerCannotUseIsSaidWithItsFix(t *testing.T) {
	r, fake, issuer := newPocketID(t)
	signer, socket := newTPMSigner(t, issuer)
	r.Env.ClientKey = "tpm:" + socket

	signer.mu.Lock()
	signer.subject = "example-sign-in"
	signer.mu.Unlock()
	if other, err := r.runAction(t.Context(), runtime.ResourceKindPocketIDAPI, "reconcile", pocketIDSpec(issuer), nil, true); err != nil ||
		!strings.Contains(other.Status.(PocketIDAPIStatus).Unusable, "example-sign-in") {
		t.Errorf("a signer signing as another client: %+v, %v", other, err)
	}
	signer.mu.Lock()
	signer.refused = "this host's TPM no longer loads HQ's controller key"
	signer.mu.Unlock()
	unusable, err := r.runAction(t.Context(), runtime.ResourceKindPocketIDAPI, "reconcile", pocketIDSpec(issuer), nil, true)
	if err != nil {
		t.Fatal(err)
	}
	if held := unusable.Status.(PocketIDAPIStatus); held.KeyCommand != "hq-host sign --renew controller" || held.Registered || unusable.Conditions[0].Type != runtime.ConditionDegraded || len(fake.writes) != 0 {
		t.Errorf("a key the TPM no longer loads: %+v", unusable)
	}

	r.Env.ClientKey = ""
	if _, err := r.runAction(t.Context(), runtime.ResourceKindPocketIDAPI, "reconcile", pocketIDSpec(issuer), nil, true); err == nil {
		t.Error("a controller told nothing of its key signed")
	}
}

// Each client the controller signs for holds a key of its own.
func TestPocketIDKeyIsPerClient(t *testing.T) {
	r, _, issuer := newPocketID(t)
	manager, err := r.pocketIDKey(issuer, pocketIDManager, true)
	if err != nil {
		t.Fatal(err)
	}
	other, err := r.pocketIDKey(issuer, "hq-sign-in", true)
	if err != nil {
		t.Fatal(err)
	}
	again, err := r.pocketIDKey(issuer, pocketIDManager, false)
	if err != nil || manager.Equal(other) || !manager.Equal(again) {
		t.Fatal("a client's key is shared or not kept")
	}
}

func asList(value any) []any {
	list, _ := value.([]any)
	return list
}

// admittedForDocuments is what Pocket ID lets every metadata-document client
// ask for, by permission id, and whether it admits them at all.
func admittedForDocuments(f *pocketIDFake) ([]string, bool) {
	admitted := []string{}
	for _, permission := range asList(f.api["permissions"]) {
		if permission.(map[string]any)["allowedForCimdClients"] == true {
			admitted = append(admitted, permission.(map[string]any)["id"].(string))
		}
	}
	slices.Sort(admitted)
	return admitted, f.api["allowCimdClients"] == true
}

// Agents named by a Client ID Metadata Document may ask for every permission
// but own_device, one a release adds included in the apply that lists it, so
// a sign-in asking for what HQ advertises is never refused; the documents
// Pocket ID's allowlist names, and the name each agent made from one gives
// itself, are reported beside it.
func TestPocketIDAdmitsMetadataDocumentAgentsAtEveryPermissionButTheDevice(t *testing.T) {
	r, fake, issuer := registered(t)
	document := "https://claude.example.com/oauth/client-metadata"
	fake.allowlist = []string{document}
	// The client Pocket ID made from the document at its first sign-in, as
	// its API's client list shows one (apiClientAccessDto, v3.0.0).
	fake.clients[document] = map[string]any{
		"client":            map[string]any{"id": document, "name": "Example Agent", "clientType": "cimd", "isPublic": true},
		"cimdGrantedAccess": true, "userDelegatedAccess": false, "clientAccess": false,
	}
	result, err := r.runAction(t.Context(), runtime.ResourceKindPocketIDAPI, "reconcile", pocketIDSpec(issuer), nil, true)
	if err != nil {
		t.Fatal(err)
	}
	status := result.Status.(PocketIDAPIStatus)
	if admitted, on := admittedForDocuments(fake); !on || !slices.Equal(admitted, []string{"id-view_infrastructure"}) || !status.Documents {
		t.Fatalf("metadata-document agents admitted %v (%v), reported %v", admitted, on, status.Documents)
	}
	if !slices.Equal(status.Allowlisted, fake.allowlist) {
		t.Errorf("reported the allowlist as %v", status.Allowlisted)
	}
	if !maps.Equal(status.Names, map[string]string{document: "Example Agent"}) {
		t.Errorf("named the document agents %v", status.Names)
	}
	spec := pocketIDSpec(issuer)
	spec["permissions"].(map[string]any)["manage_dns"] = map[string]any{"name": "Manage dns"}
	if _, err := r.runAction(t.Context(), runtime.ResourceKindPocketIDAPI, "reconcile", spec, nil, true); err != nil {
		t.Fatal(err)
	}
	if admitted, _ := admittedForDocuments(fake); !slices.Equal(admitted, []string{"id-manage_dns", "id-view_infrastructure"}) {
		t.Errorf("after a release, metadata-document agents may ask for %v", admitted)
	}
}

// What Pocket ID holds for a registered client HQ declares nothing for is
// reported in HQ's terms, for HQ to adopt, and left as it is: never a
// metadata-document client, and never one holding only own_device.
func TestPocketIDReportsTheGrantsHQDeclaresNothingFor(t *testing.T) {
	r, fake, issuer := registered(t)
	access := func(id, clientType string, delegated, machine []string) map[string]any {
		return map[string]any{
			"client":              map[string]any{"id": id, "name": id, "clientType": clientType},
			"userDelegatedAccess": len(delegated) > 0, "userDelegatedPermissionIds": delegated,
			"clientAccess": len(machine) > 0, "clientPermissionIds": machine,
		}
	}
	fake.clients["example-phone"] = access("example-phone", "registered", []string{"id-own_device", "id-view_infrastructure"}, nil)
	fake.clients["example-sync"] = access("example-sync", "registered", nil, []string{"id-view_infrastructure"})
	fake.clients["example-device"] = access("example-device", "registered", []string{"id-own_device"}, nil)
	fake.clients["https://agent.example.com/meta"] = access("https://agent.example.com/meta", "cimd", []string{"id-view_infrastructure"}, nil)
	before, _ := json.Marshal(fake.clients)
	result, err := r.runAction(t.Context(), runtime.ResourceKindPocketIDAPI, "reconcile", pocketIDSpec(issuer), nil, true)
	if err != nil {
		t.Fatal(err)
	}
	want := map[string]runtime.PocketIDAPIStatusPocketIDGrant{
		"example-phone": {Delegated: true, Machine: []string{}},
		"example-sync":  {Machine: []string{"view_infrastructure"}},
	}
	got := result.Status.(PocketIDAPIStatus).Undeclared
	if !maps.EqualFunc(got, want, func(a, b runtime.PocketIDAPIStatusPocketIDGrant) bool {
		return a.Delegated == b.Delegated && slices.Equal(a.Machine, b.Machine)
	}) {
		t.Fatalf("reported %+v", got)
	}
	if after, _ := json.Marshal(fake.clients); string(after) != string(before) {
		t.Errorf("rewrote a grant HQ declares nothing for: %s", after)
	}
}

// A Pocket ID listing is read to its last page, no further than its reader
// takes it, and refused when longer than HQ reads.
func TestPocketIDListingIsReadPageByPage(t *testing.T) {
	read := 0
	listing := func(pages int) func(page, limit *int) ([]string, int, error) {
		return func(page, _ *int) ([]string, int, error) {
			read++
			return []string{strconv.Itoa(*page)}, pages, nil
		}
	}
	if all, err := pocketIDByID("items", strings.Clone, listing(3)); err != nil || len(all) != 3 {
		t.Errorf("a listing of three pages read as %v, %v", all, err)
	}
	read = 0
	for _, err := range pocketIDPaged("items", listing(3)) {
		if err != nil {
			t.Fatal(err)
		}
		break
	}
	if read != 1 {
		t.Errorf("a reader that took the first item had %d pages read", read)
	}
	if _, err := pocketIDByID("items", strings.Clone, listing(pocketIDMaxPages+1)); err == nil {
		t.Error("a listing longer than HQ reads was taken")
	}
}
