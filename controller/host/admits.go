package host

import (
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"maps"
	"net"
	"net/netip"
	"os"
	"slices"
	"strings"

	"github.com/joeseverino/severino-hq/controller/api"
)

// Which networks' devices HQ answers is a person's decision, kept in host.json
// as each setting is. Its security properties:
//   - Every address of a network named is private, whoever wrote it there: an
//     installer's answer, an option or a hand's edit all pass checkSettings. So
//     no setting lets the internet in, a public range or 0.0.0.0/0 among them.
//   - A network named takes the place of the tailnet's ranges, which another
//     network may number its own devices from.
//   - The machine's own address is only shown, never taken for an answer.

const (
	// networksEnv is the networks whose devices HQ answers. HQ answers its own
	// machine whatever it holds.
	networksEnv = "SEVERINO_TRUSTED_NETWORKS"
	// agentNetworksEnv is the networks HQ answers agents from.
	agentNetworksEnv = "SEVERINO_MCP_ALLOWED_NETWORKS"
)

// rfc1918 is the IPv4 ranges private networks number themselves from.
var rfc1918 = []string{"10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"}

// tailnetRanges is every range a tailnet numbers its devices from.
func tailnetRanges() []netip.Prefix { return api.MustPrefixes("TailnetRange", "enum") }

// tailnetNetworks is what HQ answers where host.json names no network.
func tailnetNetworks() string {
	var ranges []string
	for _, prefix := range tailnetRanges() {
		ranges = append(ranges, prefix.String())
	}
	return strings.Join(ranges, ",")
}

// private is every range the internet has no address in.
func private() []netip.Prefix {
	ranges := tailnetRanges()
	for _, cidr := range append([]string{"127.0.0.0/8", "::1/128", "fc00::/7"}, rfc1918...) {
		ranges = append(ranges, netip.MustParsePrefix(cidr))
	}
	return ranges
}

// holds is whether one of ranges has every address of network.
func holds(ranges []netip.Prefix, network netip.Prefix) bool {
	return slices.ContainsFunc(ranges, func(each netip.Prefix) bool {
		return each.Bits() <= network.Bits() && each.Contains(network.Addr())
	})
}

// networks reads value, a network or several with commas between, and refuses
// one that is none or has an address outside every private range.
func networks(value string) ([]netip.Prefix, error) {
	var found []netip.Prefix
	for each := range strings.SplitSeq(value, ",") {
		each = strings.TrimSpace(each)
		network, err := netip.ParsePrefix(each)
		if one, alone := netip.ParseAddr(each); alone == nil {
			network, err = one.Prefix(one.BitLen())
		}
		if err != nil {
			return nil, fmt.Errorf("%q isn't a network: write it like 10.0.0.0/24", each)
		}
		if network = network.Masked(); !holds(private(), network) {
			return nil, fmt.Errorf("%s isn't a private network, so it could let in the internet: use the one your devices are on, such as 10.0.0.0/24", network)
		}
		found = append(found, network)
	}
	return found, nil
}

// widened is held with each network of more that it lacks. Both read as
// networks.
func widened(held, more string) string {
	answered, _ := networks(held)
	added, _ := networks(more)
	named := []string{held}
	for _, each := range added {
		if !holds(answered, each) {
			named = append(named, each.String())
		}
	}
	return strings.Join(named, ",")
}

// routedFrom is the address this machine reaches others from, the zero one
// where it has no route. Connecting a UDP socket picks the route and sends
// nothing.
func routedFrom(ctx context.Context) netip.Addr {
	route, err := new(net.Dialer).DialContext(ctx, "udp4", "192.0.2.1:9")
	if err != nil {
		return netip.Addr{}
	}
	defer route.Close()
	from, _ := netip.ParseAddrPort(route.LocalAddr().String())
	return from.Addr()
}

// LocalNetwork is the network this machine reaches others through, "" where it
// is not a private one.
func LocalNetwork(ctx context.Context) string {
	from := routedFrom(ctx)
	addresses, err := net.InterfaceAddrs()
	if err != nil {
		return ""
	}
	for _, address := range addresses {
		if held, ok := address.(*net.IPNet); ok && held.IP.Equal(from.AsSlice()) {
			if found, err := networks(held.String()); err == nil && !found[0].IsSingleIP() {
				return found[0].String()
			}
		}
	}
	return ""
}

