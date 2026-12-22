package providers

import (
	"cmp"
	"context"
	"encoding/json"
	jsonv2 "encoding/json/v2"
	"errors"
	"io"
	"io/fs"
	"maps"
	"net"
	"os"
	"slices"
	"strconv"
	"strings"
	"sync"

	"github.com/joeseverino/severino-hq/controller/api"
	"github.com/joeseverino/severino-hq/controller/runtime"
	"github.com/joeseverino/severino-hq/controller/secretstatus"
)

// Readings of the host the controller runs on: its firewall, its perimeter,
// what its secret renderers say about their own runs, in host_tailnet_lock.go
// its daemon's tailnet lock status, in host_units.go the state of its systemd
// units, in host_filesystem.go the space on its filesystems, in
// host_reboot.go whether it and each edge wait on a restart and, in
// host_rehearsal.go, what each page cost in the last release's rehearsal.

// PublishedContainer is a container the sweep found and the ports it publishes.
// Host is the environment's connection ref, HostAddress its address.
type PublishedContainer struct {
	Host        string
	HostAddress string
	Ports       []int
}

// perimeterReading is what the perimeter operation prints on the edge.
type perimeterReading struct {
	PublicAddresses string `json:"public_addresses"`
	FirewallUnit    string `json:"firewall_unit"`
	ReadAt          string `json:"read_at"`
}

func (r *Registry) admitHostReadings() {
	read(r, runtime.ResourceKindHostFirewall, r.hostFirewall)
	r.readsHeld(runtime.ResourceKindHostFirewall, func() bool { return r.Env.HostFirewall != "" })
	read(r, runtime.ResourceKindHostPerimeter, r.hostPerimeter)
	read(r, runtime.ResourceKindHostRenderStatus, r.hostRenderStatus)
	r.readsHeld(runtime.ResourceKindHostRenderStatus, func() bool { return r.Env.RenderStatus != "" })
	read(r, runtime.ResourceKindHostUnit, r.hostUnits)
	// Both answers are one reading: the shipped units and the services
	// systemd keeps restarting.
	r.readsHeld(runtime.ResourceKindHostUnit, func() bool { return r.Env.HostUnits != "" || r.Env.HostForeignUnits != "" })
	read(r, runtime.ResourceKindHostTailnetLock, r.hostTailnetLock)
	r.readsHeld(runtime.ResourceKindHostTailnetLock, func() bool { return r.Env.TailnetLock != "" })
	read(r, runtime.ResourceKindHostFilesystem, r.hostFilesystems)
	r.readsHeld(runtime.ResourceKindHostFilesystem, func() bool { return r.Env.HostFilesystems != "" })
	read(r, runtime.ResourceKindHostReboot, r.hostReboot)
	r.readsHeld(runtime.ResourceKindHostReboot, func() bool { return r.Env.HostReboot != "" })
	read(r, runtime.ResourceKindHostEdgeReboot, r.hostEdgeReboot)
	read(r, runtime.ResourceKindHostRehearsal, r.hostRehearsal)
	r.readsHeld(runtime.ResourceKindHostRehearsal, func() bool { return r.Env.RehearsalPages != "" })
}

var rendererName = api.MustPattern("HostRenderStatusRecord", "properties", "renderer")

// hostRenderStatus is each configured renderer's account of itself. Root
// writes the document and the launcher mounts a copy; nothing here reads a
// secret or the directory the secrets are in.
func (r *Registry) hostRenderStatus(context.Context) ([]runtime.HostRenderStatusRecord, error) {
	configured := r.Env.RenderStatus
	if configured == "" {
		return nil, &ProviderError{Message: "no list of HQ's secret files was configured"}
	}
	found, seen := []runtime.HostRenderStatusRecord{}, map[string]bool{}
	for entry := range strings.SplitSeq(configured, ",") {
		name, path, ok := strings.Cut(entry, "=")
		if !ok || !rendererName.MatchString(name) || path == "" || seen[name] {
			return nil, &ProviderError{Message: "the list of HQ's secret files is not name=path pairs with distinct names"}
		}
		seen[name] = true
		found = append(found, renderStatusRecord(name, path))
	}
	return found, nil
}

func renderStatusRecord(name, path string) runtime.HostRenderStatusRecord {
	unreadable := func(reason runtime.HostRenderStatusRecordReason) runtime.HostRenderStatusRecord {
		return runtime.HostRenderStatusRecord{Renderer: name, State: runtime.HostRenderStatusRecordStateUnreadable, Reason: reason}
	}
	file, err := os.Open(path)
	if errors.Is(err, fs.ErrNotExist) {
		return unreadable(runtime.HostRenderStatusRecordReasonMissing)
	}
	if err != nil {
		return unreadable(runtime.HostRenderStatusRecordReasonUnreadable)
	}
	defer file.Close()
	data, err := io.ReadAll(io.LimitReader(file, secretstatus.MaxBytes+1))
	if err != nil {
		return unreadable(runtime.HostRenderStatusRecordReasonUnreadable)
	}
	if len(data) > secretstatus.MaxBytes {
		return unreadable(runtime.HostRenderStatusRecordReasonOversized)
	}
	status, err := secretstatus.Decode(data)
	if err != nil {
		return unreadable(runtime.HostRenderStatusRecordReasonInvalid)
	}
	said, err := recast[runtime.SecretRenderStatus](status)
	if err != nil {
		return unreadable(runtime.HostRenderStatusRecordReasonInvalid)
	}
	return runtime.HostRenderStatusRecord{Renderer: name, State: runtime.HostRenderStatusRecordStateRead, Status: &said}
}

