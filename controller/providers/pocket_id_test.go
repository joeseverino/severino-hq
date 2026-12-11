package providers

import (
	"encoding/json"
	"maps"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"testing"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// pocketIDFake is Pocket ID v3's admin API for APIs, answering in the shapes
// of its OpenAPI document (apiResponseDto, paginated apiClientAccessDto,
// problemDto): one API at most, its permissions, and each client's grant.
type pocketIDFake struct {
	mu       sync.Mutex
	writes   []string
	token    map[string]string
	api      map[string]any
	clients  map[string]map[string]any
	refusing bool
}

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
		writeJSON(w, http.StatusOK, map[string]any{"access_token": "issued", "token_type": "Bearer", "expires_in": 3600})
	case route == "GET /api/admin/apis":
		data := []any{map[string]any{"id": "builtin", "name": "Pocket ID", "resource": "https://id.example.com/api", "permissions": []any{}}}
		if f.api != nil {
			data = append(data, f.api)
		}
		writeJSON(w, http.StatusOK, map[string]any{"data": data, "pagination": map[string]any{"currentPage": 1, "itemsPerPage": 100, "totalItems": len(data), "totalPages": 1}})
	case route == "POST /api/admin/apis":
		var made map[string]any
		_ = json.NewDecoder(r.Body).Decode(&made)
		f.api = map[string]any{"id": "hq", "name": made["name"], "resource": made["resource"], "permissions": []any{}}
		writeJSON(w, http.StatusCreated, f.api)
	case route == "PUT /api/admin/apis/hq/permissions":
		if f.refusing {
			writeJSON(w, http.StatusBadRequest, map[string]any{
				"title": "Bad Request", "status": 400, "detail": "Invalid permissions", "code": "validation_failed",
				"errors": []any{map[string]any{"field": "permissions[0].key", "code": "reserved", "message": "is reserved"}},
			})
			return
		}
		var body struct {
			Permissions []map[string]any `json:"permissions"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		listed := []any{}
		for _, permission := range body.Permissions {
			permission["id"] = "id-" + permission["key"].(string)
			listed = append(listed, permission)
		}
		f.api["permissions"] = listed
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
		grant["client"] = map[string]any{"id": id, "name": id, "clientType": "public"}
		f.clients[id] = grant
		writeJSON(w, http.StatusOK, grant)
	default:
		writeJSON(w, http.StatusNotFound, map[string]any{"title": "Not Found", "status": 404, "detail": "no route"})
	}
}

func newPocketID(t *testing.T) (*Registry, *pocketIDFake, string) {
	t.Helper()
	fake := &pocketIDFake{clients: map[string]map[string]any{
		// A person's own device, given own_device by an administrator.
		"phone": {"client": map[string]any{"id": "phone"}, "userDelegatedAccess": true, "userDelegatedPermissionIds": []any{"id-own_device"}, "clientAccess": false},
	}}
	server := httptest.NewServer(fake)
	t.Cleanup(server.Close)
	client, err := runtime.NewHTTPClient("")
	if err != nil {
		t.Fatal(err)
	}
	r := New(runtime.Environment{}, supplied(oauthConnection(runtime.ConnectionProviderPocketID, "manager", "hq-manager", "synthetic")), client)
	return r, fake, server.URL
}

func pocketIDSpec(issuer string, grants ...any) Object {
	return Object{
		"connection_ref": "manager", "issuer": issuer, "resource": "https://hq.example.com/api/v2/", "name": "Severino HQ", "device": "own_device",
		"permissions": []any{
			map[string]any{"key": "view_infrastructure", "name": "View infrastructure", "description": "List hosts"},
			map[string]any{"key": "own_device", "name": "Own device", "description": "Marks a client as a person's own device"},
		},
		"grants": grants,
	}
}

func grantOf(f *pocketIDFake, id string) (delegated, machine []string) {
	held := f.clients[id]
	for _, field := range []struct {
		name string
		into *[]string
	}{{"userDelegatedPermissionIds", &delegated}, {"clientPermissionIds", &machine}} {
		for _, each := range asList(held[field.name]) {
			*field.into = append(*field.into, each.(string))
		}
		slices.Sort(*field.into)
	}
	return delegated, machine
}

func asList(value any) []any {
	list, _ := value.([]any)
	return list
}

// Applied to a Pocket ID with no API of HQ's, the reconcile makes it, lists
// the declared permissions, grants each declared client and reports what
// Pocket ID accepted. The token is asked for Pocket ID's own API with the
// two scopes the manager needs.
func TestPocketIDReconcileMakesTheAPIAndGrants(t *testing.T) {
	r, fake, issuer := newPocketID(t)
	agent := map[string]any{"client_id": "agent", "delegated": true, "machine": []any{"view_infrastructure"}}

	result, err := r.runAction(t.Context(), runtime.ResourceKindPocketIDAPI, "reconcile", pocketIDSpec(issuer, agent), nil, true)
	if err != nil {
		t.Fatal(err)
	}
	if fake.token["grant_type"] != "client_credentials" || fake.token["resource"] != issuer+"/api" || fake.token["scope"] != "apis:read apis:write" {
		t.Errorf("token request %v", fake.token)
	}
	status := result.Status.(PocketIDAPIStatus)
	if !result.Changed || !slices.Equal(status.Accepted, []string{"own_device", "view_infrastructure"}) || !slices.Equal(status.Granted, []string{"agent"}) {
		t.Fatalf("result %+v", result)
	}
	delegated, machine := grantOf(fake, "agent")
	if !slices.Equal(delegated, []string{"id-view_infrastructure"}) || !slices.Equal(machine, []string{"id-view_infrastructure"}) {
		t.Errorf("agent granted %v as people, %v as itself", delegated, machine)
	}
	if fake.clients["phone"]["userDelegatedAccess"] != true {
		t.Error("a device HQ never granted lost its standing")
	}
}

// Applying what already holds writes nothing; a plan never writes, and says
// what applying would change.
func TestPocketIDReconcileIsIdempotentAndPlansWithoutWriting(t *testing.T) {
	r, fake, issuer := newPocketID(t)
	agent := map[string]any{"client_id": "agent", "delegated": true}
	spec := pocketIDSpec(issuer, agent)
	if _, err := r.runAction(t.Context(), runtime.ResourceKindPocketIDAPI, "reconcile", spec, nil, true); err != nil {
		t.Fatal(err)
	}
	writes := len(fake.writes)
	again, err := r.runAction(t.Context(), runtime.ResourceKindPocketIDAPI, "reconcile", spec, Object{"granted": []any{"agent"}}, true)
	if err != nil || again.Changed || len(fake.writes) != writes {
		t.Fatalf("a second apply wrote: %v %+v %v", err, again, fake.writes[writes:])
	}
	spec["grants"] = []any{map[string]any{"client_id": "agent", "machine": []any{"view_infrastructure"}}}
	plan, err := r.runAction(t.Context(), runtime.ResourceKindPocketIDAPI, "reconcile", spec, Object{"granted": []any{"agent"}}, false)
	if err != nil || !plan.Changed || len(fake.writes) != writes {
		t.Fatalf("a plan wrote or saw nothing to do: %v %+v", err, plan)
	}
}

// A client the last apply granted and the declaration no longer names keeps
// only own_device, which an administrator gave; HQ never takes it away.
func TestPocketIDReconcileRevokesAClientNoLongerDeclared(t *testing.T) {
	r, fake, issuer := newPocketID(t)
	phone := map[string]any{"client_id": "phone", "delegated": true}
	if _, err := r.runAction(t.Context(), runtime.ResourceKindPocketIDAPI, "reconcile", pocketIDSpec(issuer, phone), nil, true); err != nil {
		t.Fatal(err)
	}
	if delegated, _ := grantOf(fake, "phone"); !slices.Equal(delegated, []string{"id-own_device", "id-view_infrastructure"}) {
		t.Fatalf("phone granted %v", delegated)
	}
	result, err := r.runAction(t.Context(), runtime.ResourceKindPocketIDAPI, "reconcile", pocketIDSpec(issuer), Object{"granted": []any{"phone"}}, true)
	if err != nil {
		t.Fatal(err)
	}
	if delegated, machine := grantOf(fake, "phone"); !slices.Equal(delegated, []string{"id-own_device"}) || len(machine) != 0 {
		t.Errorf("revoked phone still holds %v and %v", delegated, machine)
	}
	if granted := result.Status.(PocketIDAPIStatus).Granted; len(granted) != 0 {
		t.Errorf("granted %v", granted)
	}
}

// A refusal reaches the operator in Pocket ID's own RFC 9457 words, each
// refused field named.
func TestPocketIDRefusalSaysPocketIDsWords(t *testing.T) {
	r, fake, issuer := newPocketID(t)
	fake.refusing = true

	_, err := r.runAction(t.Context(), runtime.ResourceKindPocketIDAPI, "reconcile", pocketIDSpec(issuer), nil, true)
	if err == nil || !strings.Contains(err.Error(), "Invalid permissions; permissions[0].key is reserved (validation_failed)") {
		t.Fatalf("refusal %v", err)
	}
}
