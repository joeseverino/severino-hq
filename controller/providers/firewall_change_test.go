package providers

import (
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// firewallText is a list as people write it: comments, room between, a key's
// own comment, and an entry with every key.
const firewallText = `# Who may open what.

# Coming in.

- name: sites
  from: tailnet
  to: caddy
  port: [80, 443]
  reason: People open the sites.
  fixed: true

- name: album-answer
  from: probe   # the other machine
  # It asks on the port the app answers on.
  to: album
  reason: The probe asks whether the album answers.

# Going out.

- name: album-maps
  from: album
  to: internet
  port: 443 # maps alone
  protocol: tcp
  reason: A photo's place is drawn on a map.
- name: travel
  from: tailnet
  to: internet
  port: any
  reason: A laptop goes online from here.
`

func firewallHeld(paths string) firewallFiles {
	file := func(name, text string) firewallFile {
		return firewallFile{"firewall/edge/" + name, gitBlob{Oid: blobOf(text), Text: &text}}
	}
	schema := `{"items": {"properties": {"to": {"not": {"const": "vault"}}}}}`
	return firewallFiles{
		names: []firewallFile{
			file("shared.yml", "tailnet: {is: our laptops, interface: tailscale0}\ninternet: {is: the internet}\napps: {is: every app}\n"),
			file(firewallAppsFile, "album: {interface: br-album, port: [2342]}\ncaddy: {account: 10443}\nvault: {interface: br-vault, port: [975]}\n"),
			file(firewallNamesFile, "probe: {is: the probe, interface: tailscale0, ip: 192.0.2.7}\ntrap: {is: a trap}\nbuilds: {is: builds, interface: docker0}\n"),
		},
		paths:  file(firewallPathsFile, paths),
		schema: gitBlob{Oid: blobOf(schema), Text: &schema},
	}
}

// One path changes on the lines that say it, and every other line of the list
// is as it was; what the list may not hold, or holds another way than whoever
// asked saw, changes nothing.
func TestOneFirewallPathChangesOnItsOwnLines(t *testing.T) {
	t.Parallel()
	answer := runtime.FirewallEntry{Name: "album-answer", Source: "probe", Target: "album", Ports: []int{2342}, Protocols: []string{"tcp"}, Reason: "The probe asks whether the album answers."}
	maps := runtime.FirewallEntry{Name: "album-maps", Source: "album", Target: "internet", Ports: []int{443}, Protocols: []string{"tcp"}, Reason: "A photo's place is drawn on a map."}
	travel := runtime.FirewallEntry{Name: "travel", Source: "tailnet", Target: "internet", Ports: []int{}, Protocols: []string{}, Reason: "A laptop goes online from here."}
	sites := runtime.FirewallEntry{Name: "sites", Source: "tailnet", Target: "caddy", Ports: []int{80, 443}, Protocols: []string{"tcp"}, Reason: "People open the sites."}
	type change = func(*runtime.FirewallEntry)
	for name, c := range map[string]struct {
		was      runtime.FirewallEntry
		now      change
		old, new string
		refused  string
	}{
		"a reason":              {answer, func(e *runtime.FirewallEntry) { e.Reason = "The probe: it asks #1." }, "reason: The probe asks whether the album answers.", "reason: 'The probe: it asks #1.'", ""},
		"a long reason":         {answer, func(e *runtime.FirewallEntry) { e.Reason = strings.Repeat("long ", 30) + "said." }, "reason: The probe asks whether the album answers.", "reason: " + strings.Repeat("long ", 30) + "said.", ""},
		"who asks":              {answer, func(e *runtime.FirewallEntry) { e.Source = "apps" }, "from: probe   # the other machine", "from: apps # the other machine", ""},
		"a port it left out":    {answer, func(e *runtime.FirewallEntry) { e.Ports = []int{8443, 443} }, "  to: album\n", "  to: album\n  port: [443, 8443]\n", ""},
		"a port and a protocol": {answer, func(e *runtime.FirewallEntry) { e.Ports, e.Protocols = []int{53}, []string{"udp", "tcp"} }, "  to: album\n", "  to: album\n  port: 53\n  protocol: [tcp, udp]\n", ""},
		"another target, by its own port": {maps, func(e *runtime.FirewallEntry) { e.Source, e.Target, e.Ports = "probe", "album", nil },
			"from: album\n  to: internet\n  port: 443 # maps alone\n", "from: probe\n  to: album\n", ""},
		"another port":                {maps, func(e *runtime.FirewallEntry) { e.Ports = []int{8443} }, "port: 443 # maps alone", "port: 8443 # maps alone", ""},
		"every port no more":          {travel, func(e *runtime.FirewallEntry) { e.Source, e.Ports, e.Protocols = "album", []int{443}, []string{"tcp"} }, "from: tailnet\n  to: internet\n  port: any", "from: album\n  to: internet\n  port: 443", ""},
		"its own port, said":          {answer, func(_ *runtime.FirewallEntry) {}, "", "", ""},
		"its own port, unsaid":        {answer, func(e *runtime.FirewallEntry) { e.Ports = nil }, "", "", ""},
		"one HQ needs, its mark kept": {sites, func(e *runtime.FirewallEntry) { e.Reason = "The sites are read." }, "reason: People open the sites.", "reason: The sites are read.", ""},
		"none of that name":           {runtime.FirewallEntry{Name: "stranger"}, func(_ *runtime.FirewallEntry) {}, "", "", "no path named stranger"},
		"seen another way":            {runtime.FirewallEntry{Name: "album-answer", Source: "probe", Target: "album", Ports: []int{80}, Protocols: []string{"tcp"}, Reason: answer.Reason}, func(e *runtime.FirewallEntry) { e.Ports = []int{443} }, "", "", "changed since you opened it"},
		"from a stranger":             {answer, func(e *runtime.FirewallEntry) { e.Source = "stranger" }, "", "", "No path leads from stranger"},
		"to what only asks":           {answer, func(e *runtime.FirewallEntry) { e.Target = "builds" }, "", "", "No path leads to builds"},
		"to what its schema shut":     {answer, func(e *runtime.FirewallEntry) { e.Target = "vault" }, "", "", "No path leads to vault"},
		"a port of no program":        {answer, func(e *runtime.FirewallEntry) { e.Target, e.Ports = "trap", nil }, "", "", "has no valid port"},
		"a port too high":             {answer, func(e *runtime.FirewallEntry) { e.Ports = []int{70000} }, "", "", "has no valid port"},
		"two lines for a reason":      {answer, func(e *runtime.FirewallEntry) { e.Reason = "One.\n- name: two." }, "", "", "must be a sentence"},
		"some ports of all":           {travel, func(e *runtime.FirewallEntry) { e.Ports = []int{443} }, "", "", "opens every port"},
	} {
		now := c.was
		c.now(&now)
		text, err := firewallHeld(firewallText).changed(&c.was, &now)
		switch {
		case c.refused != "":
			if err == nil || !strings.Contains(err.Error(), c.refused) {
				t.Errorf("%s: refused by %v", name, err)
			}
		case err != nil:
			t.Errorf("%s: %v", name, err)
		case c.old == "":
			if text != nil {
				t.Errorf("%s: wrote\n%s", name, *text)
			}
		case text == nil || *text != strings.Replace(firewallText, c.old, c.new, 1):
			t.Errorf("%s: git would hold\n%s", name, deref(text))
		}
	}
	for name, c := range map[string]struct {
		was, now *runtime.FirewallEntry
		old, new string
		refused  string
	}{
		"a new one, beside those that lead its way": {nil, &runtime.FirewallEntry{Name: "probe-caddy", Source: "probe", Target: "caddy", Ports: []int{80}, Protocols: []string{"tcp", "udp"}, Reason: "The probe asks: is it up?."},
			"album answers.\n", "album answers.\n\n- name: probe-caddy\n  from: probe\n  to: caddy\n  port: 80\n  protocol: [tcp, udp]\n  reason: 'The probe asks: is it up?.'\n", ""},
		"a new one, set apart as the last is": {nil, &runtime.FirewallEntry{Name: "album-tiles", Source: "album", Target: "internet", Ports: []int{8443}, Protocols: []string{"tcp"}, Reason: "Tiles are drawn."},
			"from here.\n", "from here.\n- name: album-tiles\n  from: album\n  to: internet\n  port: 8443\n  reason: Tiles are drawn.\n", ""},
		"a new one that is there":  {nil, &answer, "", "", ""},
		"changed by another":       {&runtime.FirewallEntry{Name: "album-answer", Source: "probe", Target: "album", Ports: []int{80}, Protocols: []string{"tcp"}, Reason: answer.Reason}, &answer, "", "", ""},
		"a taken name, other ends": {nil, &runtime.FirewallEntry{Name: "album-maps", Source: "probe", Target: "album", Reason: "It asks."}, "", "", "already has"},
		"one HQ needs, anew":       {nil, &runtime.FirewallEntry{Name: "sites", Source: "probe", Target: "album", Reason: "It asks."}, "", "", "already has"},
		"one out, with its comment": {&answer, nil, `- name: album-answer
  from: probe   # the other machine
  # It asks on the port the app answers on.
  to: album
  reason: The probe asks whether the album answers.

`, "", ""},
		"the last one out":     {&travel, nil, "- name: travel\n  from: tailnet\n  to: internet\n  port: any\n  reason: A laptop goes online from here.\n", "", ""},
		"one out that is gone": {&runtime.FirewallEntry{Name: "stranger"}, nil, "", "", ""},
		"one HQ needs, out, with its mark": {&sites, nil, `- name: sites
  from: tailnet
  to: caddy
  port: [80, 443]
  reason: People open the sites.
  fixed: true

`, "", ""},
		"one out, seen otherwise": {&runtime.FirewallEntry{Name: "album-maps", Source: "probe"}, nil, "", "", "changed since you opened it"},
	} {
		text, err := firewallHeld(firewallText).changed(c.was, c.now)
		switch {
		case c.refused != "":
			if err == nil || !strings.Contains(err.Error(), c.refused) {
				t.Errorf("%s: refused by %v", name, err)
			}
		case err != nil:
			t.Errorf("%s: %v", name, err)
		case c.old == "":
			if text != nil {
				t.Errorf("%s: wrote\n%s", name, *text)
			}
		case text == nil || *text != strings.Replace(firewallText, c.old, c.new, 1):
			t.Errorf("%s: git would hold\n%s", name, deref(text))
		}
	}
	// A comment right above an entry is its own, one a line above is not.
	noted := strings.Replace(firewallText, "- name: travel", "# For the train.\n- name: travel", 1)
	if text, err := firewallHeld(noted).changed(&travel, nil); err != nil || strings.Contains(deref(text), "train") || !strings.Contains(deref(text), "# Going out.") {
		t.Errorf("%v: git would hold\n%s", err, deref(text))
	}
	// A list written another way is left alone, never rewritten.
	flowing := "- {name: album-answer, from: probe, to: album, reason: The probe asks whether the album answers.}\n"
	now := answer
	now.Source = "apps"
	if text, err := firewallHeld(flowing).changed(&answer, &now); err == nil {
		t.Errorf("a flow entry became\n%s", deref(text))
	}
}
