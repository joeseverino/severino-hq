package providers

import (
	"context"
	"errors"
	"slices"
	"strings"
	"sync"
	"testing"

	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// dispatchController is a Controller over a bare registry, so these tests hold
// the dispatch rules and none of any provider's behavior.
func dispatchController(held runtime.Connections, declared runtime.ControllerRegistry) *Controller {
	r := &Registry{
		Supplied: held, Commands: &Commands{Supplied: held}, actions: map[actionKey]Action{}, readers: map[string]Reader{}, probes: map[runtime.ConnectionProvider]Probe{},
		zoneIDs: map[string]string{},
	}
	return NewController(r, declared)
}

const dispatchKind = runtime.ResourceKindAdGuardRewrite

func TestExecuteRefusesWritesThatNoManagingConnectionApproves(t *testing.T) {
	adguard := loginConnection(runtime.ConnectionProviderAdGuard, "dns", "https://adguard.example.invalid", "", "")
	edge := managing(sshConnection("edge", connections.SSHTransport{Host: "edge.example.invalid", User: "deploy"}))
	declared := runtime.ControllerRegistry{ConnectionProviders: map[string][]runtime.ConnectionProvider{string(dispatchKind): {"adguard"}}}
	cases := []struct {
		name     string
		held     runtime.Connections
		declared runtime.ControllerRegistry
		spec     Object
		want     error // nil means the handler ran
	}{
		{"observe-only connection", supplied(adguard), declared, nil, ErrObserveOnly},
		{"managing connection", supplied(managing(adguard)), declared, nil, nil},
		{"undeclared kind fails closed", supplied(managing(adguard)), runtime.ControllerRegistry{}, nil, ErrUndeclared},
		{"locked action", supplied(managing(adguard)), runtime.ControllerRegistry{Locked: []runtime.LockedAction{{Kind: dispatchKind, Action: "reconcile", Reason: "nothing to observe"}}}, nil, errors.New("nothing to observe")},
		{"kind acting on the controller's machine needs no connection", supplied(), runtime.ControllerRegistry{ControllerMachine: []runtime.ResourceKind{dispatchKind}}, nil, nil},
		// A named connection of another provider is refused, whatever it manages.
		{"named connection of another provider", supplied(managing(adguard), edge), declared, Object{"connection_ref": "edge"}, ErrForeignConnection},
		{"named connection nobody supplied", supplied(managing(adguard)), declared, Object{"connection_ref": "nowhere"}, ErrForeignConnection},
		{"two items sharing a ref name neither", supplied(managing(adguard), managing(connections.Connection{Ref: "dns", Provider: string(runtime.ConnectionProviderAdGuard)})), declared, nil, ErrNoManager},
		{"named own connection that manages", supplied(managing(adguard)), declared, Object{"connection_ref": "dns"}, nil},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			controller := dispatchController(c.held, c.declared)
			ran := false
			controller.action(dispatchKind, "reconcile", func(context.Context, Object, Object) (Result, error) {
				ran = true
				return Result{Changed: true}, nil
			})
			_, err := controller.Execute(t.Context(), runtime.Resource{Kind: dispatchKind, Spec: c.spec}, "reconcile")
			if ran != (c.want == nil) || ran != (err == nil) || err != nil && !strings.Contains(err.Error(), c.want.Error()) {
				t.Fatalf("got %v (ran %v), want %v", err, ran, c.want)
			}
		})
	}
}

func TestCapabilitiesAreTheDeclaredActionsWithAHandler(t *testing.T) {
	declared := runtime.ControllerRegistry{Capabilities: []runtime.Capability{
		{Kind: dispatchKind, Action: "reconcile"}, {Kind: runtime.ResourceKindPKIAuthority, Action: "reconcile"},
	}}
	controller := dispatchController(supplied(), declared)
	controller.action(dispatchKind, "reconcile", func(context.Context, Object, Object) (Result, error) { return Result{}, nil })
	if got := controller.Capabilities(); len(got) != 1 || got[0].Kind != dispatchKind {
		t.Fatalf("capabilities %+v", got)
	}
	if got := controller.Uncovered(); len(got) != 1 || got[0] != "pki.authority:reconcile" {
		t.Fatalf("uncovered %v", got)
	}
	if _, err := controller.Execute(t.Context(), runtime.Resource{Kind: runtime.ResourceKindPKIAuthority}, "reconcile"); !errors.Is(err, ErrUnsupported) {
		t.Fatalf("unsupported: %v", err)
	}
}

func TestAReportsErrorIsCutToItsLimit(t *testing.T) {
	long := strings.Repeat("é", 300) + strings.Repeat("x", 300)
	report := dispatchController(supplied(), runtime.ControllerRegistry{}).readKind(t.Context(), func(context.Context) ([]any, error) { return nil, errors.New(long) })
	if report.OK || report.Error != string([]rune(long)[:runtime.ReportTextLimit]) {
		t.Errorf("%+v", report)
	}
}

// Reads that give way end with each provider's kind under way, but for one
// read reported as several kinds, which is whole, and the tally of it all.
func TestASweepThatGivesWayStartsNoMoreReads(t *testing.T) {
	controller := dispatchController(supplied(), runtime.ControllerRegistry{})
	read := runtime.SweepRead{}
	for _, kind := range []runtime.ResourceKind{"alpha.one", "alpha.tally", "alpha.two", "beta.one", "beta.shared", "gamma.one", "gamma.shared"} {
		controller.readers[string(kind)] = func(context.Context) ([]any, error) { return nil, nil }
		read.Kinds = append(read.Kinds, kind)
	}
	controller.turns = map[string]readTurn{"alpha.tally": readTally, "beta.one": readLeftover, "beta.shared": readLeftover, "gamma.shared": readLeftover}
	for rung, want := range map[bool][]string{
		true:  {"alpha.one", "alpha.tally", "beta.one", "beta.shared", "gamma.one"},
		false: {"alpha.one", "alpha.tally", "alpha.two", "beta.one", "beta.shared", "gamma.one", "gamma.shared"},
	} {
		found, err := controller.Inventory(runtime.GivingWay(t.Context(), func() bool { return rung }), read)
		if got := sortedKeys(found); err != nil || !slices.Equal(got, want) {
			t.Errorf("rung %t: read %v, %v", rung, got, err)
		}
	}
}

// A sweep reads the kinds asked and no other, every provider at once, and a
// reader HQ does not declare to log in is refused a shell before anything is
// dialed.
func TestASweepReadsProvidersAtOnceAndOnlyWhatIsAsked(t *testing.T) {
	controller := dispatchController(supplied(sshConnection("edge", connections.SSHTransport{Host: "192.0.2.1", User: "hq", Port: "22", HostKey: "ssh-ed25519 AAAA"})), runtime.ControllerRegistry{})
	var meeting sync.WaitGroup
	meeting.Add(2) // neither reader returns until both have begun
	reader := func(ctx context.Context) ([]any, error) {
		meeting.Done()
		meeting.Wait()
		_, err := controller.Commands.SSH(ctx, "edge", "status", nil)
		return nil, err
	}
	for _, kind := range []string{"alpha.one", "beta.one", "gamma.one"} {
		controller.readers[kind] = reader
	}
	found, err := controller.Inventory(t.Context(), runtime.SweepRead{Kinds: []runtime.ResourceKind{"alpha.one", "beta.one"}})
	if err != nil || len(found) != 2 {
		t.Fatalf("%+v, %v", found, err)
	}
	for kind, report := range found {
		if report.OK || !strings.Contains(report.Error, ErrNoShell.Error()) {
			t.Errorf("%s reached a shell: %+v", kind, report)
		}
	}
}
