package host

import (
	"net/netip"
	"slices"
	"strings"
	"testing"
)

// The table as nft is given it, exactly: a change to what a container may
// reach is a change to this text. A destination in reach is let through the
// forward hook and, being one of the host's own addresses, the input hook,
// where the connection takes the address it was sent to as its source, so a
// login to the host itself comes from the host. A confinement that names no
// destination has the same table less those three.
func TestTheEgressTableIsTheRenderedOne(t *testing.T) {
	confined := automationEgress
	confined.reach = []netip.AddrPort{netip.MustParseAddrPort("192.0.2.10:22"), netip.MustParseAddrPort("198.51.100.7:7722")}
	const source = `

	chain source {
		type nat hook input priority srcnat; policy accept;
		iifname "hq-automation0" ip saddr 10.231.1.0/24 snat ip to ip daddr . tcp dport map { 192.0.2.10 . 22 : 192.0.2.10, 198.51.100.7 . 7722 : 198.51.100.7 }
	}`
	const accept = `
		ip saddr 10.231.1.0/24 ip daddr . tcp dport { 192.0.2.10 . 22, 198.51.100.7 . 7722 } accept`
	const want = `table inet severino_hq_automation
delete table inet severino_hq_automation
table inet severino_hq_automation {
	chain forward {
		type filter hook forward priority filter - 10; policy accept;
		iifname "hq-automation0" meta nfproto ipv6 drop
		iifname "hq-automation0" ip saddr != 10.231.1.0/24 drop` + accept + `
		ip saddr 10.231.1.0/24 ip daddr { 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, 192.168.0.0/16, 224.0.0.0/3 } drop
	}

	chain input {
		type filter hook input priority filter - 10; policy accept;` + accept + `
		iifname "hq-automation0" drop
		ip saddr 10.231.1.0/24 drop
	}` + source + `
}
`
	if got := confined.load(); got != want {
		t.Errorf("rendered\n%s\nwant\n%s", got, want)
	}
	if got := automationEgress.load(); got != strings.NewReplacer(accept, "", source, "").Replace(want) {
		t.Errorf("with nothing in reach, rendered\n%s", got)
	}
}

// The resolvers a container is given are public, so the table lets its
// lookups through, every pool Docker gives a network from by default is
// dropped, so no other container is reachable, and no two confined networks
// share addresses, so no table names another's containers.
func TestTheResolversAreReachableAndOtherContainersAreNot(t *testing.T) {
	var dropped []netip.Prefix
	for _, cidr := range Unroutable {
		dropped = append(dropped, netip.MustParsePrefix(cidr))
	}
	for _, resolver := range PublicResolvers {
		address := netip.MustParseAddr(resolver)
		if !address.Is4() || !address.IsGlobalUnicast() || address.IsPrivate() || slices.ContainsFunc(dropped, func(p netip.Prefix) bool { return p.Contains(address) }) {
			t.Errorf("the resolver %s is not a public IPv4 address the table lets through", resolver)
		}
	}
	for _, pool := range []string{"172.17.0.0/16", "172.31.0.0/16", "192.168.0.0/16"} {
		pool := netip.MustParsePrefix(pool)
		if !slices.ContainsFunc(dropped, func(p netip.Prefix) bool { return p.Bits() <= pool.Bits() && p.Contains(pool.Addr()) }) {
			t.Errorf("Docker's default pool %s is a destination the table lets through", pool)
		}
	}
	tables := confinements(t)
	for one, a := range tables {
		for other, b := range tables {
			if one < other && (netip.MustParsePrefix(a.subnet).Overlaps(netip.MustParsePrefix(b.subnet)) || a.bridge == b.bridge || a.table == b.table || a.network == b.network) {
				t.Errorf("%s and %s share a network", one, other)
			}
		}
	}
}

// Every confinement makes its network where there is none, takes the one it
// made before, and refuses any other and a table nft does not load, naming
// what is wrong: a run goes no further on an error.
func TestAConfinementHoldsOnlyOnTheNetworkItsTableNames(t *testing.T) {
	for name, c := range confinements(t) {
		f := newFakeHost(t)
		confine := func() error { return c.confine(t.Context(), f.machine) }
		if err := confine(); err != nil || f.tables[c.table] != c.load() || !f.called("docker network create ") {
			t.Fatalf("%s on a host without its network: %v, and nft was given %q", name, err, f.tables[c.table])
		}
		f.Forget()
		if err := confine(); err != nil || f.called("docker network create ") {
			t.Errorf("%s on the network it made: %v, ran %q", name, err, f.Lines())
		}
		made := f.networks[c.network]
		for what, wrong := range map[string][2]string{
			"another subnet":       {c.subnet, "192.0.2.0/24"},
			"a second subnet":      {`{"Subnet":`, `{"Subnet":"198.51.100.0/24"},{"Subnet":`},
			"IPv6 on":              {`"EnableIPv6":false`, `"EnableIPv6":true`},
			"another driver":       {`"Driver":"bridge"`, `"Driver":"macvlan"`},
			"another interface":    {c.bridge, "br-0123abcd"},
			"an unreadable answer": {`{"Name"`, `["Name"`},
		} {
			f.Forget()
			if f.networks[c.network] = strings.Replace(made, wrong[0], wrong[1], 1); f.networks[c.network] == made {
				t.Fatalf("%s: %s changes nothing of %s", name, what, made)
			}
			if err := confine(); err == nil || len(f.Calls()) != 1 {
				t.Errorf("%s with %s: %v, ran %q", name, what, err, f.Lines())
			}
		}
		f.networks[c.network], f.fail = made, []string{"nft "}
		if err := confine(); err == nil || !strings.Contains(err.Error(), c.table) {
			t.Errorf("%s with a table nft refuses: %v", name, err)
		}
	}
}

// No launcher starts a container its confinement was refused to.
func TestNoContainerRunsUnconfined(t *testing.T) {
	l, w, v := newLaunch(t), newWorker(t), newRenovation(t)
	v.spool(t, exampleRun("example"))
	for name, c := range map[string]struct {
		f   *fakeHost
		run func() error
	}{
		"the listener": {l.f, func() error { return l.controller.Run(t.Context(), Listen) }},
		"the worker":   {w.f, func() error { return w.a.Run(t.Context()) }},
		"Renovate":     {v.f, func() error { return v.r.Run(t.Context()) }},
	} {
		c.f.fail = []string{"nft -f"}
		if err := c.run(); err == nil || len(c.f.ran) != 0 {
			t.Errorf("%s ran %d containers without its table (%v)", name, len(c.f.ran), err)
		}
	}
}

func TestListingsDifferingOnlyInSpacingAreTheSameRules(t *testing.T) {
	listed := strings.ReplaceAll(EgressRules(), "\t", "    ")
	listed = strings.Replace(listed, "100.64.0.0/10, ", "100.64.0.0/10,\n\t\t\t     ", 1)
	if !sameRules(listed, EgressRules()) {
		t.Error("a rewrapped listing differs")
	}
	if sameRules(strings.Replace(EgressRules(), "10.0.0.0/8, ", "", 1), EgressRules()) {
		t.Error("a listing missing a dropped range is the same")
	}
}