// hostFirewallMaxBytes bounds the mounted answer, five short members.
const hostFirewallMaxBytes = 4 << 10

// hostFirewall is whether HQ's port must arrive on the tailnet interface. Root
// reads the ruleset and mounts one distilled answer; this never reads the rules.
func (r *Registry) hostFirewall(context.Context) ([]runtime.HostFirewallRecord, error) {
	path := r.Env.HostFirewall
	if path == "" {
		return nil, &ProviderError{Message: "no host firewall reading was mounted"}
	}
	file, err := os.Open(path)
	if err != nil {
		return nil, &ProviderError{Message: "read host firewall reading", Err: err}
	}
	defer file.Close()
	data, err := io.ReadAll(io.LimitReader(file, hostFirewallMaxBytes+1))
	if err != nil {
		return nil, &ProviderError{Message: "read host firewall reading", Err: err}
	}
	if len(data) > hostFirewallMaxBytes {
		return nil, &ProviderError{Message: "the host firewall reading is larger than one can be"}
	}
	var record runtime.HostFirewallRecord
	if err := jsonv2.Unmarshal(data, &record, jsonv2.RejectUnknownMembers(true)); err != nil {
		return nil, &ProviderError{Message: "decode host firewall reading", Err: err}
	}
	if record.Record == "" {
		return nil, &ProviderError{Message: "host firewall reading names no record"}
	}
	return []runtime.HostFirewallRecord{record}, nil
}

// hostPerimeter asks each Caddy host for its firewall unit and public addresses,
// then connects to those addresses from here on the ports its containers
// publish and on SSH, which must answer only on the tailnet.
func (r *Registry) hostPerimeter(ctx context.Context) ([]runtime.HostPerimeterRecord, error) {
	found := []runtime.HostPerimeterRecord{}
	for _, ref := range r.Supplied.RoleRefs(caddyRole) {
		output, err := r.Commands.SSH(ctx, ref, "perimeter", nil)
		if err != nil {
			return nil, err
		}
		var reading perimeterReading
		if len(output) > 0 {
			if err := json.Unmarshal(output, &reading); err != nil {
				return nil, &ProviderError{Message: "SSH perimeter for " + ref + ": decode reading", Err: err}
			}
		}
		addresses := []string{}
		for address := range strings.SplitSeq(reading.PublicAddresses, ",") {
			if address = strings.TrimSpace(address); address != "" {
				addresses = append(addresses, address)
			}
		}
		target, err := r.Supplied.SSH(ref)
		if err != nil {
			return nil, err
		}
		at := map[string]bool{target.Host: true}
		for _, address := range addresses {
			at[address] = true
		}
		ports := r.publishedPortsAt(ctx, ref, at)
		ports[standardSSHPort], ports[target.Port] = true, true
		checked := append([]int{}, slices.Sorted(maps.Keys(ports))...)
		found = append(found, runtime.HostPerimeterRecord{
			Record:           "perimeter",
			ConnectionRef:    ref,
			FirewallUnit:     cmp.Or(reading.FirewallUnit, "unknown"),
			PublicAddresses:  addresses,
			PortsChecked:     checked,
			AnsweredPublicly: r.answered(ctx, addresses, checked),
			ReadAt:           reading.ReadAt,
		})
	}
	return found, nil
}

// publishedPortsAt is the ports containers on one machine publish. A container
// is on it when its environment carries the connection's name or answers at
// one of the machine's addresses. Nothing to check where nothing describes it.
func (r *Registry) publishedPortsAt(ctx context.Context, ref string, addresses map[string]bool) map[int]bool {
	ports := map[int]bool{}
	containers, err := r.PublishedContainers(ctx)
	if err != nil {
		return ports
	}
	at := map[string]bool{ref: true}
	for address := range addresses {
		at[address] = true
	}
	delete(at, "")
	for _, container := range containers {
		if !at[container.Host] && !at[container.HostAddress] {
			continue
		}
		for _, port := range container.Ports {
			if port > 0 && port < 65536 {
				ports[port] = true
			}
		}
	}
	return ports
}

// answered is which ports accepted a TCP connection on any of the addresses.
func (r *Registry) answered(ctx context.Context, addresses []string, ports []int) []int {
	dial := r.Dial
	if dial == nil {
		dial = dialFromHere
	}
	var mu sync.Mutex
	open := map[int]bool{}
	var wg sync.WaitGroup
	for _, address := range addresses {
		for _, port := range ports {
			wg.Go(func() {
				if dial(ctx, address, port) {
					mu.Lock()
					open[port] = true
					mu.Unlock()
				}
			})
		}
	}
	wg.Wait()
	return append([]int{}, slices.Sorted(maps.Keys(open))...)
}

// dialFromHere is whether a TCP connection is accepted, asked from this machine,
// which reaches a public address the way anybody else would.
func dialFromHere(ctx context.Context, address string, port int) bool {
	dialer := net.Dialer{Timeout: perimeterDialTimeout}
	conn, err := dialer.DialContext(ctx, "tcp", net.JoinHostPort(address, strconv.Itoa(port)))
	if err != nil {
		return false
	}
	conn.Close()
	return true
}
