package providers

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"iter"
	"maps"
	"net/http"
	"net/url"
	"slices"
	"strings"
	"time"

	"github.com/joeseverino/severino-hq/controller/providers/pocketidapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// HQ's own API in Pocket ID (pocket_id.api), written as HQ declares it: its
// permission list, what agents named by a Client ID Metadata Document may ask
// for, and its other agents' grants. HQ writes them as its manager
// client, which the operator registers once by hand and which proves itself
// with the controller's own key (pocket_id_key.go), never the sign-in client
// or a secret, and its token is asked for Pocket ID's API with the scopes HQ
// declares (PocketIDScope) alone. Pocket ID refuses this client the grants of
// its own API (protectBuiltInAPI), so HQ can reach only its own. The callback
// URLs of a sign-in proxy's client are written with a token of their own.

const (
	// Pocket ID answers at most this many items a page.
	pocketIDPerPage  = 100
	pocketIDMaxPages = 50
)

// pocketIDPaged is each item of a Pocket ID listing of what, read a page at a
// time only as far as the caller takes it. fetch reads one page and says the
// listing's total pages.
func pocketIDPaged[T any](what string, fetch func(page, limit *int) ([]T, int, error)) iter.Seq2[T, error] {
	return func(yield func(T, error) bool) {
		for page := 1; page <= pocketIDMaxPages; page++ {
			items, pages, err := fetch(new(page), new(pocketIDPerPage))
			if err != nil {
				yield(*new(T), err)
				return
			}
			for _, item := range items {
				if !yield(item, nil) {
					return
				}
			}
			if page >= pages {
				return
			}
		}
		yield(*new(T), &ProviderError{Message: fmt.Sprintf("Pocket ID lists more than %d pages of %s", pocketIDMaxPages, what)})
	}
}

// pocketIDByID is every item of a Pocket ID listing of what, by its id.
func pocketIDByID[T any](what string, id func(T) string, fetch func(page, limit *int) ([]T, int, error)) (map[string]T, error) {
	byID := map[string]T{}
	for item, err := range pocketIDPaged(what, fetch) {
		if err != nil {
			return nil, err
		}
		byID[id(item)] = item
	}
	return byID, nil
}

func (r *Registry) admitPocketID() {
	act(r, runtime.ActionPocketIDAPIReconcile, r.pocketIDReconcile)
}

// pocketIDProblem is Pocket ID's RFC 9457 answer to a refused request
// (backend/internal/dto/problem_dto.go at v3.3.0): code names the problem,
// and errors each field it refused.
type pocketIDProblem struct {
	Detail string `json:"detail"`
	Code   string `json:"code"`
	Errors []struct {
		Field   string `json:"field"`
		Message string `json:"message"`
	} `json:"errors"`
}

// pocketIDSaid is a refusal in Pocket ID's own words: its detail, each field
// it refused, and its code.
func pocketIDSaid(body []byte) string {
	var problem pocketIDProblem
	if json.Unmarshal(body, &problem) != nil || problem.Detail == "" {
		return ""
	}
	var said strings.Builder
	said.WriteString(problem.Detail)
	for _, field := range problem.Errors {
		said.WriteString("; " + field.Field + " " + field.Message)
	}
	if problem.Code != "" {
		said.WriteString(" (" + problem.Code + ")")
	}
	return said.String()
}

// pocketIDAt is the generated client for Pocket ID at issuer, sending token
// as its bearer.
func (r *Registry) pocketIDAt(issuer, token string) *pocketidapi.ClientWithResponses {
	doer := vendorDoer{r: r, vendor: "Pocket ID", said: pocketIDSaid, headers: map[string]string{"Authorization": "Bearer " + token}}
	return &pocketidapi.ClientWithResponses{ClientInterface: &pocketidapi.API{Server: issuer + "/", Client: doer}}
}

// errPocketIDUnregistered is Pocket ID refusing the manager's assertion: no
// client registered by that id holds the key that signed it.
var errPocketIDUnregistered = errors.New("HQ's key is not one Pocket ID takes")

