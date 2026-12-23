package host

import (
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"math"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"time"

	"github.com/joeseverino/severino-hq/controller/api"
	"github.com/joeseverino/severino-hq/controller/internal/bounded"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"github.com/joeseverino/severino-hq/controller/runtime"
	"github.com/joeseverino/severino-hq/controller/secretstatus"
)

// Reported is every unit of the shipped set systemd can be asked about by
// name: each shipped unit that is not a template, and each instance of a
// shipped template that a shipped file starts (a timer's or path's Unit=) or
// wants (a drop-in's Wants=). A template has no state of its own; its
// instances do.
func Reported(dir string, shipped []string) ([]string, error) {
	named, err := instancesNamed(dir, shipped, "Unit", "Wants")
	if err != nil {
		return nil, err
	}
	for _, name := range shipped {
		if !strings.Contains(name, "/") && !strings.Contains(name, "@.") {
			named = append(named, name)
		}
	}
	slices.Sort(named)
	return slices.Compact(named), nil
}

// instancesNamed is each instance of a shipped template that a shipped file names
// under one of keys, sorted: an instance has no file of its own, so it
// stands only where a unit names it.
func instancesNamed(dir string, shipped []string, keys ...string) ([]string, error) {
	var named []string
	for _, name := range shipped {
		data, err := os.ReadFile(filepath.Join(dir, name))
		if err != nil {
			return nil, err
		}
		for line := range strings.Lines(string(data)) {
			key, value, ok := strings.Cut(strings.TrimSpace(line), "=")
			if !ok || !slices.Contains(keys, key) {
				continue
			}
			for started := range strings.FieldsSeq(value) {
				if instance(started) && slices.Contains(shipped, template(started)) {
					named = append(named, started)
				}
			}
		}
	}
	slices.Sort(named)
	return slices.Compact(named), nil
}

var unitName = regexp.MustCompile(`^[A-Za-z0-9:_.@-]+$`)

// instance is a unit name made of unit-name characters that starts an
// instance of a template: a@b.service, never a@.service or @b.service.
func instance(name string) bool {
	return unitName.MatchString(name) && strings.Contains(name, "@") &&
		!strings.Contains(name, "@.") && !strings.HasPrefix(name, "@")
}

// template is the template an instance starts, or "" for an instance with no
// unit type, which no template can start.
func template(instance string) string {
	name, argument, _ := strings.Cut(instance, "@")
	_, unitType, found := strings.CutLast(argument, ".")
	if !found {
		return ""
	}
	return name + "@." + unitType
}

// tailnetLimit is far more than one local API answer of any tailnet. One past
// it is refused whole: cut, it would read as a damaged one.
const tailnetLimit = 16 << 20

// Tailnet asks the tailscale daemon this machine is a peer of for one local
// API path. The socket is read and write, so the controller is handed what
// it answered and never the socket.
func Tailnet(ctx context.Context, socket, path string) ([]byte, error) {
	client := &http.Client{
		Timeout: 10 * time.Second,
		Transport: &http.Transport{DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			return (&net.Dialer{}).DialContext(ctx, "unix", socket)
		}},
	}
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, "http://local-tailscaled.sock"+path, http.NoBody)
	if err != nil {
		return nil, err
	}
	response, err := client.Do(request)
	if err != nil {
		return nil, err
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("tailscaled answered %d", response.StatusCode)
	}
	return bounded.Read(response.Body, tailnetLimit, errors.New("tailscaled's answer is larger than one can be"))
}

// tailnetLockStatus is the daemon's answer at /localapi/v0/tka/status, the
// one `tailscale lock status` prints: ipnstate.TailnetLockStatus, each trusted
// key an ipnstate.TKAKey (tailscale.com/ipn/ipnstate/ipnstate.go at v1.104.7).
type tailnetLockStatus struct {
	Enabled       bool `json:"Enabled"`
	NodeKeySigned bool `json:"NodeKeySigned"`
	TrustedKeys   []struct {
		Kind     string            `json:"Kind"`
		Key      string            `json:"Key"`
		Metadata map[string]string `json:"Metadata"`
		Votes    int               `json:"Votes"`
	} `json:"TrustedKeys"`
	FilteredPeers []struct {
		Name     string `json:"Name"`
		StableID string `json:"StableID"`
	} `json:"FilteredPeers"`
}

// LockKey is a tailnet lock public key in the form `tailscale lock remove`
// takes, "tlpub:<hex>". The local API writes the same key as "nlpub:<hex>"
// (key.NLPublic's MarshalText, tailscale.com/types/key/nl.go), and both name
// one key, so every record carries the one form and a key joins by equality.
func LockKey(key string) string {
	key = strings.ToLower(strings.TrimSpace(key))
	if hex, ok := strings.CutPrefix(key, "nlpub:"); ok {
		return "tlpub:" + hex
	}
	return key
}

