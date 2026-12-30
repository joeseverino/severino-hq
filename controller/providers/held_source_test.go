package providers

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/joeseverino/severino-hq/controller/host"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// A kind read from a file this controller was given has a source when the
// file was mounted, and when a credentialed connection of its provider exists.
// One only ever read from what is held ignores every connection.
func TestAHeldReadingIsASourceBesideAConnection(t *testing.T) {
	declared := runtime.ControllerRegistry{
		Observations: map[string]string{
			string(runtime.ResourceKindTailscaleDevice): "tailscale",
			string(runtime.ResourceKindHostFirewall):    "host",
			string(runtime.ResourceKindGitHubProfile):   "github",
		},
		ConnectionCredentials: []runtime.ConnectionProvider{"tailscale", "github"},
	}
	cases := []struct {
		kind      runtime.ResourceKind
		env       runtime.Environment
		connected map[runtime.ConnectionProvider]bool
		want      bool
	}{
		{runtime.ResourceKindTailscaleDevice, runtime.Environment{}, nil, false},
		{runtime.ResourceKindTailscaleDevice, runtime.Environment{Held: heldDocument(t, runtime.ResourceKindTailscaleDevice, `{"records":[],"refused":""}`)}, nil, true},
		{runtime.ResourceKindTailscaleDevice, runtime.Environment{}, map[runtime.ConnectionProvider]bool{"tailscale": true}, true},
		{runtime.ResourceKindHostFirewall, runtime.Environment{}, map[runtime.ConnectionProvider]bool{"tailscale": true}, false},
		{runtime.ResourceKindGitHubProfile, runtime.Environment{}, map[runtime.ConnectionProvider]bool{"github": true}, false},
		{runtime.ResourceKindHostFirewall, runtime.Environment{Held: heldDocument(t, runtime.ResourceKindHostFirewall, `{"records":[],"refused":""}`)}, nil, true},
	}
	for _, c := range cases {
		controller := NewController(New(c.env, supplied(), nil, nil), declared)
		if got := controller.hasSource(t.Context(), string(c.kind), c.connected); got != c.want {
			t.Errorf("%s with %v and %v: source %v, want %v", c.kind, c.env, c.connected, got, c.want)
		}
	}
}

// heldDocument is a directory of root's with one reading in it.
func heldDocument[N ~string](t *testing.T, kind N, document string) string {
	t.Helper()
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, string(kind)+".json"), []byte(document), 0o400); err != nil {
		t.Fatal(err)
	}
	return dir
}

// Every reading root takes is its kind's whole report: what root read, or
// why it could not, which keeps HQ's last one standing. One this host has
// none of is not connected, never an empty reading.
func TestEveryReadingOfRootsIsItsKindsReport(t *testing.T) {
	for _, reading := range host.Readings {
		kind := string(reading.Kind)
		report := func(dir string) runtime.KindReport {
			controller := NewController(New(runtime.Environment{Held: dir}, supplied(), nil, nil),
				runtime.ControllerRegistry{Observations: map[string]string{kind: "host"}})
			inventory, err := controller.Inventory(t.Context(), runtime.SweepRead{Kinds: []runtime.ResourceKind{reading.Kind}})
			if err != nil {
				t.Fatal(err)
			}
			return inventory[kind]
		}
		if got := report(heldDocument(t, reading.Kind, `{"records":[{}],"refused":""}`)); !got.OK || got.Unconnected || len(got.Records) != 1 {
			t.Errorf("%s as root read it: %+v", kind, got)
		}
		if got := report(heldDocument(t, reading.Kind, `{"records":[],"refused":"root could not"}`)); got.OK || got.Error != "root could not" {
			t.Errorf("%s root could not take: %+v", kind, got)
		}
		for _, dir := range []string{t.TempDir(), ""} {
			if got := report(dir); !got.OK || !got.Unconnected || len(got.Records) != 0 {
				t.Errorf("%s this host has none of: %+v", kind, got)
			}
		}
	}
}

// What a kind or a provider declares is declared once, as the type the contract
// names for it: a second is refused, never taken over the first.
func TestEachDeclarationIsMadeOnce(t *testing.T) {
	r := New(runtime.Environment{}, supplied(), nil, nil)
	for name, again := range map[string]func(){
		"type for a record": func() { runtime.MustRecord[runtime.HostFirewallRecord](runtime.ResourceKindHostReboot) },
		"held source":       func() { r.readsHeld(runtime.ResourceKindHostFirewall) },
		"reader":            func() { read[runtime.HostFirewallRecord](r, runtime.ResourceKindHostFirewall, nil) },
		"action":            func() { r.action(runtime.ResourceKindAdGuardRewrite, "reconcile", nil) },
		"probe":             func() { r.probe(runtime.ConnectionProviderAdGuard, nil) },
	} {
		func() {
			defer func() {
				if recover() == nil {
					t.Errorf("a second %s was accepted", name)
				}
			}()
			again()
		}()
	}
}