// errPocketIDUnpermitted is Pocket ID refusing a token of a scope the manager
// does not hold.
var errPocketIDUnpermitted = errors.New("HQ's manager client lacks a permission in Pocket ID")

// pocketIDToken is a client-credentials token for scope on Pocket ID's own
// API, read once a sweep, the manager client proved by an assertion signed
// with the manager's key (pocketIDManagerKey), never a secret.
func (r *Registry) pocketIDToken(ctx context.Context, key pocketIDManagerKey, manager, issuer string, scope runtime.PocketIDScope) (string, error) {
	needs := fmt.Sprintf("the client %s must hold %s As itself on Pocket ID's API", manager, scope)
	token, err := r.clientCredentials(ctx, "Pocket ID", issuer+" "+manager+" "+string(scope), issuer+"/api/oidc/token", needs, pocketIDSaid, func() (url.Values, error) {
		assertion, err := key.assertion(ctx, r.Now())
		return url.Values{
			"client_id":             {manager},
			"client_assertion_type": {pocketIDAssertionType},
			"client_assertion":      {assertion},
			"resource":              {issuer + "/api"},
			"scope":                 {string(scope)},
		}, err
	})
	// An unknown client or key is invalid_client, 401 (RFC 6749 5.2).
	if httpStatus(err) == http.StatusUnauthorized {
		return "", errPocketIDUnregistered
	}
	// The token endpoint refuses in the form of RFC 6749 5.2, never in problem JSON.
	var said struct {
		Error string `json:"error"`
	}
	if refused := refusedBy(err); refused != nil && json.Unmarshal(refused.Body, &said) == nil && said.Error == "invalid_scope" {
		return "", errPocketIDUnpermitted
	}
	return token, err
}

// pocketIDCallbacks makes each client's callback URLs the declared list where
// they differ, with a token that may write clients and nothing else, and is
// the clients it wrote. Without that permission it writes nothing, which it
// says only where a declared address is missing. Only a client that holds a
// sign-in proxy's addresses and no other is written, whatever was declared, so
// the web process can move no other client's sign-in.
func (r *Registry) pocketIDCallbacks(ctx context.Context, key pocketIDManagerKey, spec runtime.PocketIDAPISpec, clients map[string]pocketidapi.ClientWithAllowedGroupsDto) (wrote []string, unpermitted bool, err error) {
	declared := runtime.CallbacksFrom(ctx)
	for _, id := range slices.Sorted(maps.Keys(declared)) {
		want, held := slices.Sorted(slices.Values(declared[id])), slices.Sorted(slices.Values(deref(clients[id].CallbackURLs)))
		if len(held) == 0 || slices.Equal(held, want) || slices.ContainsFunc(slices.Concat(held, want), otherSignIn) {
			continue
		}
		token, err := r.pocketIDToken(ctx, key, spec.Manager, spec.Issuer, runtime.PocketIDClientScope)
		if errors.Is(err, errPocketIDUnpermitted) {
			unpermitted = unpermitted || slices.ContainsFunc(want, func(address string) bool { return !slices.Contains(held, address) })
			continue
		}
		if err != nil {
			return wrote, false, err
		}
		if _, err := json200(r.pocketIDAt(spec.Issuer, token).PATCHApiAdminClientsIDWithResponse(ctx, id, pocketidapi.PATCHApiAdminClientsIDJSONRequestBody{CallbackURLs: &want})); err != nil {
			return wrote, false, err
		}
		wrote = append(wrote, id)
	}
	return wrote, unpermitted, nil
}

// otherSignIn is whether a callback URL is any but a sign-in proxy's own.
func otherSignIn(address string) bool {
	at, err := url.Parse(address)
	return err != nil || at.Scheme != "https" || at.Host == "" || at.RequestURI() != "/oauth2/callback"
}