// OnTailnet is whether this machine has an address of a tailnet's, without
// which no device of one reaches it.
func OnTailnet() bool {
	addresses, _ := net.InterfaceAddrs()
	return slices.ContainsFunc(addresses, func(address net.Addr) bool {
		held, err := netip.ParsePrefix(address.String())
		return err == nil && holds(tailnetRanges(), held)
	})
}

// admitsNone is whether HQ on settings answers no device but this machine: it
// is left to the tailnet, and this machine is on none.
func (s Settings) admitsNone(onTailnet func() bool) bool {
	return s[networksEnv] == "" && !onTailnet()
}

// admitsStill refuses config where it would let in no device and the one it
// takes the place of names a network, before anything is written.
func (d *Deployer) admitsStill(config Config) error {
	// One that does not read is what config may be here to put right.
	held, _ := LoadConfig(d.HostConfig)
	now, _ := held.Settings.told(held, d.AppEnv)
	next, err := config.Settings.told(config, d.AppEnv)
	if err != nil || now[networksEnv] == "" || !next.admitsNone(d.OnTailnet) {
		return err
	}
	return fmt.Errorf("nothing was changed, because HQ would refuse every device: keep %q: %q in its settings", networksEnv, now[networksEnv])
}

// askNetworks asks which networks' devices HQ is to answer, saying on Out why
// it asks again. Enter leaves HQ to the tailnet, on a machine that is on one.
func (d *Deployer) askNetworks(ctx context.Context, person Operator) (string, error) {
	onTailnet := d.OnTailnet()
	fmt.Fprint(d.Out, "Only devices on the network you choose can open HQ's sign-in page.")
	if here := d.Local(ctx); here != "" {
		fmt.Fprintf(d.Out, " This server is on %s.", here)
	}
	fmt.Fprintln(d.Out)
	question := "Network to let in: "
	if onTailnet {
		question = "Network to let in [your tailnet]: "
	}
	for {
		answer, err := person.Ask(ctx, question, false)
		if err != nil {
			return "", err
		}
		if answer = strings.TrimSpace(answer); answer == "" && onTailnet {
			return "", nil
		}
		if _, err = networks(answer); err == nil {
			return answer, nil
		}
		fmt.Fprintln(d.Out, err)
	}
}

// Admit has HQ answer the devices on network too, beside those it answers now.
func (d *Deployer) Admit(ctx context.Context, network string) error {
	if _, err := networks(network); err != nil {
		return err
	}
	data, err := os.ReadFile(d.HostConfig)
	if errors.Is(err, fs.ErrNotExist) {
		return errors.New("HQ isn't installed here yet: use the full command from the install page")
	}
	if err != nil {
		return err
	}
	config, err := ReadConfig(data)
	if err != nil {
		return fmt.Errorf("%s: %w", d.HostConfig, err)
	}
	before := cmp.Or(config.Settings[networksEnv], tailnetNetworks())
	now := widened(before, network)
	config.Settings = maps.Clone(config.Settings)
	if config.Settings == nil {
		config.Settings = Settings{}
	}
	config.Settings[networksEnv] = now
	if err := d.unclaimed(config); err != nil {
		return err
	}
	if now != before {
		// Every other field stays as the operator wrote it.
		var fields map[string]json.RawMessage
		if err := json.Unmarshal(data, &fields); err != nil {
			return err
		}
		if fields["settings"], err = json.Marshal(config.Settings); err != nil {
			return err
		}
		if data, err = json.MarshalIndent(fields, "", "  "); err != nil {
			return err
		}
		data = append(data, '\n')
	} else if web, err := startedOn(ctx, d.Command); err == nil && cmp.Or(web.settings[networksEnv], tailnetNetworks()) == now {
		fmt.Fprintf(d.Out, "HQ already lets in %s.\n", network)
		return nil
	}
	if err := d.install(ctx, data); err != nil {
		return err
	}
	fmt.Fprintf(d.Out, "HQ now lets in %s.\n", now)
	return nil
}
