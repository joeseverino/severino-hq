package providers

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"net/url"
	"os"
	"slices"
	"strings"
	"time"

	"github.com/joeseverino/severino-hq/controller/internal/mask"
	"github.com/joeseverino/severino-hq/controller/runtime"
	tsapi "tailscale.com/client/tailscale/v2"
)

// tailnetAPI is the default control server; a connection's <PREFIX>_URL
// replaces it. Tailscale publishes no description to vendor and the official
// client keeps its default unexported, so this is its one statement here.
const tailnetAPI = "https://api.tailscale.com/api/v2"

// tailnetClient is one connection's access to the Tailscale API: its base URL
// and the token exchanged for it. Every tailnet request goes through call.
type tailnetClient struct {
	r     *Registry
	base  string
	token string
}

// tailnetBase is where the tailnet API lives: TailnetURL, else the public one.
func (r *Registry) tailnetBase() string {
	if base := strings.TrimRight(strings.TrimSpace(r.TailnetURL), "/"); base != "" {
		return base
	}
	return tailnetAPI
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
	return tailnetClient{r: r, base: r.tailnetBase(), token: token}, nil
}

// call sends one request to the tailnet API: base URL and bearer auth are set
// here, extra carries the headers that differ per call.
func (c tailnetClient) call(ctx context.Context, method, path string, extra map[string]string, body any) (json.RawMessage, error) {
	return c.r.HTTP.Request(ctx, c.base+path, method, c.headers(extra), body)
}

// callHeader is a GET that also returns one response header.
func (c tailnetClient) callHeader(ctx context.Context, path string, extra map[string]string, name string) (json.RawMessage, string, error) {
	answer, err := c.r.HTTP.Exchange(ctx, c.base+path, "GET", c.headers(extra), nil)
	return answer.Body, answer.Header.Get(name), err
}

func (c tailnetClient) headers(extra map[string]string) map[string]string {
	headers := map[string]string{"Authorization": "Bearer " + c.token}
	maps.Copy(headers, extra)
	return headers
}

var jsonBody = map[string]string{"Content-Type": "application/json"}

// tailnet is a path under the tailnet this credential belongs to.
func tailnet(path string) string { return "/tailnet/-/" + path }

// tailnetDevicePath is a path under one device.
func tailnetDevicePath(identifier, tail string) string {
	return "/device/" + url.PathEscape(identifier) + "/" + tail
}

// tailnetNode is one node of the local daemon's status (Self, or a Peer). The
// official API client does not model the daemon's local API.
type tailnetNode struct {
	ID             string   `json:"ID"`
	HostName       string   `json:"HostName"`
	PublicKey      string   `json:"PublicKey"`
	DNSName        string   `json:"DNSName"`
	Online         bool     `json:"Online"`
	LastSeen       string   `json:"LastSeen"`
	KeyExpiry      string   `json:"KeyExpiry"`
	TailscaleIPs   []string `json:"TailscaleIPs"`
	OS             string   `json:"OS"`
	ExitNode       bool     `json:"ExitNode"`
	ExitNodeOption bool     `json:"ExitNodeOption"`
	CurAddr        string   `json:"CurAddr"`
	Addrs          []string `json:"Addrs"`
	Relay          string   `json:"Relay"`
	LastHandshake  string   `json:"LastHandshake"`
	Active         bool     `json:"Active"`
	RxBytes        int64    `json:"RxBytes"`
	TxBytes        int64    `json:"TxBytes"`
}

type tailnetToken struct {
	AccessToken string `json:"access_token"`
}

// tailnetResolver is one nameserver: Tailscale writes it as an address string
// or as the official resolver object.
type tailnetResolver tsapi.DNSConfigurationResolver

func (r *tailnetResolver) UnmarshalJSON(data []byte) error {
	var address string
	if json.Unmarshal(data, &address) == nil {
		*r = tailnetResolver{Address: address}
		return nil
	}
	var resolver tsapi.DNSConfigurationResolver
	if err := json.Unmarshal(data, &resolver); err != nil {
		return fmt.Errorf("a resolver is an address or an object: %w", err)
	}
	*r = tailnetResolver(resolver)
	return nil
}