// pocketIDFind is the one API whose resource is HQ's, or none.
func pocketIDFind(ctx context.Context, client *pocketidapi.ClientWithResponses, resource string) (*pocketidapi.APIResponseDto, error) {
	var matched *pocketidapi.APIResponseDto
	for api, err := range pocketIDPaged("APIs", func(page, limit *int) ([]pocketidapi.APIResponseDto, int, error) {
		found, err := json200(client.GETApiAdminApisWithResponse(ctx, &pocketidapi.GETApiAdminApisParams{Search: &resource, PaginationPage: page, PaginationLimit: limit}))
		return deref(found.Data), found.Pagination.TotalPages, err
	}) {
		switch {
		case err != nil:
			return nil, err
		case api.Resource != resource:
			continue
		case matched != nil:
			return nil, &ProviderError{Message: "Pocket ID holds more than one API whose resource is " + resource}
		}
		matched = new(api)
	}
	return matched, nil
}

// pocketIDListed is whether the API lists exactly the declared permissions, each as declared.
func pocketIDListed(api *pocketidapi.APIResponseDto, declared []pocketidapi.APIPermissionInputDto) bool {
	live := deref(api.Permissions)
	if len(live) != len(declared) {
		return false
	}
	held := map[string]pocketidapi.APIPermissionResponseDto{}
	for _, permission := range live {
		held[permission.Key] = permission
	}
	for _, want := range declared {
		got, ok := held[want.Key]
		if !ok || got.Name != want.Name || deref(got.Description) != deref(want.Description) {
			return false
		}
	}
	return true
}

// pocketIDPermissions is the whole list the API is to hold: each declared
// permission and the device's standing, by key.
func pocketIDPermissions(spec runtime.PocketIDAPISpec) []pocketidapi.APIPermissionInputDto {
	listed := map[string]runtime.PocketIDPermission{string(runtime.PocketIDDeviceKey): spec.Device}
	maps.Copy(listed, spec.Permissions)
	written := make([]pocketidapi.APIPermissionInputDto, 0, len(listed))
	for _, key := range slices.Sorted(maps.Keys(listed)) {
		var description *string
		if listed[key].Description != "" {
			description = new(listed[key].Description)
		}
		written = append(written, pocketidapi.APIPermissionInputDto{Key: key, Name: listed[key].Name, Description: description})
	}
	return written
}

// pocketIDGrant is what one client is to hold on the API: as declared, never
// the device permission, which stays where an administrator gave it. A client
// no longer declared (nil) keeps only that. A public client is granted nothing
// as itself: it cannot use client credentials, so Pocket ID refuses the whole
// request (backend/internal/api/service.go, ChangeAPIClientAccess, at v3.3.0).
// Whether it is public is its own record's word, since held is empty for a
// client that holds nothing on the API yet.
func pocketIDGrant(declared *runtime.PocketIDGrant, public bool, held pocketidapi.APIClientAccessDto, ids map[string]string) pocketidapi.APIClientGrantUpdateDto {
	device := ids[string(runtime.PocketIDDeviceKey)]
	delegated, machine := []string{}, []string{}
	if slices.Contains(deref(held.UserDelegatedPermissionIds), device) {
		delegated = append(delegated, device)
	}
	if declared != nil {
		if declared.Delegated {
			delegated = append(delegated, pocketIDAgentPermissions(ids)...)
		}
		if !public {
			for _, key := range declared.Machine {
				machine = append(machine, ids[key])
			}
		}
	}
	slices.Sort(delegated)
	slices.Sort(machine)
	return pocketidapi.APIClientGrantUpdateDto{
		UserDelegatedAccess: new(len(delegated) > 0), UserDelegatedPermissionIds: &delegated,
		ClientAccess: new(len(machine) > 0), ClientPermissionIds: &machine,
	}
}

// pocketIDAgentPermissions is what a person's agent may ask for: every
// permission but own_device, the scopes HQ advertises, by id.
func pocketIDAgentPermissions(ids map[string]string) []string {
	agent := []string{}
	for key, id := range ids {
		if key != string(runtime.PocketIDDeviceKey) {
			agent = append(agent, id)
		}
	}
	slices.Sort(agent)
	return agent
}