// tailnetAnswer is what this machine's tailnet daemon answers at path. A host
// with no daemon has none; one whose daemon is stopped, or does not answer as
// it should, is a failed read of what it says, never of no tailnet.
func (c *Controller) tailnetAnswer(ctx context.Context, path, what string) ([]byte, error) {
	answer, err := Tailnet(ctx, c.Tailscaled, path)
	if unreached, ok := errors.AsType[*net.OpError](err); ok && unreached.Op == "dial" && !enabled(c.TailscaledUnit) {
		return nil, errNotHere
	}
	if err != nil {
		return nil, fmt.Errorf("the tailnet daemon did not say its %s: %w", what, err)
	}
	return answer, nil
}

// tailnetLock is tailnet lock as this machine's daemon states it.
func (c *Controller) tailnetLock(ctx context.Context) ([]runtime.HostTailnetLockRecord, error) {
	answer, err := c.tailnetAnswer(ctx, "/localapi/v0/tka/status", "lock status")
	if err != nil {
		return nil, err
	}
	var status tailnetLockStatus
	if err := json.Unmarshal(answer, &status); err != nil {
		return nil, errors.New("the tailnet daemon's answer is not lock status")
	}
	lock := runtime.HostTailnetLockRecord{
		Record: "lock", Enabled: status.Enabled, NodeKeySigned: status.NodeKeySigned,
		Signers: []runtime.TailnetLockSigner{}, LockedOut: []runtime.LockedOutDevice{},
	}
	for _, peer := range status.FilteredPeers {
		lock.LockedOut = append(lock.LockedOut, runtime.LockedOutDevice{NodeID: peer.StableID, DNSName: strings.TrimSuffix(peer.Name, ".")})
	}
	slices.SortFunc(lock.LockedOut, func(a, b runtime.LockedOutDevice) int { return cmp.Compare(a.NodeID, b.NodeID) })
	for _, trusted := range status.TrustedKeys {
		lock.Signers = append(lock.Signers, runtime.TailnetLockSigner{
			Key: LockKey(trusted.Key), Kind: trusted.Kind, Metadata: trusted.Metadata, Votes: trusted.Votes,
		})
	}
	return []runtime.HostTailnetLockRecord{lock}, nil
}

// tailnetNode is a machine in the daemon's status: of ipnstate.PeerStatus
// (tailscale.com/ipn/ipnstate/ipnstate.go), what a device's record holds.
type tailnetNode struct {
	ID             string    `json:"ID"`
	PublicKey      string    `json:"PublicKey"`
	HostName       string    `json:"HostName"`
	DNSName        string    `json:"DNSName"`
	OS             string    `json:"OS"`
	UserID         int64     `json:"UserID"`
	TailscaleIPs   []string  `json:"TailscaleIPs"`
	Tags           []string  `json:"Tags"`
	Addrs          []string  `json:"Addrs"`
	CurAddr        string    `json:"CurAddr"`
	Relay          string    `json:"Relay"`
	RxBytes        int       `json:"RxBytes"`
	TxBytes        int       `json:"TxBytes"`
	LastSeen       time.Time `json:"LastSeen"`
	LastHandshake  time.Time `json:"LastHandshake"`
	KeyExpiry      time.Time `json:"KeyExpiry"`
	Online         bool      `json:"Online"`
	ExitNode       bool      `json:"ExitNode"`
	ExitNodeOption bool      `json:"ExitNodeOption"`
	Active         bool      `json:"Active"`
}

// record is the node as HQ records it, login being its user's name, or "" for
// a user the status does not name.
func (node *tailnetNode) record(login string) runtime.TailscaleDeviceRecord {
	record := runtime.TailscaleDeviceRecord{
		Name:           strings.TrimSpace(node.HostName),
		NodeID:         node.ID,
		PublicKey:      node.PublicKey,
		DNSName:        strings.TrimRight(node.DNSName, "."),
		Os:             node.OS,
		Addresses:      node.TailscaleIPs,
		Online:         node.Online,
		LastSeen:       instant(node.LastSeen),
		KeyExpires:     instant(node.KeyExpiry),
		Active:         node.Active,
		ExitNodeInUse:  node.ExitNode,
		DirectEndpoint: node.CurAddr,
		Endpoints:      node.Addrs,
		Relay:          node.Relay,
		LastHandshake:  instant(node.LastHandshake),
		RxBytes:        node.RxBytes,
		TxBytes:        node.TxBytes,
	}
	// The daemon names an exit node only as one the tailnet hands out: its
	// ExitNodeOption is both default routes among the peer's allowed IPs, so
	// those are routes it advertises and has approved.
	if node.ExitNodeOption {
		routes := []string{"0.0.0.0/0", "::/0"}
		record.AdvertisedRoutes, record.EnabledRoutes = &routes, &routes
	}
	// The daemon leaves Tags out of an untagged node, which its user owns; a
	// tagged one is nobody's, and its user is Tailscale's placeholder.
	if len(node.Tags) > 0 {
		login = ""
	}
	if len(node.Tags) > 0 || login != "" {
		slices.Sort(node.Tags)
		record.Tags, record.User = &node.Tags, &login
	}
	return record
}