func resolverAddresses(list []tailnetResolver) []string {
	found := []string{}
	for _, resolver := range list {
		if resolver.Address != "" {
			found = append(found, resolver.Address)
		}
	}
	return found
}

// tailnetDNSConfiguration is tsapi.DNSConfiguration with resolvers that accept
// either shape.
type tailnetDNSConfiguration struct {
	Nameservers []tailnetResolver                 `json:"nameservers"`
	Preferences tsapi.DNSConfigurationPreferences `json:"preferences"`
	SearchPaths []string                          `json:"searchPaths"`
	SplitDNS    map[string][]tailnetResolver      `json:"splitDNS"`
}

// tailnetSettings is tsapi.TailnetSettings with every field optional: a
// setting the credential may not see is withheld (null or absent), not false.
type tailnetSettings struct {
	DevicesApprovalOn           *bool `json:"devicesApprovalOn"`
	DevicesKeyDurationDays      *int  `json:"devicesKeyDurationDays"`
	DevicesAutoUpdatesOn        *bool `json:"devicesAutoUpdatesOn"`
	UsersApprovalOn             *bool `json:"usersApprovalOn"`
	RegionalRoutingOn           *bool `json:"regionalRoutingOn"`
	PostureIdentityCollectionOn *bool `json:"postureIdentityCollectionOn"`
	HTTPSEnabled                *bool `json:"httpsEnabled"`
	ACLsExternallyManagedOn     *bool `json:"aclsExternallyManagedOn"`
}

// TailnetReachRule and the records after it are what the Tailscale readers
// report.
type TailnetReachRule struct {
	Who  []string `json:"who"`
	To   []string `json:"to"`
	Line *int     `json:"line"`
}
type TailnetReach struct {
	Port  int                `json:"port"`
	Who   []string           `json:"who"`
	Rules []TailnetReachRule `json:"rules"`
}

// TailscaleDeviceRecord is one machine on the tailnet. KeyExpiryDisabled is
// present only when the API described the device. NodeID is Tailscale's
// stable id for the device (the API's nodeId, the daemon's StableID), which
// outlives a re-authentication that rotates PublicKey.
type TailscaleDeviceRecord struct {
	Name             string         `json:"name"`
	NodeID           string         `json:"node_id"`
	PublicKey        string         `json:"public_key"`
	DNSName          string         `json:"dns_name"`
	Online           bool           `json:"online"`
	LastSeen         string         `json:"last_seen"`
	KeyExpires       string         `json:"key_expires"`
	Addresses        []string       `json:"addresses"`
	OS               string         `json:"os"`
	ExitNodeInUse    bool           `json:"exit_node_in_use"`
	Self             bool           `json:"self"`
	DirectEndpoint   string         `json:"direct_endpoint"`
	Endpoints        []string       `json:"endpoints"`
	Relay            string         `json:"relay"`
	LastHandshake    string         `json:"last_handshake"`
	Active           bool           `json:"active"`
	RxBytes          int64          `json:"rx_bytes"`
	TxBytes          int64          `json:"tx_bytes"`
	Reach            []TailnetReach `json:"reach"`
	User             string         `json:"user"`
	Tags             []string       `json:"tags"`
	AdvertisedRoutes []string       `json:"advertised_routes"`
	EnabledRoutes    []string       `json:"enabled_routes"`
	Authorized       bool           `json:"authorized"`
	LockError        string         `json:"lock_error"`
	LockKey          string         `json:"lock_key"`
	UpdateAvailable  bool           `json:"update_available"`
	ClientVersion    string         `json:"client_version"`
	// AutoUpdate is whether the client updates itself (the posture attribute
	// node:tsAutoUpdate); null where it went unread, never false.
	AutoUpdate        *bool `json:"auto_update"`
	SSHEnabled        bool  `json:"ssh_enabled"`
	BlocksIncoming    bool  `json:"blocks_incoming"`
	External          bool  `json:"external"`
	KeyExpiryDisabled *bool `json:"key_expiry_disabled,omitempty"`
}