// pocketIDDocumentsAdmitted is whether the API admits every client named by a
// Client ID Metadata Document at exactly these permissions. Pocket ID refuses
// a sign-in asking for a scope the client may not have, so anything narrower
// than what HQ advertises would refuse each such agent's sign-in; per-agent
// limits are HQ's rules under this ceiling.
func pocketIDDocumentsAdmitted(api *pocketidapi.APIResponseDto, want []string) bool {
	held := []string{}
	for _, permission := range deref(api.Permissions) {
		if permission.AllowedForCimdClients {
			held = append(held, permission.ID)
		}
	}
	slices.Sort(held)
	return api.AllowCimdClients && slices.Equal(held, want)
}

// pocketIDNames is the name Pocket ID lists each client by, by its client id
// (for one made from a metadata document, its client_name, else its host), so
// a person reads a name wherever HQ has seen the client.
func pocketIDNames(clients map[string]pocketidapi.ClientWithAllowedGroupsDto) map[string]string {
	names := map[string]string{}
	for id, client := range clients {
		if client.Name != "" {
			names[id] = client.Name
		}
	}
	return names
}

// pocketIDPublic is the granted clients Pocket ID holds as public, which act
// only for a person.
func pocketIDPublic(clients map[string]pocketidapi.ClientWithAllowedGroupsDto, granted []string) []string {
	public := []string{}
	for _, id := range granted {
		if clients[id].IsPublic {
			public = append(public, id)
		}
	}
	return public
}

// pocketIDAllowlisted is the metadata documents Pocket ID's allowlist names
// (CIMD_URL_ALLOWLIST, held as a JSON list of URL patterns), from its
// settings, which redact every secret, read with the manager's config:read.
func pocketIDAllowlisted(settings []pocketidapi.AppConfigVariableDto) ([]string, error) {
	for _, setting := range settings {
		if setting.Key != "cimdUrlAllowlist" {
			continue
		}
		var allowlisted []string
		if err := json.Unmarshal([]byte(setting.Value), &allowlisted); err != nil {
			return nil, &ProviderError{Message: "Pocket ID's metadata document allowlist is not a list of URLs"}
		}
		return slices.Sorted(slices.Values(allowlisted)), nil
	}
	return []string{}, nil
}

// pocketIDHolds is whether a client's grant already is what it is to be.
func pocketIDHolds(held pocketidapi.APIClientAccessDto, want pocketidapi.APIClientGrantUpdateDto) bool {
	same := func(live *[]string, wanted *[]string) bool {
		return slices.Equal(slices.Sorted(slices.Values(deref(live))), deref(wanted))
	}
	return held.UserDelegatedAccess == deref(want.UserDelegatedAccess) && held.ClientAccess == deref(want.ClientAccess) &&
		same(held.UserDelegatedPermissionIds, want.UserDelegatedPermissionIds) && same(held.ClientPermissionIds, want.ClientPermissionIds)
}

// pocketIDUnusable is a manager key the host's signer cannot use: Pocket ID
// is left as it was, and the status says why and the command on the host
// that fixes it. Whether Pocket ID took the key is kept, so a key that
// works again and is refused reads as refused.
func pocketIDUnusable(applied runtime.PocketIDAPIStatus, unusable *errPocketIDSigner) Result {
	status := pocketIDCarried(runtime.PocketIDAPIStatus{
		Accepted: applied.Accepted, Granted: applied.Granted, KeyID: applied.KeyID, Registered: applied.Registered,
		Unusable: unusable.said, KeyCommand: unusable.command,
	}, applied)
	said := "HQ's manager key cannot be used: " + unusable.said + "."
	return degraded(status.Unusable != applied.Unusable, status, "KeyUnusable", said)
}

