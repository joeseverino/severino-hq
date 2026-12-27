package providers

import (
	"encoding/json"
	"reflect"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// A server's list is read whole or not at all: each entry with the words and
// ports its names stand for, else the fault that says which is not read.
func TestAFirewallsListIsReadWholeOrSaysWhy(t *testing.T) {
	t.Parallel()
	const (
		shared = "tailnet: {is: our laptops, interface: tailscale0}\ninternet: {is: the internet}\n"
		apps   = "notes: {account: 2000, port: [4100]}\nagent: {published: [4200]}\n"
		names  = "lan: {is: the office, ip: 192.0.2.0/24}\nnotes: {is: the notes}\nbuilds: {interface: docker0}\n"
	)
	entry := func(lines ...string) string {
		return "- " + strings.Join(append([]string{"name: one", "reason: It is needed."}, lines...), "\n  ") + "\n"
	}
	tailnet := runtime.FirewallEnd{Name: "tailnet", Said: "our laptops"}
	notes := runtime.FirewallEnd{Name: "notes", Said: "the notes", App: true}
	path := func(leads runtime.FirewallPathLeads, from, to runtime.FirewallEnd, protocols []string, ports ...int) *runtime.FirewallPath {
		return &runtime.FirewallPath{Name: "one", Leads: leads, Source: from, Target: to, Ports: append([]int{}, ports...), Protocols: protocols, Reason: "It is needed."}
	}
	tcp := []string{"tcp"}
	for name, c := range map[string]struct {
		paths string
		read  *runtime.FirewallPath
		fault string
	}{
		"no apps' facts":    {"", nil, "firewall/edge/apps.yml is missing"},
		"in":                {entry("from: tailnet", "to: notes", "port: [443, 80]", "protocol: [udp, tcp]"), path("in", tailnet, notes, []string{"tcp", "udp"}, 80, 443), ""},
		"out":               {entry("from: notes", "to: lan", "port: 25"), path("out", notes, runtime.FirewallEnd{Name: "lan", Said: "the office"}, tcp, 25), ""},
		"through":           {entry("from: tailnet", "to: internet", "port: any"), path("out", tailnet, runtime.FirewallEnd{Name: "internet", Said: "the internet"}, []string{}), ""},
		"an app's own port": {entry("from: builds", "to: notes"), path("between", runtime.FirewallEnd{Name: "builds"}, notes, tcp, 4100), ""},
		"a published one":   {entry("from: notes", "to: agent"), path("between", notes, runtime.FirewallEnd{Name: "agent", App: true}, tcp, 4200), ""},
		"no name of it":     {entry("from: stranger", "to: notes"), path("between", runtime.FirewallEnd{Name: "stranger"}, notes, tcp, 4100), ""},
		"none":              {"[]\n", nil, ""},
		"no port":           {entry("from: tailnet", "to: builds"), nil, "firewall/edge/paths.yml: path 1 (one) opens no port"},
		"a port too high":   {entry("from: tailnet", "to: notes", "port: 70000"), nil, "opens no port"},
		"another protocol":  {entry("from: tailnet", "to: notes", "protocol: icmp"), nil, "neither tcp nor udp"},
		"an unknown key":    {entry("from: tailnet", "to: notes", "until: tomorrow"), nil, "is not the YAML HQ reads"},
		"markup for a name": {entry("from: <b>", "to: notes"), nil, "a name HQ does not read"},
		"a long reason":     {strings.Replace(entry("from: tailnet", "to: notes"), "needed", strings.Repeat("n", firewallReasonKept), 1), nil, "no reason of one line"},
		"too many":          {strings.Repeat(entry("from: tailnet", "to: notes"), firewallPathsKept+1), nil, "more than"},
		"a file too long":   {strings.Repeat("#", firewallFileKept+1), nil, "longer than HQ reads"},
	} {
		blob := func(name, text string) any {
			return map[string]any{"name": name, "object": map[string]any{"oid": blobOf(text), "text": text}}
		}
		folder := func(name string, files ...any) any {
			return map[string]any{"name": name, "object": map[string]any{"entries": files}}
		}
		facts := []any{}
		if c.paths != "" {
			facts = append(facts, blob(firewallAppsFile, apps))
		}
		said, _ := json.Marshal(map[string]any{"object": map[string]any{"entries": []any{
			blob("README.md", "# Words"), blob(firewallNamesFile, shared), folder("docs"),
			folder("edge", append(facts, blob(firewallPathsFile, c.paths), blob(firewallNamesFile, names))...),
		}}})
		var folders serverFolders
		if err := json.Unmarshal(said, &folders); err != nil {
			t.Fatal(err)
		}
		found := folders.firewalls()
		if len(found) != 1 || found[0].Server != "edge" || !strings.Contains(found[0].Fault, c.fault) || (c.fault == "") != (found[0].Fault == "") {
			t.Errorf("%s: %+v", name, found)
			continue
		}
		wanted := []runtime.FirewallPath{}
		if c.read != nil {
			wanted = append(wanted, *c.read)
		}
		if !reflect.DeepEqual(found[0].Paths, wanted) {
			t.Errorf("%s: %+v", name, found[0].Paths)
		}
	}
}