type TailscaleDNSRecord struct {
	Record           string              `json:"record"`
	Nameservers      []string            `json:"nameservers"`
	OverrideLocalDNS bool                `json:"override_local_dns"`
	MagicDNS         bool                `json:"magic_dns"`
	SearchPaths      []string            `json:"search_paths"`
	SplitDNS         map[string][]string `json:"split_dns"`
}

// TailscaleSettingsRecord is the tailnet's settings; a withheld one is null.
type TailscaleSettingsRecord struct {
	Record                      string `json:"record"`
	DevicesApprovalOn           *bool  `json:"devices_approval_on"`
	DevicesKeyDurationDays      *int   `json:"devices_key_duration_days"`
	DevicesAutoUpdatesOn        *bool  `json:"devices_auto_updates_on"`
	UsersApprovalOn             *bool  `json:"users_approval_on"`
	RegionalRoutingOn           *bool  `json:"regional_routing_on"`
	PostureIdentityCollectionOn *bool  `json:"posture_identity_collection_on"`
	HTTPSEnabled                *bool  `json:"https_enabled"`
	ACLsExternallyManagedOn     *bool  `json:"acls_externally_managed_on"`
}

type TailscaleUserRecord struct {
	ID          string `json:"id"`
	DisplayName string `json:"display_name"`
	LoginName   string `json:"login_name"`
	Role        string `json:"role"`
	Status      string `json:"status"`
	Created     string `json:"created"`
	LastSeen    string `json:"last_seen"`
}

func (r *Registry) admitTailscale() {
	act(r, runtime.ResourceKindTailscaleDevice, "reconcile", r.tailscaleDeviceReconcile)
	act(r, runtime.ResourceKindTailscaleDevice, "approve-routes", r.tailscaleApproveRoutes)
	r.reader(runtime.ResourceKindTailscaleDevice, r.tailscaleDeviceInventory)
	r.readsHeld(runtime.ResourceKindTailscaleDevice, func() bool { return r.Env.TailnetStatus != "" })

	act(r, runtime.ResourceKindTailscalePolicy, "reconcile", r.tailnetPolicyReconcile)
	r.reader(runtime.ResourceKindTailscalePolicy, r.tailnetPolicyInventory)

	r.reader(runtime.ResourceKindTailscaleDNS, r.tailscaleDNS)
	r.reader(runtime.ResourceKindTailscaleSettings, r.tailscaleSettings)
	r.reader(runtime.ResourceKindTailscaleUser, r.tailscaleUsers)
	r.reader(runtime.ResourceKindTailscaleOAuthClient, r.tailscaleOAuthClient)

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
	raw, err := cached(ctx, "tailscale-token:"+connection.Ref, func() (json.RawMessage, error) {
		data := url.Values{"client_id": {client.ClientID}, "client_secret": {client.ClientSecret.Reveal()}}
		answer, err := r.HTTP.Request(ctx, r.tailnetBase()+"/oauth/token", "POST", map[string]string{
			"Content-Type": "application/x-www-form-urlencoded",
		}, data)
		if code := httpStatus(err); code != 0 {
			reason := fmt.Sprintf("tailscale refused the credential for %s (%d): it must be an OAuth client, not an API key", connectionRef, code)
			return nil, &ProviderError{Message: reason, Failure: runtime.FailureClassCredential, Reason: reason, HTTPStatus: code}
		}
		if err != nil {
			return nil, fmt.Errorf("tailscale token request: %w", err)
		}
		token, err := decodeTailnet[tailnetToken](answer, "tailscale token answer")
		if err != nil {
			return nil, err
		}
		if token.AccessToken == "" {
			return nil, &ProviderError{Message: "tailscale returned no access token"}
		}
		return json.Marshal(token.AccessToken)
	})
	if err != nil {
		return "", err
	}
	var token string
	if err := json.Unmarshal(raw, &token); err != nil {
		return "", err
	}
	mask.Learn(token)
	return token, nil
}