// pocketIDReconcile makes HQ's API as declared: made where Pocket ID has none,
// its permission list replaced when it differs, and each grant written where
// it differs, a client the last apply granted and the declaration no longer
// names keeping only own_device. A sign-in proxy's client takes the callback
// URLs declared for it last (pocketIDCallbacks), so one that fails leaves the
// rest applied.
// It signs as the manager with the manager's key (pocketIDManagerKeyOf), and
// reports that key's public half and what holds it, which the operator
// registers; until Pocket ID takes it, it writes nothing and says so. A key
// the host's signer cannot use is reported with the command that fixes it.
func (r *Registry) pocketIDReconcile(ctx context.Context, spec runtime.PocketIDAPISpec, applied runtime.PocketIDAPIStatus) (Result, error) {
	key, err := r.pocketIDManagerKeyOf(pocketIDClaims{origin: spec.Origin, manager: spec.Manager, issuer: spec.Issuer})
	if err != nil {
		return Result{}, err
	}
	public, err := key.public(ctx)
	if unusable, ok := errors.AsType[*errPocketIDSigner](err); ok {
		return pocketIDUnusable(applied, unusable), nil
	}
	if err != nil {
		return Result{}, err
	}
	// What Pocket ID was last read to hold is kept until it is read again.
	keyed := pocketIDCarried(runtime.PocketIDAPIStatus{Accepted: applied.Accepted, Granted: applied.Granted, KeyID: public.kid, PublicKey: string(public.jwk), HeldBy: public.heldBy}, applied)
	kid := public.kid
	token, err := r.pocketIDToken(ctx, key, spec.Manager, spec.Issuer, runtime.PocketIDManagerScopes)
	if unusable, ok := errors.AsType[*errPocketIDSigner](err); ok {
		return pocketIDUnusable(applied, unusable), nil
	}
	if errors.Is(err, errPocketIDUnregistered) {
		// A key Pocket ID never took is a setup step the operator has not taken
		// yet, never a fault; one it took and refuses now is.
		if !applied.Registered || applied.KeyID != kid {
			const said = "HQ's manager client is not registered in Pocket ID yet."
			return result(kid != applied.KeyID, keyed, "Unregistered", said, said), nil
		}
		keyed.Registered, keyed.Refused = true, true
		said := "Pocket ID took HQ's manager key before and refuses it now. Register it again with the values on the Connections page."
		return degraded(!applied.Refused, keyed, "Refused", said), nil
	}
	if err != nil {
		return Result{}, err
	}
	client := r.pocketIDAt(spec.Issuer, token)
	took := !applied.Registered || applied.KeyID != kid || applied.Refused
	keyed.Registered = true
	applied = keyed
	api, err := pocketIDFind(ctx, client, spec.Resource)
	if err != nil {
		return Result{}, err
	}
	changes := []string{}
	if api == nil {
		changes = append(changes, "made the API")
		made, err := json201(client.POSTApiAdminApisWithResponse(ctx, pocketidapi.APICreateDto{Name: spec.Name, Resource: spec.Resource}))
		if err != nil {
			return Result{}, err
		}
		api = &made
	}
	// The algorithm Pocket ID signs the API's access tokens with, as declared.
	// HQ verifies a token by the one Pocket ID signed with when it was issued,
	// so the change records the one before and when it moved.
	if signing := string(spec.Signing); api.AccessTokenSigningAlg != signing {
		changes = append(changes, "signs its tokens with "+signing)
		before, since := api.AccessTokenSigningAlg, r.Now().UTC().Format(time.RFC3339)
		alg := pocketidapi.PATCHApiAdminApisIDJSONBodyAccessTokenSigningAlg(signing)
		written, err := json200(client.PATCHApiAdminApisIDWithResponse(ctx, api.ID, pocketidapi.PATCHApiAdminApisIDJSONRequestBody{AccessTokenSigningAlg: &alg}))
		if err != nil {
			return Result{}, err
		}
		api = &written
		keyed.SignedBefore, keyed.SigningSince = before, since
	}
	permissions := pocketIDPermissions(spec)
	if !pocketIDListed(api, permissions) {
		changes = append(changes, "wrote its permissions")
		written, err := json200(client.PUTApiAdminApisIDPermissionsWithResponse(ctx, api.ID, pocketidapi.APIPermissionsUpdateDto{Permissions: &permissions}))
		if err != nil {
			return Result{}, err
		}
		api = &written
	}
	ids := map[string]string{}
	for _, permission := range deref(api.Permissions) {
		ids[permission.Key] = permission.ID
	}
	if agent := pocketIDAgentPermissions(ids); !pocketIDDocumentsAdmitted(api, agent) {
		changes = append(changes, "admitted metadata-document agents")
		written, err := json200(client.PUTApiAdminApisIDCimdAccessWithResponse(ctx, api.ID, pocketidapi.APICimdAccessUpdateDto{Enabled: new(true), PermissionIds: &agent}))
		if err != nil {
			return Result{}, err
		}
		api = &written
	}
	clients, err := pocketIDClients(ctx, client)
	if err != nil {
		return Result{}, err
	}
	// Every client's grant on the API, by client id.
	held, err := pocketIDByID("clients", func(access pocketidapi.APIClientAccessDto) string { return access.Client.ID }, func(page, limit *int) ([]pocketidapi.APIClientAccessDto, int, error) {
		found, err := json200(client.GETApiAdminApisIDClientsWithResponse(ctx, api.ID, &pocketidapi.GETApiAdminApisIDClientsParams{PaginationPage: page, PaginationLimit: limit}))
		return deref(found.Data), found.Pagination.TotalPages, err
	})
	if err != nil {
		return Result{}, err
	}
	for _, id := range slices.Compact(slices.Sorted(slices.Values(append(slices.Collect(maps.Keys(spec.Grants)), applied.Granted...)))) {
		var declared *runtime.PocketIDGrant
		if grant, ok := spec.Grants[id]; ok {
			declared = &grant
		}
		// A client deleted in Pocket ID has no grant to write or take back.
		if _, ok := clients[id]; !ok {
			continue
		}
		want := pocketIDGrant(declared, clients[id].IsPublic, held[id], ids)
		if pocketIDHolds(held[id], want) {
			continue
		}
		changes = append(changes, "granted "+id)
		if _, err := json200(client.PUTApiAdminApisIDClientsClientIDWithResponse(ctx, api.ID, id, want)); err != nil {
			return Result{}, err
		}
		access := held[id]
		access.UserDelegatedAccess, access.UserDelegatedPermissionIds = *want.UserDelegatedAccess, want.UserDelegatedPermissionIds
		access.ClientAccess, access.ClientPermissionIds = *want.ClientAccess, want.ClientPermissionIds
		held[id] = access
	}
	status := keyed
	status.Signing = api.AccessTokenSigningAlg
	status.Accepted, status.Granted = slices.Sorted(maps.Keys(ids)), []string{}
	for _, id := range slices.Sorted(maps.Keys(spec.Grants)) {
		if _, ok := clients[id]; ok {
			status.Granted = append(status.Granted, id)
		}
	}
	status.Documents, status.Names = pocketIDDocumentsAdmitted(api, pocketIDAgentPermissions(ids)), pocketIDNames(clients)
	status.Public = pocketIDPublic(clients, status.Granted)
	settings, err := json200(client.GETApiAdminApplicationConfigurationWithResponse(ctx))
	if err != nil {
		return Result{}, err
	}
	if status.Allowlisted, err = pocketIDAllowlisted(settings); err != nil {
		return Result{}, err
	}
	reading, err := pocketIDRead(ctx, client, spec, clients, held, ids, settings, applied)
	if err != nil {
		return Result{}, err
	}
	status = reading.into(status)
	wrote, unpermitted, err := r.pocketIDCallbacks(ctx, key, spec, clients)
	for _, id := range wrote {
		changes = append(changes, "wrote the callback URLs of "+id)
	}
	if took {
		changes = append(changes, "took HQ's key")
	}
	if err != nil {
		return degraded(len(changes) > 0, status, "CallbacksUnwritten", "HQ couldn't update the callback URLs of your SSO sites: "+err.Error()), nil
	}
	reason := "Reconciled"
	if unpermitted {
		reason = string(runtime.PocketIDCallbacksUnpermitted)
	}
	if len(changes) == 0 {
		return result(false, status, reason, "Up to date.", "Up to date."), nil
	}
	return result(true, status, reason, "Pocket ID "+strings.Join(changes, "; ")+".", "Pocket ID updated."), nil
}
