package providers

import (
	"cmp"
	"context"
	"encoding/json"
	"fmt"
	"maps"
	"net"
	"slices"
	"strconv"
	"strings"
	"sync"

	"github.com/joeseverino/severino-hq/controller/host"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// Readings of the host the controller runs on: those root takes for the pass
// (host.Readings), and of each other server whose Caddy HQ manages: its
// perimeter, and in host_edge_reboot.go whether it waits on a restart.

// perimeterReading is what the perimeter operation prints on the server.
type perimeterReading struct {
	PublicAddresses string `json:"public_addresses"`
	FirewallUnit    string `json:"firewall_unit"`
	ReadAt          string `json:"read_at"`
}

func (r *Registry) admitHostReadings() {
	for _, reading := range host.Readings {
		if reading.Joined {
			continue
		}
		r.readers[string(reading.Kind)] = func(context.Context) ([]any, error) { return reading.Read(r.Env.Held) }
		r.readsHeld(reading.Kind)
	}
	read(r, runtime.ResourceKindHostPerimeter, r.hostPerimeter)
	read(r, runtime.ResourceKindHostEdgeReboot, r.hostEdgeReboot)
}

// elsewhere is each server whose Caddy HQ manages but the controller's own
// machine, known by the address its connection dials. Root reads that one's
// restart, and a machine that dials its own public address is always answered,
// so its receiver is asked for neither.
func (r *Registry) elsewhere(ctx context.Context) []string {
	own := r.Addresses
	if own == nil {
		own = net.InterfaceAddrs
	}
	here := map[string]bool{}
	addresses, _ := own()
	for _, address := range addresses {
		if network, ok := address.(*net.IPNet); ok {
			here[network.IP.String()] = true
		}
	}
	return slices.DeleteFunc(r.Supplied.RoleRefs(caddyRole), func(ref string) bool {
		target, err := r.Supplied.SSH(ref)
		if err != nil {
			return false
		}
		dialed, _ := net.DefaultResolver.LookupHost(ctx, target.Host)
		return slices.ContainsFunc(dialed, func(address string) bool { return here[address] })
	})
}

// hostPerimeter asks each such server for its firewall unit and public addresses,
// then connects to those addresses from here on the ports its containers
// publish and on SSH, which must answer only on the tailnet. The containers are
// listed first, so a Portainer that refuses is the one named, never the host.
func (r *Registry) hostPerimeter(ctx context.Context) ([]runtime.HostPerimeterRecord, error) {
	refs := r.elsewhere(ctx)
	if len(refs) == 0 {
		return []runtime.HostPerimeterRecord{}, nil
	}
	containers, err := r.everyContainer(ctx)
	if err != nil {
		return nil, err
	}
	return eachConnection(ctx, refs, oneRecord(ctx, func(ctx context.Context, ref string) (runtime.HostPerimeterRecord, error) {
		var none runtime.HostPerimeterRecord
		output, err := r.Commands.SSH(ctx, ref, "perimeter", nil)
		if err != nil {
			return none, err
		}
		var reading perimeterReading
		if len(output) > 0 {
			if err := json.Unmarshal(output, &reading); err != nil {
				return none, &ProviderError{Message: "SSH perimeter for " + ref + ": decode reading", Err: err}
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
			return none, err
		}
		at := map[string]bool{target.Host: true}
		for _, address := range addresses {
			at[address] = true
		}
		ports := publishedPortsAt(containers, ref, at)
		ports[standardSSHPort], ports[target.Port] = true, true
		checked := append([]int{}, slices.Sorted(maps.Keys(ports))...)
		return runtime.HostPerimeterRecord{
			Record:           "perimeter",
			ConnectionRef:    ref,
			FirewallUnit:     cmp.Or(reading.FirewallUnit, "unknown"),
			PublicAddresses:  addresses,
			PortsChecked:     checked,
			AnsweredPublicly: r.answered(ctx, addresses, checked),
			ReadAt:           reading.ReadAt,
		}, nil
	}))
}

// publishedPortsAt is the ports containers on one machine publish. A container
// is on it when its environment carries the connection's name or answers at
// one of the machine's addresses. Nothing to check where nothing describes it.
func publishedPortsAt(containers []runtime.PortainerContainerRecord, ref string, addresses map[string]bool) map[int]bool {
	ports := map[int]bool{}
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

// everyContainer is what every Portainer lists. One that does not answer is an
// error naming it, since a port left out of the check would read as shut.
func (r *Registry) everyContainer(ctx context.Context) ([]runtime.PortainerContainerRecord, error) {
	found := []runtime.PortainerContainerRecord{}
	for _, ref := range r.Supplied.Refs(runtime.ConnectionProviderPortainer) {
		listed, err := r.containersThrough(ctx, ref)
		if err != nil {
			refuse(ctx, runtime.PartWhole, ref, "", err)
			return nil, fmt.Errorf("published ports: %w", err)
		}
		found = append(found, listed...)
	}
	return found, nil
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