// tailnetDevices is the tailnet as this machine's daemon states it, this
// machine first.
func (c *Controller) tailnetDevices(ctx context.Context) ([]runtime.TailscaleDeviceRecord, error) {
	answer, err := c.tailnetAnswer(ctx, "/localapi/v0/status", "status")
	if err != nil {
		return nil, err
	}
	var status struct {
		Self *tailnetNode           `json:"Self"`
		Peer map[string]tailnetNode `json:"Peer"`
		User map[int64]struct {
			LoginName string `json:"LoginName"`
		} `json:"User"`
	}
	if err := json.Unmarshal(answer, &status); err != nil || status.Self == nil {
		return nil, errors.New("the tailnet daemon's answer is not tailnet status")
	}
	self := status.Self.record(status.User[status.Self.UserID].LoginName)
	self.Self = true
	devices := []runtime.TailscaleDeviceRecord{self}
	for _, key := range slices.Sorted(maps.Keys(status.Peer)) {
		peer := status.Peer[key]
		devices = append(devices, peer.record(status.User[peer.UserID].LoginName))
	}
	return slices.DeleteFunc(devices, func(device runtime.TailscaleDeviceRecord) bool { return device.Name == "" }), nil
}

// renderStatus is each renderer's account of itself, a record for each: one
// that left no document it can be read from is a finding in HQ.
func (c *Controller) renderStatus(context.Context) ([]runtime.HostRenderStatusRecord, error) {
	found := make([]runtime.HostRenderStatusRecord, 0, len(Renderers))
	for _, renderer := range Renderers {
		record := runtime.HostRenderStatusRecord{Renderer: renderer.Name, State: runtime.HostRenderStatusRecordStateRead}
		status, reason := readRenderStatus(filepath.Join(c.SecretDir, renderer.Status))
		if record.Status = status; status == nil {
			record.State, record.Reason = runtime.HostRenderStatusRecordStateUnreadable, reason
		}
		found = append(found, record)
	}
	return found, nil
}

// readRenderStatus is the document at path, or the word for why there is none.
func readRenderStatus(path string) (*runtime.SecretRenderStatus, runtime.HostRenderStatusRecordReason) {
	info, err := os.Lstat(path)
	if errors.Is(err, os.ErrNotExist) {
		return nil, runtime.HostRenderStatusRecordReasonMissing
	}
	if err != nil || !info.Mode().IsRegular() {
		return nil, runtime.HostRenderStatusRecordReasonUnreadable
	}
	if info.Size() > secretstatus.MaxBytes {
		return nil, runtime.HostRenderStatusRecordReasonOversized
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, runtime.HostRenderStatusRecordReasonUnreadable
	}
	var said runtime.SecretRenderStatus
	if _, err := secretstatus.Decode(data); err != nil || json.Unmarshal(data, &said) != nil {
		return nil, runtime.HostRenderStatusRecordReasonInvalid
	}
	return &said, ""
}

// lastDependencyRun is how each owner's part of the last dependency update run
// ended, as Renovator records it.
func (c *Controller) lastDependencyRun(context.Context) ([]runtime.GitHubDependencyRunRecord, error) {
	return kept[runtime.GitHubDependencyRunRecord](c, "the last dependency update run", c.DependencyRun)
}

var (
	acceptsOnTailnet = regexp.MustCompile(`(?s)iifname "tailscale0".*dport.*accept`)
	dropsElsewhere   = regexp.MustCompile(`(?s)iifname != "tailscale0".*drop`)
)

