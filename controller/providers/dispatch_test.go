package providers

import (
	"context"
	"errors"
	"fmt"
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
		apply    bool
		want     error // nil means the handler ran
	}{
		{"observe-only connection", supplied(adguard), declared, nil, true, ErrObserveOnly},
		{"managing connection", supplied(managing(adguard)), declared, nil, true, nil},
		{"undeclared kind fails closed", supplied(managing(adguard)), runtime.ControllerRegistry{}, nil, true, ErrUndeclared},
		{"undeclared kind still plans", supplied(adguard), runtime.ControllerRegistry{}, nil, false, nil},
		{"locked action", supplied(managing(adguard)), runtime.ControllerRegistry{Locked: []runtime.LockedAction{{Kind: dispatchKind, Action: "reconcile", Reason: "nothing to observe"}}}, nil, false, errors.New("nothing to observe")},
		{"kind acting on the controller's machine needs no connection", supplied(), runtime.ControllerRegistry{ControllerMachine: []runtime.ResourceKind{dispatchKind}}, nil, true, nil},
		// A named connection of another provider is refused, whatever it manages.
		{"named connection of another provider", supplied(managing(adguard), edge), declared, Object{"connection_ref": "edge"}, true, ErrForeignConnection},
		{"named connection nobody supplied", supplied(managing(adguard)), declared, Object{"connection_ref": "nowhere"}, true, ErrForeignConnection},
		{"two items sharing a ref name neither", supplied(managing(adguard), managing(connections.Connection{Ref: "dns", Provider: string(runtime.ConnectionProviderAdGuard)})), declared, nil, true, ErrNoManager},
		{"named own connection that manages", supplied(managing(adguard)), declared, Object{"connection_ref": "dns"}, true, nil},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			controller := dispatchController(c.held, c.declared)
			ran := false
			controller.action(dispatchKind, "reconcile", func(context.Context, Object, Object, bool) (Result, error) {
				ran = true
				return Result{Changed: true}, nil
			})
			_, err := controller.Execute(t.Context(), runtime.Resource{Kind: dispatchKind, Spec: c.spec}, "reconcile", c.apply)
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
	controller.action(dispatchKind, "reconcile", func(context.Context, Object, Object, bool) (Result, error) { return Result{}, nil })
	if got := controller.Capabilities(); len(got) != 1 || got[0].Kind != dispatchKind {
		t.Fatalf("capabilities %+v", got)
	}
	if got := controller.Uncovered(); len(got) != 1 || got[0] != "pki.authority:reconcile" {
		t.Fatalf("uncovered %v", got)
	}
	if _, err := controller.Execute(t.Context(), runtime.Resource{Kind: runtime.ResourceKindPKIAuthority}, "reconcile", false); !errors.Is(err, ErrUnsupported) {
		t.Fatalf("unsupported: %v", err)
	}
}

func TestReadFailuresBecomeReportFields(t *testing.T) {
	long := strings.Repeat("é", 300) + strings.Repeat("x", 300)
	for _, c := range []struct {
		err     error
		refusal runtime.Refusal
		text    string
	}{
		{fmt.Errorf("list zones: %w", &ProviderError{Message: "token refused", Failure: runtime.FailureClassCredential, Reason: "Invalid API Token"}), runtime.RefusalCredential, "Invalid API Token"},
		{fmt.Errorf("list zones: %w", runtime.HTTPRefusal(403)), runtime.RefusalPermission, "list zones: the service answered 403"},
		{errors.New(long), runtime.RefusalUnclassified, string([]rune(long)[:runtime.ReportTextLimit])},
	} {
		report := dispatchController(supplied(), runtime.ControllerRegistry{}).readKind(t.Context(), func(context.Context) ([]any, error) { return nil, c.err })
		if report.OK || report.Refusal != c.refusal || report.Error != c.text {
			t.Errorf("%+v", report)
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