// httpStatus is the provider's non-2xx status behind err, or 0.
func httpStatus(err error) int {
	if provider, ok := errors.AsType[*ProviderError](err); ok {
		return provider.HTTPStatus
	}
	return 0
}

// decodeTailnet decodes one answer strictly: an empty answer or one of the
// wrong shape is an error naming what was read.
func decodeTailnet[T any](raw json.RawMessage, what string) (T, error) {
	if len(raw) == 0 || string(raw) == "null" {
		var empty T
		return empty, &ProviderError{Message: what + " is empty"}
	}
	return decodeAs[T](raw, what+" is unreadable")
}

// tailnetRefused classifies one refused tailnet request. The token was just
// exchanged, so 403, and 404 on some endpoints, is a missing scope; 401 is the
// token refused.
func tailnetRefused(what string, scope runtime.TailscaleScope, code int) error {
	switch code {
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

// tailnetGet reads one endpoint of the client's tailnet into its response
// type. A refusal names the scope the read needs.
func tailnetGet[T any](ctx context.Context, c tailnetClient, path, what string, scope runtime.TailscaleScope) (T, error) {
	raw, err := c.call(ctx, "GET", tailnet(path), map[string]string{"Accept": "application/json"}, nil)
	if code := httpStatus(err); code != 0 {
		var zero T
		return zero, tailnetRefused(what, scope, code)
	}
	if err != nil {
		var zero T
		return zero, fmt.Errorf("read %s: %w", what, err)
	}
	return decodeTailnet[T](raw, what)
}

// tailnetRead is tailnetGet through the default tailscale connection.
func tailnetRead[T any](ctx context.Context, r *Registry, path, what string, scope runtime.TailscaleScope) (T, error) {
	client, err := r.tailnetClient(ctx, "")
	if err != nil {
		var zero T
		return zero, err
	}
	return tailnetGet[T](ctx, client, path, what, scope)
}

func (c tailnetClient) tailnetAPIDevices(ctx context.Context) ([]tsapi.Device, error) {
	answer, err := tailnetGet[struct {
		Devices []tsapi.Device `json:"devices"`
	}](ctx, c, "devices?fields=all", "the tailnet device list", runtime.TailscaleScopeDevicesCoreRead)
	if err != nil {
		return nil, err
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
	raw, err := c.call(ctx, "GET", tailnetDevicePath(nodeID, "attributes"), map[string]string{"Accept": "application/json"}, nil)
	if err != nil {
		return nil
	}
	var answer struct {
		Attributes map[string]any `json:"attributes"`
	}
	if json.Unmarshal(raw, &answer) != nil {
		return nil
	}
	if on, ok := answer.Attributes["node:tsAutoUpdate"].(bool); ok {
		return &on
	}
	return nil
}

// errNoTailnetReading is a controller started without the local daemon's status.
var errNoTailnetReading = &ProviderError{Message: "HQ was not given a tailnet reading on this machine"}

// readTailnetNodes reads the tailnet status file: Self first, then each Peer
// in the order the file lists them.
func (r *Registry) readTailnetNodes() ([]tailnetNode, error) {
	statusFile := r.Env.TailnetStatus
	if statusFile == "" {
		return nil, errNoTailnetReading
	}
	data, err := os.ReadFile(statusFile)
	if err != nil {
		return nil, &ProviderError{Message: "the tailnet reading is missing; it is taken from the local daemon before this container starts", Err: err}
	}
	var status struct {
		Self *tailnetNode    `json:"Self"`
		Peer json.RawMessage `json:"Peer"`
	}
	if err := json.Unmarshal(data, &status); err != nil {
		return nil, &ProviderError{Message: "the tailnet reading is not readable status", Err: err}
	}
	nodes := []tailnetNode{}
	if status.Self != nil {
		nodes = append(nodes, *status.Self)
	}
	peers, err := orderedValues[tailnetNode](status.Peer)
	if err != nil {
		return nil, &ProviderError{Message: "the tailnet reading is not readable status", Err: err}
	}
	return append(nodes, peers...), nil
}

// orderedValues decodes a JSON object's values in the order they appear.
func orderedValues[T any](raw json.RawMessage) ([]T, error) {
	out := []T{}
	if len(raw) == 0 || string(raw) == "null" {
		return out, nil
	}
	decoder := json.NewDecoder(bytes.NewReader(raw))
	if token, err := decoder.Token(); err != nil || token != json.Delim('{') {
		return nil, errors.New("not an object")
	}
	for decoder.More() {
		if _, err := decoder.Token(); err != nil {
			return nil, err
		}
		var value T
		if err := decoder.Decode(&value); err != nil {
			return nil, err
		}
		out = append(out, value)
	}
	return out, nil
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

// stampText is a time the daemon wrote as text, through stamp: Go writes an
// unset time.Time as 0001-01-01T00:00:00Z, which names no moment.
func stampText(text string) string {
	moment, err := time.Parse(time.RFC3339, text)
	if err != nil {
		return text
	}
	return stamp(moment)
}

func tailnetRecord(node tailnetNode) (TailscaleDeviceRecord, bool) {
	name := strings.TrimSpace(node.HostName)
	if name == "" {
		return TailscaleDeviceRecord{}, false
	}
	// The daemon names an exit node only as one the tailnet hands out: its
	// ExitNodeOption is both default routes among the peer's allowed IPs, so
	// those are routes it advertises and has approved.
	routes := []string{}
	if node.ExitNodeOption {
		routes = slices.Clone(exitRoutes)
	}
	return TailscaleDeviceRecord{
		Name:             name,
		NodeID:           node.ID,
		AdvertisedRoutes: routes,
		EnabledRoutes:    slices.Clone(routes),
		PublicKey:        node.PublicKey,
		DNSName:          strings.TrimRight(node.DNSName, "."),
		Online:           node.Online,
		LastSeen:         stampText(node.LastSeen),
		KeyExpires:       stampText(node.KeyExpiry),
		Addresses:        nonNil(node.TailscaleIPs),
		OS:               node.OS,
		ExitNodeInUse:    node.ExitNode,
		DirectEndpoint:   node.CurAddr,
		Endpoints:        nonNil(node.Addrs),
		Relay:            node.Relay,
		LastHandshake:    stampText(node.LastHandshake),
		Active:           node.Active,
		RxBytes:          node.RxBytes,
		TxBytes:          node.TxBytes,
	}, true
}

func apiDeviceRecord(device tsapi.Device) (TailscaleDeviceRecord, bool) {
	name := strings.TrimSpace(device.Hostname)
	if name == "" {
		return TailscaleDeviceRecord{}, false
	}
	keyExpires := stamp(device.Expires.Time)
	if device.KeyExpiryDisabled {
		keyExpires = ""
	}
	lastSeen := ""
	if device.LastSeen != nil {
		lastSeen = stamp(device.LastSeen.Time)
	}
	endpoints := []string{}
	if device.ClientConnectivity != nil {
		endpoints = nonNil(device.ClientConnectivity.Endpoints)
	}
	return TailscaleDeviceRecord{
		Name:       name,
		NodeID:     device.NodeID,
		PublicKey:  device.NodeKey,
		DNSName:    strings.TrimRight(device.Name, "."),
		Online:     device.ConnectedToControl,
		LastSeen:   lastSeen,
		KeyExpires: keyExpires,
		Addresses:  nonNil(device.Addresses),
		OS:         device.OS,
		Endpoints:  endpoints,
	}, true
}

// exitRoutes make a device an exit node, in order: both default routes.
var exitRoutes = []string{"0.0.0.0/0", "::/0"}

func identitiesFrom(devices []tsapi.Device) map[string]tsapi.Device {
	found := map[string]tsapi.Device{}
	for _, device := range devices {
		if device.Hostname != "" {
			found[device.Hostname] = device
		}
	}
	return found
}

// localTailnetDevices is the tailnet as the local daemon sees it; the first
// record is this machine.
func (r *Registry) localTailnetDevices() ([]TailscaleDeviceRecord, error) {
	nodes, err := r.readTailnetNodes()
	if err != nil {
		return nil, err
	}
	found := []TailscaleDeviceRecord{}
	for _, node := range nodes {
		if record, ok := tailnetRecord(node); ok {
			found = append(found, record)
		}
	}
	if len(found) > 0 {
		found[0].Self = true
	}
	return found, nil
}

// tailscaleDeviceInventory reads the tailnet from the local daemon when this
// controller has its status, else from the API. The API, when it answers,
// adds each device's identity and routes either way.
func (r *Registry) tailscaleDeviceInventory(ctx context.Context) ([]any, error) {
	devices := []TailscaleDeviceRecord{}
	identities := map[string]tsapi.Device{}
	var api *tailnetClient
	if r.Env.TailnetStatus != "" {
		local, err := r.localTailnetDevices()
		if err != nil {
			return nil, err
		}
		devices = local
		if client, err := r.tailnetClient(ctx, ""); err == nil {
			if apiDevices, err := client.tailnetAPIDevices(ctx); err == nil {
				identities = identitiesFrom(apiDevices)
				api = &client
			}
		}
	} else {
		client, err := r.tailnetClient(ctx, "")
		if err != nil {
			return nil, fmt.Errorf("no tailnet reading and no tailnet credential: %w", err)
		}
		apiDevices, err := client.tailnetAPIDevices(ctx)
		if err != nil {
			return nil, err
		}
		for _, device := range apiDevices {
			if record, ok := apiDeviceRecord(device); ok {
				devices = append(devices, record)
			}
		}
		identities = identitiesFrom(apiDevices)
		api = &client
	}

	reach := r.reachByDevice(ctx, devices)
	found := []any{}
	for _, device := range devices {
		device.Reach = reach[device.Name]
		if device.Reach == nil {
			device.Reach = []TailnetReach{}
		}
		identity, known := identities[device.Name]
		device.User = identity.User
		device.Tags = sortedCopy(identity.Tags)
		device.LockError = identity.TailnetLockError
		device.LockKey = lockKey(identity.TailnetLockKey)
		device.UpdateAvailable = identity.UpdateAvailable
		device.ClientVersion = identity.ClientVersion
		device.SSHEnabled = identity.SSHEnabled
		device.BlocksIncoming = identity.BlocksIncomingConnections
		device.External = identity.IsExternal
		if known && api != nil {
			device.AutoUpdate = api.tailnetAutoUpdate(ctx, identity.NodeID)
		}
		if known {
			disabled := identity.KeyExpiryDisabled
			device.KeyExpiryDisabled = &disabled
			device.Authorized = identity.Authorized
			// The API's routes, unapproved ones among them, stand in for
			// the daemon's approved exit routes.
			device.AdvertisedRoutes = sortedCopy(identity.AdvertisedRoutes)
			device.EnabledRoutes = sortedCopy(identity.EnabledRoutes)
		} else {
			// The local daemon lists only devices the tailnet admitted.
			device.Authorized = true
		}
		found = append(found, device)
	}
	return found, nil
}

func noDevice(name string) error {
	return &ProviderError{Message: fmt.Sprintf("no device called %q is on the tailnet this machine can see", name)}
}

// tailnetDeviceID is the device's stable id, from the local reading rather than the API.
func (r *Registry) tailnetDeviceID(name string) (string, error) {
	nodes, err := r.readTailnetNodes()
	if err != nil {
		return "", err
	}
	for _, node := range nodes {
		if strings.TrimSpace(node.HostName) == name && node.ID != "" {
			return node.ID, nil
		}
	}
	return "", noDevice(name)
}

// tailnetDeviceState is what the local reading says about one device now.
func (r *Registry) tailnetDeviceState(name string) (TailnetDeviceStatus, error) {
	devices, err := r.localTailnetDevices()
	if err != nil {
		return TailnetDeviceStatus{}, err
	}
	for _, record := range devices {
		if record.Name == name {
			return TailnetDeviceStatus{Name: name, Online: record.Online, KeyExpires: record.KeyExpires, KeyExpiryDisabled: record.KeyExpires == ""}, nil
		}
	}
	return TailnetDeviceStatus{}, noDevice(name)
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

func (r *Registry) tailscaleDeviceReconcile(ctx context.Context, spec TailnetDeviceSpec, _ struct{}, apply bool) (Result, error) {
	name, wanted := spec.Name, spec.KeyExpiryDisabled
	current, err := r.tailnetDeviceState(name)
	if err != nil {
		return Result{}, err
	}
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
	identifier, err := r.tailnetDeviceID(name)
	if err != nil {
		return Result{}, err
	}
	client, err := r.tailnetClient(ctx, spec.ConnectionRef)
	if err != nil {
		return Result{}, err
	}
	if _, err := client.call(ctx, "POST", tailnetDevicePath(identifier, "key"), jsonBody, tsapi.DeviceKey{KeyExpiryDisabled: wanted}); err != nil {
		return Result{}, tailnetWriteFailed("the key change for "+name, runtime.TailscaleScopeDevicesCore, err)
	}
	status := TailnetDeviceStatus{Name: name, Online: current.Online, KeyExpiryDisabled: wanted}
	message := name + " has an expiry date again."
	if wanted {
		message = name + " now stays on the tailnet."
	}
	return result(true, status, "Reconciled", "The device is as declared.", message), nil
}

func (r *Registry) tailscaleApproveRoutes(ctx context.Context, spec TailnetDeviceSpec, _ struct{}, apply bool) (Result, error) {
	name := spec.Name
	identifier, err := r.tailnetDeviceID(name)
	if err != nil {
		return Result{}, err
	}
	client, err := r.tailnetClient(ctx, spec.ConnectionRef)
	if err != nil {
		return Result{}, err
	}
	routesPath := tailnetDevicePath(identifier, "routes")
	raw, err := client.call(ctx, "GET", routesPath, nil, nil)
	if err != nil {
		return Result{}, tailnetWriteFailed("the route read for "+name, runtime.TailscaleScopeDevicesRoutesRead, err)
	}
	current, err := decodeTailnet[tsapi.DeviceRoutes](raw, "the routes of "+name)
	if err != nil {
		return Result{}, err
	}
	advertised := sortedCopy(current.Advertised)
	enabled := sortedCopy(current.Enabled)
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
	status := TailnetRouteStatus{Name: name, AdvertisedRoutes: advertised, EnabledRoutes: enabled}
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
	answer, err := client.call(ctx, "POST", routesPath, jsonBody, map[string][]string{"routes": advertised})
	if err != nil {
		return Result{}, tailnetWriteFailed("the route approval for "+name, runtime.TailscaleScopeDevicesRoutes, err)
	}
	approved, err := decodeTailnet[tsapi.DeviceRoutes](answer, "the approved routes of "+name)
	if err != nil {
		return Result{}, err
	}
	status.EnabledRoutes = sortedCopy(approved.Enabled)
	return result(true, status, "Reconciled", "The advertised routes are approved.", fmt.Sprintf("Approved %s for %s.", strings.Join(pending, ", "), name)), nil
}

func (r *Registry) tailscaleDNS(ctx context.Context) ([]any, error) {
	found, err := tailnetRead[tailnetDNSConfiguration](ctx, r, "dns/configuration", "the DNS configuration", runtime.TailscaleScopeDNSRead)
	if err != nil {
		return nil, err
	}
	splitDNS := map[string][]string{}
	for domain, resolvers := range found.SplitDNS {
		splitDNS[domain] = resolverAddresses(resolvers)
	}
	return []any{TailscaleDNSRecord{
		Record:           "dns",
		Nameservers:      resolverAddresses(found.Nameservers),
		OverrideLocalDNS: found.Preferences.OverrideLocalDNS,
		MagicDNS:         found.Preferences.MagicDNS,
		SearchPaths:      nonNil(found.SearchPaths),
		SplitDNS:         splitDNS,
	}}, nil
}

func (r *Registry) tailscaleSettings(ctx context.Context) ([]any, error) {
	found, err := tailnetRead[tailnetSettings](ctx, r, "settings", "the settings", runtime.TailscaleScopeFeatureSettingsRead)
	if err != nil {
		return nil, err
	}
	for _, part := range []struct {
		key   string
		name  runtime.ReadingPartName
		value *bool
	}{{"httpsEnabled", runtime.PartHTTPS, found.HTTPSEnabled}, {"aclsExternallyManagedOn", runtime.PartACLManagement, found.ACLsExternallyManagedOn}} {
		if part.value == nil {
			refuse(ctx, part.name, "", "", &ProviderError{Message: "tailscale withheld " + part.key, Failure: runtime.FailureClassPermission})
		}
	}
	return []any{TailscaleSettingsRecord{
		Record:                      "settings",
		DevicesApprovalOn:           found.DevicesApprovalOn,
		DevicesKeyDurationDays:      found.DevicesKeyDurationDays,
		DevicesAutoUpdatesOn:        found.DevicesAutoUpdatesOn,
		UsersApprovalOn:             found.UsersApprovalOn,
		RegionalRoutingOn:           found.RegionalRoutingOn,
		PostureIdentityCollectionOn: found.PostureIdentityCollectionOn,
		HTTPSEnabled:                found.HTTPSEnabled,
		ACLsExternallyManagedOn:     found.ACLsExternallyManagedOn,
	}}, nil
}

func (r *Registry) tailscaleUsers(ctx context.Context) ([]any, error) {
	found, err := tailnetRead[struct {
		Users []tsapi.User `json:"users"`
	}](ctx, r, "users", "the users", runtime.TailscaleScopeUsersRead)
	if err != nil {
		return nil, err
	}
	out := []any{}
	for _, user := range found.Users {
		if user.ID == "" {
			continue
		}
		out = append(out, TailscaleUserRecord{
			ID: user.ID, DisplayName: user.DisplayName, LoginName: user.LoginName,
			Role: string(user.Role), Status: string(user.Status),
			Created: stamp(user.Created), LastSeen: stamp(user.LastSeen),
		})
	}
	return out, nil
}

// tailnetOwnKey is the connection's own OAuth client, read through itself:
// the key its client ID names, which Tailscale lets every scope read for the
// key in use (https://tailscale.com/kb/1623/trust-credentials#scopes),
// answering its key type and scopes (tsapi.Key). HQ judges the credential by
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
	raw, err := client.call(ctx, "GET", tailnet("keys/"+url.PathEscape(held.ClientID)), map[string]string{"Accept": "application/json"}, nil)
	switch code := httpStatus(err); {
	case code == 403 || code == 404:
		return read, nil
	case code != 0:
		return runtime.TailscaleOAuthClientRecord{}, tailnetRefused("the client's own key", "", code)
	case err != nil:
		return runtime.TailscaleOAuthClientRecord{}, fmt.Errorf("read the client's own key: %w", err)
	}
	key, err := decodeTailnet[tsapi.Key](raw, "the client's own key")
	if err != nil {
		return runtime.TailscaleOAuthClientRecord{}, err
	}
	// A credential that may not read OAuth keys (oauth_keys:read) is answered
	// the key without its scopes and tags: its grants were not read.
	if key.Scopes == nil {
		return read, nil
	}
	read.KeyType, read.Tags, read.Scopes = key.KeyType, key.Tags, &key.Scopes
	return read, nil
}

func (r *Registry) tailscaleOAuthClient(ctx context.Context) ([]any, error) {
	read, err := r.tailnetOwnKey(ctx, "")
	if err != nil {
		return nil, err
	}
	return []any{read}, nil
}

// tailscaleProbe exchanges the credential and reads its own key, which every
// scope may, so a client the API refuses is found as it is.
func (r *Registry) tailscaleProbe(ctx context.Context, ref string) (ProbeResult, error) {
	if _, err := r.tailnetOwnKey(ctx, ref); err != nil {
		return ProbeResult{}, err
	}
	return ProbeResult{Detail: "OAuth credential accepted.", Reaches: []string{}}, nil
}