// firewall is whether the firewall requires HQ's port to arrive on the
// tailnet interface, distilled from the input chain: one boolean and the
// rule behind it, where the ruleset is a map of every way into the machine.
// A chain that cannot be listed is no firewall only where no unit loads one.
func (c *Controller) firewall(ctx context.Context) ([]runtime.HostFirewallRecord, error) {
	chain, err := c.Command(ctx, "nft", "list", "chain", "inet", "host_filter", "input").Output()
	if err != nil && !enabled(c.NftablesUnit) {
		return nil, errNotHere
	}
	if err != nil {
		return nil, fmt.Errorf("the firewall's input chain could not be read: %w", err)
	}
	return []runtime.HostFirewallRecord{ReadFirewall(chain, c.Now())}, nil
}

// ReadFirewall distils the `nft list chain inet host_filter input` output.
func ReadFirewall(chain []byte, now time.Time) runtime.HostFirewallRecord {
	return runtime.HostFirewallRecord{
		Record:                  "interface-binding",
		Interface:               "tailscale0",
		AcceptRequiresInterface: acceptsOnTailnet.Match(chain),
		ForeignInterfaceDropped: dropsElsewhere.Match(chain),
		ReadAt:                  now.UTC().Format(time.RFC3339),
	}
}

var filesystemMount = api.MustAdmit("HostFilesystemRecord", "properties", "mount")

// filesystems is the space on each real filesystem, which root asks since a
// statfs in the container answers for its overlay. A mount whose name the
// contract does not admit is left out, never a refusal of the rest.
func (c *Controller) filesystems(context.Context) ([]runtime.HostFilesystemRecord, error) {
	table, err := os.ReadFile(c.MountTable)
	if err != nil {
		return nil, fmt.Errorf("the filesystems' space could not be read: %w", err)
	}
	mounted, err := hostcore.ReadFilesystems(table, c.Statfs)
	if err != nil {
		return nil, fmt.Errorf("the filesystems' space could not be read: %w", err)
	}
	readAt := c.Now().UTC().Format(time.RFC3339)
	found := []runtime.HostFilesystemRecord{}
	for _, space := range mounted {
		if !filesystemMount(space.Mount) || space.TotalBytes > math.MaxInt64 || space.FreeBytes > space.TotalBytes {
			continue
		}
		found = append(found, runtime.HostFilesystemRecord{
			Mount:      space.Mount,
			FreeBytes:  int(space.FreeBytes), //nolint:gosec // G115: FreeBytes is at most TotalBytes, which the loop refuses past math.MaxInt64
			TotalBytes: int(space.TotalBytes),
			ReadAt:     readAt,
		})
	}
	return found, nil
}

// reboot is whether the machine waits on a restart and what logind has
// scheduled, which the container can see neither of.
func (c *Controller) reboot(ctx context.Context) ([]runtime.HostRebootRecord, error) {
	scheduled, err := c.Command(ctx, hostcore.ScheduledShutdown[0], hostcore.ScheduledShutdown[1:]...).Output()
	if err != nil {
		return nil, fmt.Errorf("logind did not say what shutdown is scheduled: %w", err)
	}
	reading, err := hostcore.ReadReboot(c.RebootRequired, c.Born, scheduled, c.Now())
	if err != nil {
		return nil, fmt.Errorf("whether the machine waits on a restart could not be read: %w", err)
	}
	record, err := RebootRecord(reading)
	if err != nil {
		return nil, err
	}
	return []runtime.HostRebootRecord{record}, nil
}

var (
	rebootPackage         = api.MustPattern("HostRebootRecord", "properties", "packages", "items")
	rebootPackages        = api.MustLimit("HostRebootRecord", "properties", "packages", "maxItems")
	rebootAction          = api.MustPattern("HostRebootRecord", "properties", "scheduled_action")
	rebootInstant         = api.MustPattern("HostRebootRecord", "properties", "read_at")
	rebootOptionalInstant = api.MustPattern("HostRebootRecord", "properties", "since")
)

// RebootRecord is a machine's reading as the record, whichever machine took
// it: this one or an edge. A package whose name the contract does not admit
// is left out, and the list stops at the contract's count.
func RebootRecord(reading hostcore.RebootReading) (runtime.HostRebootRecord, error) {
	record := runtime.HostRebootRecord(reading)
	if !rebootInstant.MatchString(record.ReadAt) || !rebootOptionalInstant.MatchString(record.Since) ||
		!rebootOptionalInstant.MatchString(record.ScheduledAt) || !rebootAction.MatchString(record.ScheduledAction) ||
		(record.ScheduledAction == "") != (record.ScheduledAt == "") {
		return runtime.HostRebootRecord{}, &runtime.ProviderError{Message: "the restart reading says a time or an action no reading can"}
	}
	record.Packages = []string{}
	for _, name := range reading.Packages {
		if len(record.Packages) < rebootPackages && rebootPackage.MatchString(name) {
			record.Packages = append(record.Packages, name)
		}
	}
	return record, nil
}
