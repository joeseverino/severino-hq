package providers

import (
	"context"
	"crypto"
	"encoding/base64"
	"encoding/json"
	"maps"
	"slices"

	jose "github.com/go-jose/go-jose/v4"

	"github.com/joeseverino/severino-hq/controller/providers/pocketidapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// What each apply reads of Pocket ID's own settings, with the manager's read
// permissions and nothing it could write: every client's credentials and
// restrictions, the claim-mapping policies an agent's token is built under,
// and the settings the spec's reads name. HQ judges them; the controller
// reports them, and carries each held field from the last apply's status, as
// it carries registered, so a thing read wrong after it was read right reads
// apart from one never set up.

type pocketIDClient = runtime.PocketIDClient
type pocketIDPolicy = runtime.PocketIDPolicy

// pocketIDUnreadableKey stands for a pinned key HQ cannot read as a JWK, so
// it never reads as HQ's own.
const pocketIDUnreadableKey = "unreadable"

// pocketIDReading is what one apply read of Pocket ID's own settings.
type pocketIDReading struct {
	signIn, manager pocketIDClient
	agents          []pocketIDClient
	policy          pocketIDPolicy
	settings        []runtime.PocketIDSetting
}

// pocketIDThumbprint is a pinned key's RFC 7638 thumbprint, as HQ names its
// own keys, computed here rather than taken from the kid an operator typed.
func pocketIDThumbprint(raw any) string {
	encoded, err := json.Marshal(raw)
	if err != nil {
		return pocketIDUnreadableKey
	}
	var key jose.JSONWebKey
	if key.UnmarshalJSON(encoded) != nil {
		return pocketIDUnreadableKey
	}
	thumbprint, err := key.Thumbprint(crypto.SHA256)
	if err != nil {
		return pocketIDUnreadableKey
	}
	return base64.RawURLEncoding.EncodeToString(thumbprint)
}

// pocketIDClientRead is one client as Pocket ID lists it, with what the last
// read held right on it carried: the one key it pinned alone, Replay
// protection on, no secret.
func pocketIDClientRead(id string, listed map[string]pocketidapi.ClientWithAllowedGroupsDto, last pocketIDClient) pocketIDClient {
	read := pocketIDClient{Client: id, HeldKeys: last.HeldKeys, HeldReplay: last.HeldReplay, HeldAlone: last.HeldAlone}
	found, ok := listed[id]
	if !ok {
		return read
	}
	read.Found, read.DeviceCode, read.Restricted = true, found.DeviceCodeEnabled, found.IsGroupRestricted
	identities := deref(found.Credentials.FederatedIdentities)
	// Pocket ID spends an assertion's jti only where its credential has
	// Replay protection on (backend/internal/oidc/federated_client_auth.go at
	// v3.3.0), so every credential must have it.
	read.Replay = len(identities) > 0
	for _, identity := range identities {
		for _, key := range deref(identity.PublicKeys) {
			read.Keys = append(read.Keys, pocketIDThumbprint(key))
		}
		if address := deref(identity.Jwks); address != "" {
			read.Addresses = append(read.Addresses, address)
		}
		read.Replay = read.Replay && deref(identity.ReplayProtection)
	}
	slices.Sort(read.Keys)
	for _, secret := range deref(found.Credentials.Secrets) {
		read.Secrets = append(read.Secrets, runtime.PocketIDSecret{Prefix: deref(secret.Prefix), Created: deref(secret.CreatedAt)})
	}
	for _, group := range deref(found.AllowedUserGroups) {
		read.Groups = append(read.Groups, group.Name)
	}
	if len(read.Keys) == 1 && len(read.Addresses) == 0 {
		read.HeldKeys = read.Keys
	}
	read.HeldReplay = read.HeldReplay || read.Replay
	read.HeldAlone = read.HeldAlone || len(read.Secrets) == 0
	return read
}

// pocketIDItself is whether a client is an agent that signs in to HQ as
// itself, never an app's sign-in: Pocket ID gives client credentials to a
// confidential client alone, and this one holds HQ's API as itself, or has a
// federated credential whose issuer is HQ's address, as the Agents page's
// steps register one before it is granted anything.
func pocketIDItself(found pocketidapi.ClientWithAllowedGroupsDto, access pocketidapi.APIClientAccessDto, origin string) bool {
	if found.IsPublic || found.ClientType == "cimd" {
		return false
	}
	return access.ClientAccess || slices.ContainsFunc(deref(found.Credentials.FederatedIdentities), func(identity pocketidapi.ClientFederatedIdentityDto) bool {
		return origin != "" && deref(identity.Issuer) == origin
	})
}

// pocketIDMissing is the role claims a policy keeps out of an agent's access
// token: each needs a mapping of the person's own field of that name
// (claimmappingpolicy/models.go, UserField, at v3.3.0) into access tokens,
// under a scope an agent's sign-in asks for (oidc/claims_service.go,
// isScopeMatching).
func pocketIDMissing(policy pocketidapi.ClaimMappingPolicyDto, reads runtime.PocketIDReads) []string {
	var missing []string
	for _, claim := range reads.Claims {
		released := slices.ContainsFunc(deref(policy.ClaimMappings), func(mapping pocketidapi.ClaimMappingDto) bool {
			return mapping.ClaimName == claim && deref(mapping.AccessToken) && mapping.SourceType == "user_field" && mapping.SourceValue == claim &&
				slices.ContainsFunc(deref(mapping.Scope), func(scope string) bool { return slices.Contains(reads.Scopes, scope) })
		})
		if !released {
			missing = append(missing, claim)
		}
	}
	return missing
}

// pocketIDPolicies reads the default claim-mapping policy, and how each
// policy by id is judged, reading each one once.
type pocketIDPolicies struct {
	client *pocketidapi.ClientWithResponses
	reads  runtime.PocketIDReads
	read   map[string]pocketIDPolicy
}

func (p pocketIDPolicies) of(ctx context.Context, id string) (pocketIDPolicy, error) {
	if judged, ok := p.read[id]; ok {
		return judged, nil
	}
	policy, err := json200(p.client.GETApiAdminClaimMappingPoliciesIDWithResponse(ctx, id))
	if err != nil {
		return pocketIDPolicy{}, err
	}
	judged := pocketIDPolicy{Name: policy.Name, Missing: pocketIDMissing(policy, p.reads)}
	p.read[id] = judged
	return judged, nil
}

// pocketIDDefault is the policy Pocket ID marks default, by its id.
func pocketIDDefault(ctx context.Context, client *pocketidapi.ClientWithResponses) (string, error) {
	for policy, err := range pocketIDPaged("claim-mapping policies", func(page, limit *int) ([]pocketidapi.ClaimMappingPolicyMetadataDto, int, error) {
		listed, err := json200(client.GETApiAdminClaimMappingPoliciesWithResponse(ctx, &pocketidapi.GETApiAdminClaimMappingPoliciesParams{PaginationPage: page, PaginationLimit: limit}))
		return deref(listed.Data), listed.Pagination.TotalPages, err
	}) {
		if err != nil || policy.IsDefault {
			return policy.ID, err
		}
	}
	return "", &ProviderError{Message: "Pocket ID marks no claim-mapping policy default"}
}

// pocketIDSettings is each setting the spec's reads name, in their order.
func pocketIDSettings(settings []pocketidapi.AppConfigVariableDto, reads runtime.PocketIDReads) []runtime.PocketIDSetting {
	var shown []runtime.PocketIDSetting
	for _, key := range reads.Settings {
		for _, setting := range settings {
			if setting.Key == key {
				shown = append(shown, runtime.PocketIDSetting{Key: key, Value: setting.Value, Environment: setting.EnvOverride})
			}
		}
	}
	return shown
}

// pocketIDClients is every client's own record, by its id, one read per page.
func pocketIDClients(ctx context.Context, client *pocketidapi.ClientWithResponses) (map[string]pocketidapi.ClientWithAllowedGroupsDto, error) {
	return pocketIDByID("clients", func(each pocketidapi.ClientWithAllowedGroupsDto) string { return each.ID }, func(page, limit *int) ([]pocketidapi.ClientWithAllowedGroupsDto, int, error) {
		found, err := json200(client.GETApiAdminClientsWithResponse(ctx, &pocketidapi.GETApiAdminClientsParams{PaginationPage: page, PaginationLimit: limit}))
		return deref(found.Data), found.Pagination.TotalPages, err
	})
}

// pocketIDRead reads Pocket ID's own settings beside HQ's API: HQ's two
// clients, each client granted on the API, holding own_device there or
// signing in to HQ as itself, the default policy and each person's agent's
// own, and the settings shown. ids is the API's permissions, each key's id. It
// costs a read of the policy list, one of the default policy, and one of each
// other policy such an agent holds.
func pocketIDRead(ctx context.Context, client *pocketidapi.ClientWithResponses, spec runtime.PocketIDAPISpec, listed map[string]pocketidapi.ClientWithAllowedGroupsDto, held map[string]pocketidapi.APIClientAccessDto, ids map[string]string, settings []pocketidapi.AppConfigVariableDto, last runtime.PocketIDAPIStatus) (pocketIDReading, error) {
	defaultID, err := pocketIDDefault(ctx, client)
	if err != nil {
		return pocketIDReading{}, err
	}
	policies := pocketIDPolicies{client: client, reads: spec.Reads, read: map[string]pocketIDPolicy{}}
	policy, err := policies.of(ctx, defaultID)
	if err != nil {
		return pocketIDReading{}, err
	}
	policy.Held = last.Policy.Held || len(policy.Missing) == 0
	reading := pocketIDReading{
		manager: pocketIDClientRead(spec.Manager, listed, last.ManagerClient), policy: policy,
		settings: pocketIDSettings(settings, spec.Reads),
	}
	if spec.SignIn != "" {
		reading.signIn = pocketIDClientRead(spec.SignIn, listed, last.SignInClient)
	}
	before := map[string]pocketIDClient{}
	for _, agent := range last.Agents {
		before[agent.Client] = agent
	}
	device := ids[string(runtime.PocketIDDeviceKey)]
	agents := slices.Collect(maps.Keys(spec.Grants))
	for id, found := range listed {
		itself := id != spec.Manager && id != spec.SignIn && pocketIDItself(found, held[id], spec.Origin)
		if itself || slices.Contains(deref(held[id].UserDelegatedPermissionIds), device) {
			agents = append(agents, id)
		}
	}
	for _, id := range slices.Compact(slices.Sorted(slices.Values(agents))) {
		if _, ok := listed[id]; !ok {
			continue
		}
		agent := pocketIDClientRead(id, listed, before[id])
		agent.OwnDevice = slices.Contains(deref(held[id].UserDelegatedPermissionIds), device)
		agent.Itself = pocketIDItself(listed[id], held[id], spec.Origin)
		for _, key := range slices.Sorted(maps.Keys(ids)) {
			if slices.Contains(deref(held[id].ClientPermissionIds), ids[key]) {
				agent.Holds = append(agent.Holds, key)
			}
		}
		// The policy maps a person's claims, which a token of its own has none of.
		if own := listed[id].ClaimMappingPolicyID; own != "" && own != defaultID && held[id].UserDelegatedAccess {
			if agent.Policy, err = policies.of(ctx, own); err != nil {
				return pocketIDReading{}, err
			}
			agent.Policy.Held = before[id].Policy.Held || len(agent.Policy.Missing) == 0
		}
		reading.agents = append(reading.agents, agent)
	}
	return reading, nil
}

// into is the status with this reading in it.
func (reading pocketIDReading) into(status runtime.PocketIDAPIStatus) runtime.PocketIDAPIStatus {
	status.Read = true
	status.SignInClient, status.ManagerClient, status.Agents = reading.signIn, reading.manager, reading.agents
	status.Policy, status.Settings = reading.policy, reading.settings
	return status
}

// pocketIDCarried is the status with the last apply's reading kept, for a pass
// that could not read Pocket ID again.
func pocketIDCarried(status, last runtime.PocketIDAPIStatus) runtime.PocketIDAPIStatus {
	status.Read = last.Read
	status.SignInClient, status.ManagerClient, status.Agents = last.SignInClient, last.ManagerClient, last.Agents
	status.Policy, status.Settings, status.CallbacksUnpermitted = last.Policy, last.Settings, last.CallbacksUnpermitted
	// What HQ verifies the API's tokens by stays known through an apply that
	// reaches no further than the manager's key.
	status.Signing, status.SignedBefore, status.SigningSince = last.Signing, last.SignedBefore, last.SigningSince
	return status
}
