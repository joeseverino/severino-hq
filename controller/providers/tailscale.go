package providers

import (
	"cmp"
	"context"
	"errors"
	"fmt"
	"net/url"
	"reflect"
	"slices"
	"strings"
	"time"

	"github.com/joeseverino/severino-hq/controller/host"
	"github.com/joeseverino/severino-hq/controller/providers/tailscaleapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// ownTailnet names the tailnet a credential belongs to, in every path that
// takes one.
const ownTailnet = "-"

// tailnetClient is one connection's access to the Tailscale API.
type tailnetClient struct {
	*tailscaleapi.ClientWithResponses
}

// tailnetBase is where the tailnet API lives: TailnetURL, else the public one.
func (r *Registry) tailnetBase() string {
	return cmp.Or(strings.TrimRight(strings.TrimSpace(r.TailnetURL), "/"), tailscaleapi.ServerURL)
}

// defaultEndpoints is where each provider's API lives when its connection
// states no address.
func (r *Registry) defaultEndpoints() map[runtime.ConnectionProvider]string {
	return map[runtime.ConnectionProvider]string{runtime.ConnectionProviderTailscale: r.tailnetBase()}
}

// tailnetClient exchanges the connection's credential and returns the client.
func (r *Registry) tailnetClient(ctx context.Context, connectionRef string) (tailnetClient, error) {
	token, err := r.tailnetToken(ctx, connectionRef)
	if err != nil {
		return tailnetClient{}, err
	}
	doer := vendorDoer{r: r, headers: map[string]string{"Authorization": "Bearer " + token}, cache: "tailscale:" + connectionRef}
	return tailnetClient{&tailscaleapi.ClientWithResponses{ClientInterface: &tailscaleapi.API{Server: r.tailnetBase() + "/", Client: doer}}}, nil
}

func resolverAddresses(list []tailscaleapi.DNSConfigurationResolver) []string {
	found := []string{}
	for _, resolver := range list {
		if resolver.Address != "" {
			found = append(found, resolver.Address)
		}
	}
	return found
}

func (r *Registry) admitTailscale() {
	act(r, runtime.ActionTailscaleDeviceReconcile, r.tailscaleDeviceReconcile)
	act(r, runtime.ActionTailscaleDeviceApproveRoutes, r.tailscaleApproveRoutes)
	read(r, runtime.ResourceKindTailscaleDevice, r.tailscaleDeviceInventory)
	r.readsHeld(runtime.ResourceKindTailscaleDevice)

	act(r, runtime.ActionTailscalePolicyReconcile, r.tailnetPolicyReconcile)
	read(r, runtime.ResourceKindTailscalePolicy, r.tailnetPolicyInventory)

	read(r, runtime.ResourceKindTailscaleDNS, r.tailscaleDNS)
	read(r, runtime.ResourceKindTailscaleSettings, r.tailscaleSettings)
	read(r, runtime.ResourceKindTailscaleUser, r.tailscaleUsers)
	read(r, runtime.ResourceKindTailscaleOAuthClient, r.tailscaleOAuthClient)

	r.probe(runtime.ConnectionProviderTailscale, r.tailscaleProbe)
}

func (r *Registry) tailnetToken(ctx context.Context, connectionRef string) (string, error) {
	connection, err := r.Supplied.For(runtime.ConnectionProviderTailscale, connectionRef)
	if err != nil {
		return "", err
	}
	client, err := runtime.Need(connection.OAuthClient)
	if err != nil {
		return "", err
	}
	return r.clientCredentials(ctx, "tailscale", connection.Ref, r.tailnetBase()+"/oauth/token", func() (url.Values, error) {
		return url.Values{"client_id": {client.ClientID}, "client_secret": {client.ClientSecret.Reveal()}}, nil
	}, func(code int) error {
		reason := fmt.Sprintf("tailscale refused the credential for %s (%d): it must be an OAuth client, not an API key", connectionRef, code)
		return &ProviderError{Message: reason, Failure: runtime.FailureClassCredential, Reason: reason, HTTPStatus: code}
	})
}

// httpStatus is the provider's non-2xx status behind err, or 0.
func httpStatus(err error) int {
	if provider, ok := errors.AsType[*ProviderError](err); ok {
		return provider.HTTPStatus
	}
	return 0
}

// tailnetJSON is a reply's answer. An empty one is an error: read as nothing
// held, it would clear what HQ knows.
func tailnetJSON[T any](reply interface {
	vendorReply
	GetJSON200() *T
}, err error) (T, error) {
	found, err := json200(reply, err)
	if err == nil && (len(reply.GetBody()) == 0 || string(reply.GetBody()) == "null") {
		err = &ProviderError{Message: "tailscale's answer is empty"}
	}
	return found, err
}

// tailnetRefused classifies one tailnet read that failed. The token was just
// exchanged, so 403, and 404 on some endpoints, is a missing scope; 401 is the
// token refused.
func tailnetRefused(what string, scope runtime.TailscaleScope, err error) error {
	code := httpStatus(err)
	switch code {
	case 0:
		return fmt.Errorf("read %s: %w", what, err)
	case 403, 404:
		return &ProviderError{
			Message:    fmt.Sprintf("tailscale refused %s (%d): the credential needs the %s scope", what, code, scope),
			Failure:    runtime.FailureClassPermission,
			HTTPStatus: code,
		}
	case 401:
		return &ProviderError{
			Message:    fmt.Sprintf("tailscale refused %s (%d)", what, code),
			Failure:    runtime.FailureClassCredential,
			Reason:     fmt.Sprintf("tailscale refused the access token (%d)", code),
			HTTPStatus: code,
		}
	}
	return &ProviderError{Message: fmt.Sprintf("tailscale refused %s (%d)", what, code), HTTPStatus: code}
}

func (c tailnetClient) tailnetAPIDevices(ctx context.Context) ([]tailscaleapi.Device, error) {
	answer, err := tailnetJSON(c.ListTailnetDevicesWithResponse(ctx, ownTailnet, &tailscaleapi.ListTailnetDevicesParams{Fields: new("all")}))
	if err != nil {
		return nil, tailnetRefused("the tailnet device list", runtime.TailscaleScopeDevicesCoreRead, err)
	}
	return answer.Devices, nil
}

// tailnetAutoUpdate is whether the device's client is set to update itself, as
// its posture attribute node:tsAutoUpdate says
// (https://tailscale.com/docs/features/device-posture/postures-and-attributes),
// read with devices:posture_attributes:read. Nil where the API refused the
// read or the attribute is absent: unread, which says nothing of the device.
func (c tailnetClient) tailnetAutoUpdate(ctx context.Context, nodeID string) *bool {
	if nodeID == "" {
		return nil
	}
	answer, err := json200(c.GetDevicePostureAttributesWithResponse(ctx, nodeID))
	if err != nil {
		return nil
	}
	if on, ok := answer.Attributes["node:tsAutoUpdate"].(bool); ok {
		return &on
	}
	return nil
}

func nonNil(values []string) []string {
	if values == nil {
		return []string{}
	}
	return values
}

// sortedCopy is values in order, leaving them as they were: never nil, so an
// empty list is encoded as [] rather than null.
func sortedCopy(values []string) []string {
	out := append([]string{}, values...)
	slices.Sort(out)
	return out
}

// stamp is a moment as a record carries it: RFC 3339 in UTC, or "" for none.
func stamp(moment time.Time) string {
	if moment.IsZero() {
		return ""
	}
	return moment.UTC().Format(time.RFC3339)
}

// stampText is a time the API wrote as text, through stamp: Go writes an
// unset time.Time as 0001-01-01T00:00:00Z, which names no moment.
func stampText(text string) string {
	moment, err := time.Parse(time.RFC3339, text)
	if err != nil {
		return text
	}
	return stamp(moment)
}

// apiDeviceRecord is a device as the API lists it, or false for one it does not
// name.
func apiDeviceRecord(device tailscaleapi.Device) (runtime.TailscaleDeviceRecord, bool) {
	name := strings.TrimSpace(device.Hostname)
	if name == "" {
		return runtime.TailscaleDeviceRecord{}, false
	}
	keyExpires := stampText(device.Expires)
	if device.KeyExpiryDisabled {
		keyExpires = ""
	}
	return runtime.TailscaleDeviceRecord{
		Name:       name,
		NodeID:     device.NodeID,
		PublicKey:  device.NodeKey,
		DNSName:    strings.TrimRight(device.Name, "."),
		Online:     device.ConnectedToControl,
		LastSeen:   stampText(device.LastSeen),
		KeyExpires: keyExpires,
		Addresses:  nonNil(device.Addresses),
		Os:         device.Os,
		Endpoints:  nonNil(device.ClientConnectivity.Endpoints),

		User:              &device.User,
		Tags:              new(sortedCopy(device.Tags)),
		AdvertisedRoutes:  new(sortedCopy(device.AdvertisedRoutes)),
		EnabledRoutes:     new(sortedCopy(device.EnabledRoutes)),
		Authorized:        &device.Authorized,
		LockError:         &device.TailnetLockError,
		LockKey:           new(host.LockKey(device.TailnetLockKey)),
		UpdateAvailable:   &device.UpdateAvailable,
		ClientVersion:     &device.ClientVersion,
		SSHEnabled:        &device.SSHEnabled,
		BlocksIncoming:    &device.BlocksIncomingConnections,
		External:          &device.IsExternal,
		KeyExpiryDisabled: &device.KeyExpiryDisabled,
	}, true
}

// saidBy lays what api says of a device over the daemon's record of it: every
// member the contract lets go unread that the API did say. Its routes,
// unapproved ones among them, so stand in for the daemon's approved exit routes.
func saidBy(api runtime.TailscaleDeviceRecord, device *runtime.TailscaleDeviceRecord) {
	said, record := reflect.ValueOf(api), reflect.ValueOf(device).Elem()
	for i := range said.NumField() {
		if member := said.Field(i); member.Kind() == reflect.Pointer && !member.IsNil() {
			record.Field(i).Set(member)
		}
	}
}

// localTailnetDevices is the tailnet as this machine's daemon sees it, which
// root read.
func (r *Registry) localTailnetDevices() ([]runtime.TailscaleDeviceRecord, error) {
	return host.ReadHeld[runtime.TailscaleDeviceRecord](r.Env.Held, string(runtime.ResourceKindTailscaleDevice))
}

// apiTailnetDevices is each device the API lists, and the client that read them.
func (r *Registry) apiTailnetDevices(ctx context.Context) (tailnetClient, []runtime.TailscaleDeviceRecord, error) {
	client, err := r.tailnetClient(ctx, "")
	if err != nil {
		return client, nil, err
	}
	listed, err := client.tailnetAPIDevices(ctx)
	devices := []runtime.TailscaleDeviceRecord{}
	for _, device := range listed {
		if record, ok := apiDeviceRecord(device); ok {
			devices = append(devices, record)
		}
	}
	return client, devices, err
}

// tailscaleDeviceInventory reads the tailnet from the local daemon when root
// read it for this controller, else from the API. The API adds what it alone
// says of each device either way: unanswered, that is a refused part of the
// daemon's reading, and the refusal of one the API alone would give.
func (r *Registry) tailscaleDeviceInventory(ctx context.Context) ([]runtime.TailscaleDeviceRecord, error) {
	var devices []runtime.TailscaleDeviceRecord
	local := host.Holds(r.Env.Held, string(runtime.ResourceKindTailscaleDevice))
	if local {
		read, err := r.localTailnetDevices()
		if err != nil {
			return nil, err
		}
		devices = read
	}
	api, listed, err := r.apiTailnetDevices(ctx)
	switch {
	case err != nil && !local:
		return nil, err
	case err != nil:
		refuse(ctx, runtime.PartSettings, "", "", err)
	case !local:
		devices = listed
	}
	// The daemon's ID and the API's nodeId are one stable id, where a hostname
	// may be two devices'.
	byID := map[string]runtime.TailscaleDeviceRecord{}
	for _, device := range listed {
		byID[device.NodeID] = device
	}

	r.readReach(ctx, devices)
	for i := range devices {
		device := &devices[i]
		if said, known := byID[device.NodeID]; known && device.NodeID != "" {
			saidBy(said, device)
			device.AutoUpdate = api.tailnetAutoUpdate(ctx, said.NodeID)
		}
	}
	return devices, nil
}

// tailnetDevice is what the local reading says about the one device of this
// name now, its stable id among it, rather than the API. A hostname is what a
// device calls itself, so a name two share is refused: a write never picks.
func (r *Registry) tailnetDevice(name string) (runtime.TailscaleDeviceRecord, error) {
	devices, err := r.localTailnetDevices()
	if err != nil {
		return runtime.TailscaleDeviceRecord{}, err
	}
	devices = slices.DeleteFunc(devices, func(device runtime.TailscaleDeviceRecord) bool { return device.Name != name })
	if len(devices) > 1 {
		called := make([]string, len(devices))
		for i, device := range devices {
			called[i] = cmp.Or(device.DNSName, device.NodeID)
		}
		return runtime.TailscaleDeviceRecord{}, &ProviderError{Message: fmt.Sprintf("%d devices on the tailnet are called %q: %s. Rename all but one, so a change reaches the one it is for", len(devices), name, strings.Join(called, ", "))}
	}
	if len(devices) == 0 || devices[0].NodeID == "" {
		return runtime.TailscaleDeviceRecord{}, &ProviderError{Message: fmt.Sprintf("no device called %q is on the tailnet this machine can see", name)}
	}
	return devices[0], nil
}

// tailnetWriteFailed classifies a refused or unanswered device change.
func tailnetWriteFailed(what string, scope runtime.TailscaleScope, err error) error {
	switch code := httpStatus(err); {
	case code == 401 || code == 403:
		return &ProviderError{
			Message:    fmt.Sprintf("tailscale refused %s (%d): the credential needs the %s scope", what, code, scope),
			Failure:    runtime.StatusFailure(code),
			HTTPStatus: code,
		}
	case code != 0:
		return &ProviderError{Message: fmt.Sprintf("tailscale refused %s (%d)", what, code), HTTPStatus: code}
	}
	return fmt.Errorf("%s: %w", what, err)
}

func (r *Registry) tailscaleDeviceReconcile(ctx context.Context, spec runtime.TailscaleDeviceSpec, _ struct{}, apply bool) (Result, error) {
	name, wanted := spec.Name, spec.KeyExpiryDisabled
	device, err := r.tailnetDevice(name)
	if err != nil {
		return Result{}, err
	}
	current := runtime.TailscaleDeviceStatus{Name: name, Online: device.Online, KeyExpires: device.KeyExpires, KeyExpiryDisabled: device.KeyExpires == ""}
	if current.KeyExpiryDisabled == wanted {
		return result(false, current, "Reconciled", "The device is as declared.", "Tailnet device is current."), nil
	}
	if !apply {
		verb := "enabled"
		if wanted {
			verb = "disabled"
		}
		return Result{Changed: true, Status: current, Message: fmt.Sprintf("Key expiry would be %s for %s.", verb, name)}, nil
	}
	client, err := r.tailnetClient(ctx, spec.ConnectionRef)
	if err != nil {
		return Result{}, err
	}
	if _, err := client.UpdateDeviceKeyWithResponse(ctx, device.NodeID, tailscaleapi.UpdateDeviceKeyJSONRequestBody{KeyExpiryDisabled: wanted}); err != nil {
		return Result{}, tailnetWriteFailed("the key change for "+name, runtime.TailscaleScopeDevicesCore, err)
	}
	status := runtime.TailscaleDeviceStatus{Name: name, Online: current.Online, KeyExpiryDisabled: wanted}
	message := name + " has an expiry date again."
	if wanted {
		message = name + " now stays on the tailnet."
	}
	return result(true, status, "Reconciled", "The device is as declared.", message), nil
}

func (r *Registry) tailscaleApproveRoutes(ctx context.Context, spec runtime.TailscaleDeviceSpec, _ struct{}, apply bool) (Result, error) {
	name := spec.Name
	device, err := r.tailnetDevice(name)
	if err != nil {
		return Result{}, err
	}
	client, err := r.tailnetClient(ctx, spec.ConnectionRef)
	if err != nil {
		return Result{}, err
	}
	current, err := tailnetJSON(client.ListDeviceRoutesWithResponse(ctx, device.NodeID))
	if err != nil {
		return Result{}, tailnetWriteFailed("the route read for "+name, runtime.TailscaleScopeDevicesRoutesRead, err)
	}
	advertised := sortedCopy(current.AdvertisedRoutes)
	enabled := sortedCopy(current.EnabledRoutes)
	enabledSet := map[string]bool{}
	for _, route := range enabled {
		enabledSet[route] = true
	}
	pending := []string{}
	for _, route := range advertised {
		if !enabledSet[route] {
			pending = append(pending, route)
		}
	}
	status := runtime.TailscaleDeviceApproveRoutesStatus{Name: name, AdvertisedRoutes: advertised, EnabledRoutes: enabled}
	if len(pending) == 0 {
		msg := "Nothing to approve."
		if len(advertised) == 0 {
			msg = name + " advertises no routes."
		}
		return result(false, status, "Reconciled", "Every route this device advertises is approved.", msg), nil
	}
	if !apply {
		return Result{Changed: true, Status: status, Message: fmt.Sprintf("Would approve %s for %s.", strings.Join(pending, ", "), name)}, nil
	}
	approved, err := tailnetJSON(client.SetDeviceRoutesWithResponse(ctx, device.NodeID, tailscaleapi.SetDeviceRoutesJSONRequestBody{Routes: advertised}))
	if err != nil {
		return Result{}, tailnetWriteFailed("the route approval for "+name, runtime.TailscaleScopeDevicesRoutes, err)
	}
	status.EnabledRoutes = sortedCopy(approved.EnabledRoutes)
	return result(true, status, "Reconciled", "The advertised routes are approved.", fmt.Sprintf("Approved %s for %s.", strings.Join(pending, ", "), name)), nil
}

func (r *Registry) tailscaleDNS(ctx context.Context) ([]runtime.TailscaleDNSRecord, error) {
	client, err := r.tailnetClient(ctx, "")
	if err != nil {
		return nil, err
	}
	found, err := tailnetJSON(client.GetDNSConfigurationWithResponse(ctx, ownTailnet))
	if err != nil {
		return nil, tailnetRefused("the DNS configuration", runtime.TailscaleScopeDNSRead, err)
	}
	splitDNS := map[string][]string{}
	for domain, resolvers := range found.SplitDNS {
		splitDNS[domain] = resolverAddresses(deref(resolvers))
	}
	return []runtime.TailscaleDNSRecord{{
		Record:           "dns",
		Nameservers:      resolverAddresses(found.Nameservers),
		OverrideLocalDNS: found.Preferences.OverrideLocalDNS,
		MagicDNS:         found.Preferences.MagicDNS,
		SearchPaths:      nonNil(found.SearchPaths),
		SplitDNS:         splitDNS,
	}}, nil
}

func (r *Registry) tailscaleSettings(ctx context.Context) ([]runtime.TailscaleSettingsRecord, error) {
	client, err := r.tailnetClient(ctx, "")
	if err != nil {
		return nil, err
	}
	found, err := tailnetJSON(client.GetTailnetSettingsWithResponse(ctx, ownTailnet))
	if err != nil {
		return nil, tailnetRefused("the settings", runtime.TailscaleScopeFeatureSettingsRead, err)
	}
	for _, part := range []struct {
		key   string
		name  runtime.ReadingPartName
		value *bool
	}{{"httpsEnabled", runtime.PartHTTPS, found.HTTPSEnabled}, {"aclsExternallyManagedOn", runtime.PartACLManagement, found.AclsExternallyManagedOn}} {
		if part.value == nil {
			refuse(ctx, part.name, "", "", &ProviderError{Message: "tailscale withheld " + part.key, Failure: runtime.FailureClassPermission})
		}
	}
	return []runtime.TailscaleSettingsRecord{{
		Record:                      "settings",
		DevicesApprovalOn:           found.DevicesApprovalOn,
		DevicesKeyDurationDays:      found.DevicesKeyDurationDays,
		DevicesAutoUpdatesOn:        found.DevicesAutoUpdatesOn,
		UsersApprovalOn:             found.UsersApprovalOn,
		RegionalRoutingOn:           found.RegionalRoutingOn,
		PostureIdentityCollectionOn: found.PostureIdentityCollectionOn,
		HTTPSEnabled:                found.HTTPSEnabled,
		AclsExternallyManagedOn:     found.AclsExternallyManagedOn,
	}}, nil
}

func (r *Registry) tailscaleUsers(ctx context.Context) ([]runtime.TailscaleUserRecord, error) {
	client, err := r.tailnetClient(ctx, "")
	if err != nil {
		return nil, err
	}
	found, err := tailnetJSON(client.ListUsersWithResponse(ctx, ownTailnet))
	if err != nil {
		return nil, tailnetRefused("the users", runtime.TailscaleScopeUsersRead, err)
	}
	out := []runtime.TailscaleUserRecord{}
	for _, user := range found.Users {
		if user.ID == "" {
			continue
		}
		out = append(out, runtime.TailscaleUserRecord{
			ID: user.ID, DisplayName: user.DisplayName, LoginName: user.LoginName,
			Role: user.Role, Status: user.Status,
			Created: stamp(user.Created), LastSeen: stamp(user.LastSeen),
		})
	}
	return out, nil
}

// tailnetOwnKey is the connection's own OAuth client, read through itself:
// the key its client ID names, which Tailscale lets every scope read for the
// key in use (https://tailscale.com/kb/1623/trust-credentials#scopes),
// answering its key type and scopes. HQ judges the credential by
// those scopes. A key read refused leaves them nil: not read, which HQ never
// takes for granted nothing.
func (r *Registry) tailnetOwnKey(ctx context.Context, ref string) (runtime.TailscaleOAuthClientRecord, error) {
	connection, err := r.Supplied.For(runtime.ConnectionProviderTailscale, ref)
	if err != nil {
		return runtime.TailscaleOAuthClientRecord{}, err
	}
	held, err := runtime.Need(connection.OAuthClient)
	if err != nil {
		return runtime.TailscaleOAuthClientRecord{}, err
	}
	client, err := r.tailnetClient(ctx, connection.Ref)
	if err != nil {
		return runtime.TailscaleOAuthClientRecord{}, err
	}
	read := runtime.TailscaleOAuthClientRecord{ConnectionRef: connection.Ref, ID: held.ClientID}
	key, err := tailnetJSON(client.GetKeyWithResponse(ctx, ownTailnet, held.ClientID))
	if code := httpStatus(err); code == 403 || code == 404 {
		return read, nil
	}
	if err != nil {
		return runtime.TailscaleOAuthClientRecord{}, tailnetRefused("the client's own key", "", err)
	}
	// A credential that may not read OAuth keys (oauth_keys:read) is answered
	// the key without its scopes and tags: its grants were not read.
	if key.Scopes == nil {
		return read, nil
	}
	read.KeyType, read.Tags, read.Scopes = &key.KeyType, &key.Tags, &key.Scopes
	return read, nil
}

func (r *Registry) tailscaleOAuthClient(ctx context.Context) ([]runtime.TailscaleOAuthClientRecord, error) {
	read, err := r.tailnetOwnKey(ctx, "")
	if err != nil {
		return nil, err
	}
	return []runtime.TailscaleOAuthClientRecord{read}, nil
}

// tailscaleProbe exchanges the credential and reads its own key, which every
// scope may, so a client the API refuses is found as it is.
func (r *Registry) tailscaleProbe(ctx context.Context, ref string) (ProbeResult, error) {
	if _, err := r.tailnetOwnKey(ctx, ref); err != nil {
		return ProbeResult{}, err
	}
	return ProbeResult{Detail: "OAuth credential accepted.", Reaches: []string{}}, nil
}
