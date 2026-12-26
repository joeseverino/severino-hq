package edge

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net"
	"net/netip"
	"slices"
	"strings"
)

// perimeterReading is what this machine relies on to stay shut, as it is now.
// Each part says whether it could be read: a control this cannot see is
// unknown, which differs from one it has seen to be off. The half that needs
// the container chain's rules is answered from outside instead, by whether
// the public addresses answer.
type perimeterReading struct {
	Version         string `json:"version"`
	Record          string `json:"record"`
	FirewallUnit    string `json:"firewall_unit"`
	PublicAddresses string `json:"public_addresses"`
	ReadAt          string `json:"read_at"`
}

func (r Receiver) perimeter(ctx context.Context, stdout io.Writer) error {
	var state bytes.Buffer
	command := r.Command(ctx, "systemctl", "is-active", "nftables")
	command.Stdout = &state
	// An inactive unit exits non-zero and still says so.
	_ = command.Run()
	unit := strings.TrimSpace(state.String())
	if unit == "" {
		unit = "unknown"
	}
	addresses, err := r.Addresses()
	if err != nil {
		addresses = nil
	}
	return json.NewEncoder(stdout).Encode(perimeterReading{
		Version:         Version,
		Record:          "perimeter",
		FirewallUnit:    unit,
		PublicAddresses: strings.Join(publicAddresses(addresses), ","),
		ReadAt:          r.Now().UTC().Format("2006-01-02T15:04:05Z"),
	})
}

// publicAddresses is every public IPv4 address (PublicAddress) on an
// interface: derived, so a machine renumbered or given a second address is
// still described correctly.
func publicAddresses(addresses []net.Addr) []string {
	public := []string{}
	for _, address := range addresses {
		network, ok := address.(*net.IPNet)
		if !ok {
			continue
		}
		ip, _ := netip.AddrFromSlice(network.IP)
		if ip = ip.Unmap(); ip.Is4() && PublicAddress(ip) {
			public = append(public, ip.String())
		}
	}
	return public
}

// PublicAddress is whether ip is one the internet routes: none of this
// machine's own, a private network's or a tailnet's, an IPv4 address written
// as IPv6 included.
func PublicAddress(ip netip.Addr) bool {
	ip = ip.Unmap()
	return ip.IsGlobalUnicast() && !ip.IsPrivate() &&
		!slices.ContainsFunc(tailnetRanges, func(p netip.Prefix) bool { return p.Contains(ip) })
}
