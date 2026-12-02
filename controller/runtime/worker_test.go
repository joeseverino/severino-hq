package runtime

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"reflect"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"
)

type bridgeCall struct {
	Action  string
	Payload any
}
type fakeBridge struct {
	mu        sync.Mutex
	Calls     []bridgeCall
	Responses map[string]any
	Fail      map[string]error
	Pending   []Pending
	// Plans answer glance-plan in turn, then Responses does.
	Plans []GlancePlan
	// Reported, when set, is called after each report HQ is handed.
	Reported func()
}

func (b *fakeBridge) call(action string, payload, into any) error {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.Calls = append(b.Calls, bridgeCall{action, payload})
	if err := b.Fail[action]; err != nil {
		return err
	}
	result := b.Responses[action]
	if action == "claim" && len(b.Pending) > 0 {
		result = b.Pending[0]
		b.Pending = b.Pending[1:]
	}
	if action == "glance-plan" && len(b.Plans) > 0 {
		result = b.Plans[0]
		b.Plans = b.Plans[1:]
	}
	if result == nil && action == "sweep-due" {
		result = SweepVerdict{OK: true, Due: true, Carry: []string{}, Forced: []ForcedRead{}, OnlyKinds: []ResourceKind{}, Steps: []SweepStep{SweepStepConnections, SweepStepAnalytics}, Reason: "Nothing has been swept yet."}
	}
	if result == nil {
		result = Object{}
	}
	if into == nil {
		return nil
	}
	data, err := json.Marshal(result)
	if err != nil {
		return err
	}
	return json.Unmarshal(data, into)
}
func (b *fakeBridge) Peek(context.Context, []string) (pending Pending, err error) {
	err = b.call("peek", nil, &pending)
	return pending, err
}
func (b *fakeBridge) Claim(context.Context, string, []string) (pending Pending, err error) {
	err = b.call("claim", nil, &pending)
	return pending, err
}
func (b *fakeBridge) Material(context.Context, string) (material Material, err error) {
	err = b.call("material", nil, &material)
	return material, err
}
func (b *fakeBridge) Report(_ context.Context, _, _ string, report ControllerReport) error {
	err := b.call("report", report, nil)
	if b.Reported != nil {
		b.Reported()
	}
	return err
}
func (b *fakeBridge) Schedule(context.Context, string) error { return b.call("schedule", nil, nil) }
func (b *fakeBridge) SweepDue(context.Context, string) (verdict SweepVerdict, err error) {
	err = b.call("sweep-due", nil, &verdict)
	return verdict, err
}
func (b *fakeBridge) GlancePlan(context.Context, string) (plan GlancePlan, err error) {
	err = b.call("glance-plan", nil, &plan)
	return plan, err
}
func (b *fakeBridge) Glance(_ context.Context, _ string, observations GlanceObservations) error {
	return b.call("glance", observations, nil)
}
func (b *fakeBridge) Connections(_ context.Context, _ string, records []ConnectionRecord) error {
	return b.call("connections", records, nil)
}
func (b *fakeBridge) Inventory(_ context.Context, _ string, inventory Inventory) error {
	return b.call("inventory", inventory, nil)
}
func (b *fakeBridge) AnalyticsPlan(_ context.Context, sites []AnalyticsSiteIdentity) (plan AnalyticsPlan, err error) {
	err = b.call("analytics-plan", sites, &plan)
	return plan, err
}
func (b *fakeBridge) Analytics(_ context.Context, _ string, readings AnalyticsReadings) error {
	return b.call("analytics", readings, nil)
}
func (b *fakeBridge) Steps(_ context.Context, _ string, failures []StepFailure) error {
	return b.call("steps", failures, nil)
}
func (b *fakeBridge) actions() []string {
	b.mu.Lock()
	defer b.mu.Unlock()
	a := []string{}
	for _, c := range b.Calls {
		a = append(a, c.Action)
	}
	return a
}

type fakeProviders struct {
	Rounds         [][]ConnectionRecord
	ProbeCalls     int
	Apply          []bool
	ExecErr        error
	Carried        []string
	Only           []ResourceKind
	Sites          []AnalyticsSiteIdentity
	AnalyticsCalls int
	SnapshotOpen   bool
	Material       bool
	Executed       []Resource
	// InSweep is, for each operation executed, whether its context carried
	// the sweep's snapshot.
	InSweep []bool
	// Reading, when set, is called as the sweep reads, before it answers.
	Reading func()
}

type sweepKey struct{}

func (*fakeProviders) Capabilities() []Capability        { return []Capability{{"example.kind", "reconcile"}} }
func (p *fakeProviders) NeedsMaterial(ResourceKind) bool { return p.Material }
func (p *fakeProviders) Execute(ctx context.Context, resource Resource, _ string, apply bool) (Result, error) {
	p.InSweep = append(p.InSweep, ctx.Value(sweepKey{}) != nil)
	p.Apply = append(p.Apply, apply)
	p.Executed = append(p.Executed, resource)
	return Result{Changed: true, Status: Object{"ready": true}, Message: "Current."}, p.ExecErr
}
func (p *fakeProviders) Connections(_ context.Context, carry []string) ([]ConnectionRecord, error) {
	p.Carried = carry
	p.ProbeCalls++
	if len(p.Rounds) == 0 {
		return []ConnectionRecord{}, nil
	}
	i := min(p.ProbeCalls-1, len(p.Rounds)-1)
	return append([]ConnectionRecord{}, p.Rounds[i]...), nil
}
func (p *fakeProviders) Inventory(_ context.Context, only, _ []ResourceKind, _ []ForcedRead) (Inventory, error) {
	p.Only = only
	if p.Reading != nil {
		p.Reading()
	}
	read := KindReport{OK: true, Records: []any{"as read"}}
	return Inventory{"example.kind": read, "example.other": read}, nil
}
func (p *fakeProviders) AnalyticsSites(context.Context) ([]AnalyticsSiteIdentity, error) {
	return p.Sites, nil
}
func (p *fakeProviders) Analytics(context.Context, []AnalyticsSiteIdentity, []AnalyticsWindow) (AnalyticsReadings, error) {
	p.AnalyticsCalls++
	return AnalyticsReadings{}, nil
}
func (*fakeProviders) Glance(context.Context, GlancePlan) (GlanceObservations, error) {
	return GlanceObservations{}, nil
}
func (*fakeProviders) StepFailures() []StepFailure { return []StepFailure{} }
func (p *fakeProviders) BeginSnapshot(ctx context.Context) (context.Context, func()) {
	p.SnapshotOpen = true
	return context.WithValue(ctx, sweepKey{}, true), func() { p.SnapshotOpen = false }
}

func newWorker() (*Worker, *fakeBridge, *fakeProviders) {
	b := &fakeBridge{Responses: map[string]any{}, Fail: map[string]error{}}
	p := &fakeProviders{}
	w := &Worker{ID: "example-controller", Bridge: b, Providers: p, Output: io.Discard, Log: slog.New(slog.NewTextHandler(io.Discard, nil))}
	return w, b, p
}
func pending(id string) Pending {
	return Pending{Operation: &Operation{ID: id, Action: "reconcile"}, Resource: Resource{Key: "example", Kind: "example.kind", Generation: 7, Spec: Object{}}}
}

func TestPlanDoesNotClaimReportScheduleOrLoadMaterial(t *testing.T) {
	w, b, p := newWorker()
	b.Responses["peek"] = pending("operation")
	p.Material = true
	code, err := w.Run(t.Context(), false)
	if err != nil || code != 0 {
		t.Fatalf("%d %v", code, err)
	}
	if !reflect.DeepEqual(b.actions(), []string{"peek"}) || !reflect.DeepEqual(p.Apply, []bool{false}) {
		t.Fatalf("actions %v apply %v", b.actions(), p.Apply)
	}
}

// observing reads two panels for any plan.
type observing struct{ *fakeProviders }

func (observing) Glance(context.Context, GlancePlan) (GlanceObservations, error) {
	return GlanceObservations{{PanelID: GlancePanelIDInfrastructure}, {PanelID: GlancePanelIDWeather}}, nil
}

// Every observation is returned with the as_of of the plan it answers, which
// is how HQ tells a request the reading began after from one made during it.
func TestGlanceObservationsCarryTheirPlansMoment(t *testing.T) {
	w, b, p := newWorker()
	w.Providers = observing{p}
	asOf := "2026-01-02T03:04:05.000006+00:00"
	b.Responses["glance-plan"] = GlancePlan{OK: true, Panels: []GlancePanelID{GlancePanelIDInfrastructure, GlancePanelIDWeather}, AsOf: asOf}
	if code, err := w.Glances(t.Context()); code != 0 || err != nil {
		t.Fatalf("%d %v", code, err)
	}
	var reported GlanceObservations
	for _, c := range b.Calls {
		if c.Action == "glance" {
			reported = c.Payload.(GlanceObservations)
		}
	}
	if len(reported) != 2 {
		t.Fatalf("reported %v", reported)
	}
	for _, observation := range reported {
		if observation.AsOf != asOf {
			t.Errorf("%v", observation)
		}
	}
}

// A glance pass reads again while HQ still waits on a panel, which after a
// reported reading is a request made during it, and stops when it waits on
// none.
func TestAGlancePassReadsAgainForARequestMadeWhileItRead(t *testing.T) {
	w, b, p := newWorker()
	w.Providers = observing{p}
	panels := []GlancePanelID{GlancePanelIDInfrastructure}
	b.Plans = []GlancePlan{{Panels: panels, AsOf: "2026-01-02T03:04:05+00:00"}, {Panels: panels, AsOf: "2026-01-02T03:04:09+00:00"}}
	b.Responses["glance-plan"] = GlancePlan{Panels: []GlancePanelID{}}

	code, err := w.Glances(t.Context())

	want := []string{"glance-plan", "glance", "glance-plan", "glance", "glance-plan"}
	if code != 0 || err != nil || !reflect.DeepEqual(b.actions(), want) {
		t.Fatalf("%d %v %v", code, err, b.actions())
	}
}

// Asked without end, a glance pass still ends, and it never claims, sweeps
// or reports steps: those are the controller pass's.
func TestAGlancePassIsBoundedAndDoesNothingElse(t *testing.T) {
	w, b, p := newWorker()
	w.Providers = observing{p}
	b.Responses["glance-plan"] = GlancePlan{Panels: []GlancePanelID{GlancePanelIDWeather}, AsOf: "2026-01-02T03:04:05+00:00"}

	code, err := w.Glances(t.Context())

	if code != 0 || err != nil {
		t.Fatalf("%d %v", code, err)
	}
	for _, action := range b.actions() {
		if action != "glance-plan" && action != "glance" {
			t.Errorf("a glance pass asked HQ for %s", action)
		}
	}
	if len(b.actions()) != 2*GlanceLimit {
		t.Errorf("read %v, want %d readings", b.actions(), GlanceLimit)
	}
}

// A report HQ refused is not read again at once: the refusal would repeat.
func TestAGlancePassStopsWhenHQRefusesItsReport(t *testing.T) {
	w, b, p := newWorker()
	w.Providers = observing{p}
	b.Responses["glance-plan"] = GlancePlan{Panels: []GlancePanelID{GlancePanelIDWeather}, AsOf: "2026-01-02T03:04:05+00:00"}
	b.Fail["glance"] = errors.New("no refresh is pending for weather")

	code, err := w.Glances(t.Context())

	if code != 0 || err != nil || !reflect.DeepEqual(b.actions(), []string{"glance-plan", "glance"}) {
		t.Fatalf("%d %v %v", code, err, b.actions())
	}
}

func TestAGlancePassWithoutAPlanFails(t *testing.T) {
	w, b, _ := newWorker()
	b.Fail["glance-plan"] = errors.New("HQ is not serving the bridge")

	if code, err := w.Glances(t.Context()); code != 1 || err == nil {
		t.Fatalf("%d %v", code, err)
	}
}

func TestIdleApplyOrder(t *testing.T) {
	w, b, p := newWorker()
	code, err := w.Run(t.Context(), true)
	want := []string{"claim", "sweep-due", "connections", "inventory", "analytics", "schedule", "claim", "steps"}
	if code != 0 || err != nil || !reflect.DeepEqual(b.actions(), want) {
		t.Fatalf("%d %v %v", code, err, b.actions())
	}
	if p.SnapshotOpen {
		t.Fatal("snapshot leaked beyond sweep")
	}
}

// A pass runs the steps HQ names and reads the kinds it names, each apart.
func TestASweepRunsTheStepsItIsTold(t *testing.T) {
	for _, c := range []struct {
		name      string
		steps     []string
		probed    bool
		analytics bool
	}{
		{"kinds alone", []string{}, false, false},
		{"connections", []string{"connections"}, true, false},
		{"analytics", []string{"analytics"}, false, true},
		{"both", []string{"connections", "analytics"}, true, true},
	} {
		t.Run(c.name, func(t *testing.T) {
			w, b, p := newWorker()
			b.Responses["sweep-due"] = Object{"due": true, "carry": []string{"example-ssh"}, "only_kinds": []string{"example.kind"}, "forced": []Object{}, "steps": c.steps}
			_, err := w.Run(t.Context(), true)
			if err != nil || !reflect.DeepEqual(p.Only, []ResourceKind{"example.kind"}) {
				t.Fatalf("%v %#v", err, p)
			}
			if probed := slices.Contains(b.actions(), "connections"); probed != c.probed {
				t.Errorf("connections probed: %t", probed)
			}
			if read := slices.Contains(b.actions(), "analytics"); read != c.analytics {
				t.Errorf("analytics read: %t", read)
			}
		})
	}
}

func TestProviderFailureReportsGenerationAndStillSweeps(t *testing.T) {
	w, b, p := newWorker()
	b.Pending = []Pending{pending("first"), pending("second")}
	p.ExecErr = &ProviderError{Message: "Provider refused.", Status: Object{"partial": true}}
	code, err := w.Run(t.Context(), true)
	if err != nil || code != 1 || len(p.Apply) != 1 {
		t.Fatalf("%d %v %#v", code, err, p.Apply)
	}
	for _, call := range b.Calls {
		if call.Action == "report" {
			report, ok := call.Payload.(ControllerReport)
			if !ok || report.Success != false || report.ObservedGeneration != int64(7) {
				t.Fatalf("%#v", call.Payload)
			}
		}
	}
	if !reflect.DeepEqual(b.actions(), []string{"claim", "report", "sweep-due", "connections", "inventory", "analytics", "schedule", "steps"}) {
		t.Fatal(b.actions())
	}
}

// A provider failure wrapped with context is still a refused operation, and
// its report says the whole chain.
func TestWrappedProviderFailureIsReportedWithItsContext(t *testing.T) {
	w, b, p := newWorker()
	b.Pending = []Pending{pending("first")}
	p.ExecErr = fmt.Errorf("reconcile rewrite: %w", &ProviderError{Message: "provider answered 403", Failure: FailureClassPermission})
	if code, err := w.Run(t.Context(), true); err != nil || code != 1 {
		t.Fatalf("%d %v", code, err)
	}
	for _, call := range b.Calls {
		if call.Action == "report" {
			report := call.Payload.(ControllerReport)
			if report.Success || report.Message != "reconcile rewrite: provider answered 403" {
				t.Fatalf("%#v", report)
			}
		}
	}
}

// An operation stopped for an allowance spent is reported to HQ as not
// applied, in the provider's words, and stops the queue; the pass still
// exits 0, since nothing failed. Any other refusal fails the pass.
func TestAStopForAnAllowanceSpentDoesNotFailThePass(t *testing.T) {
	for name, tc := range map[string]struct {
		err  error
		code int
	}{
		"the controller's budget": {&ProviderError{Message: "the sweep's budget is spent, the last reading stands", Limited: true}, 0},
		"wrapped":                 {fmt.Errorf("reconcile rewrite: %w", &ProviderError{Message: "rate limited until 17:47 UTC", Limited: true}), 0},
		"a refusal":               {&ProviderError{Message: "provider answered 403", Failure: FailureClassPermission, HTTPStatus: 403}, 1},
	} {
		t.Run(name, func(t *testing.T) {
			w, b, p := newWorker()
			var out strings.Builder
			w.Output = &out
			b.Pending = []Pending{pending("first"), pending("second")}
			p.ExecErr = tc.err

			code, err := w.Run(t.Context(), true)

			if err != nil || code != tc.code || len(p.Apply) != 1 {
				t.Fatalf("exit %d (want %d), %v, applied %d", code, tc.code, err, len(p.Apply))
			}
			reports := 0
			for _, call := range b.Calls {
				if report, ok := call.Payload.(ControllerReport); ok && call.Action == "report" {
					reports++
					if report.Success || report.Message != tc.err.Error() {
						t.Fatalf("HQ is told the operation did not apply, and why: %#v", report)
					}
				}
			}
			var line map[string]any
			if reports != 1 || json.Unmarshal([]byte(out.String()), &line) != nil || line["ok"] != false || line["operation"] != "first" {
				t.Fatalf("reports %d, printed %q", reports, out.String())
			}
		})
	}
}
func TestFailedReportDoesNotPreventSweepOrBecomeSuccess(t *testing.T) {
	w, b, _ := newWorker()
	b.Pending = []Pending{pending("first")}
	want := errors.New("report unavailable")
	b.Fail["report"] = want
	code, err := w.Run(t.Context(), true)
	if code != 1 || !errors.Is(err, want) {
		t.Fatalf("%d %v", code, err)
	}
	if !reflect.DeepEqual(b.actions(), []string{"claim", "report", "sweep-due", "connections", "inventory", "analytics", "schedule", "steps"}) {
		t.Fatal(b.actions())
	}
}

// Work the doorbell rings for while the sweep reads is claimed, applied and
// reported before the sweep ends, outside the sweep's snapshot, and the kind
// it acted on is withheld from the sweep's inventory, whose reading of it may
// predate the operation, so HQ keeps what the operation's report settled.
func TestARingWhileTheSweepReadsIsClaimedBeforeItEnds(t *testing.T) {
	w, b, p := newWorker()
	bell := make(chan struct{}, 1)
	w.Bell = bell
	reported := make(chan struct{})
	b.Reported = func() { close(reported) }
	p.Reading = func() {
		b.mu.Lock()
		b.Pending = []Pending{pending("rung")}
		b.mu.Unlock()
		rang := time.Now()
		bell <- struct{}{}
		<-reported
		t.Logf("rung mid-sweep, reported %s later", time.Since(rang))
	}

	code, err := w.Run(t.Context(), true)

	if code != 0 || err != nil {
		t.Fatalf("%d %v", code, err)
	}
	actions := b.actions()
	if slices.Index(actions, "report") > slices.Index(actions, "inventory") {
		t.Fatalf("the rung operation waited for the sweep: %v", actions)
	}
	if !slices.Equal(p.InSweep, []bool{false}) {
		t.Errorf("the operation read through the sweep's snapshot: %v", p.InSweep)
	}
	for _, call := range b.Calls {
		if call.Action != "inventory" {
			continue
		}
		inventory := call.Payload.(Inventory)
		if acted := inventory["example.kind"]; !acted.Carried || len(acted.Records) != 0 {
			t.Errorf("the kind an operation acted on mid-read was reported as read: %+v", acted)
		}
		if other := inventory["example.other"]; other.Carried || len(other.Records) != 1 {
			t.Errorf("a kind no operation touched was withheld: %+v", other)
		}
	}
}

func TestQueueIsBoundedBeforeAndAfterSweep(t *testing.T) {
	w, b, p := newWorker()
	for range 15 {
		b.Pending = append(b.Pending, pending("operation"))
	}
	code, err := w.Run(t.Context(), true)
	if code != 0 || err != nil || len(p.Apply) != 2*ApplyLimit {
		t.Fatalf("%d %v calls=%d", code, err, len(p.Apply))
	}
}
func TestNetworkFailureIsRetriedAndOnlyPartialOutageForgiven(t *testing.T) {
	bad := ConnectionRecord{ConnectionRef: "a", OK: false, Failure: "network", Detail: "no answer", Probed: true}
	good := ConnectionRecord{ConnectionRef: "b", OK: true, Probed: true}
	refused := ConnectionRecord{ConnectionRef: "c", OK: false, Failure: "credential", Probed: true}
	for _, tc := range []struct {
		name        string
		rounds      [][]ConnectionRecord
		code, calls int
	}{
		{"recovered", [][]ConnectionRecord{{bad}, {good}}, 0, 2},
		{"partial", [][]ConnectionRecord{{bad, good}, {bad, good}}, 0, 2},
		{"total", [][]ConnectionRecord{{bad}, {bad}}, 1, 2},
		{"credential", [][]ConnectionRecord{{refused, good}}, 1, 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			w, _, p := newWorker()
			if tc.name == "recovered" {
				tc.rounds[1] = []ConnectionRecord{{ConnectionRef: "a", OK: true, Probed: true}}
			}
			p.Rounds = tc.rounds
			code, err := w.Run(t.Context(), false)
			if err != nil || code != tc.code || p.ProbeCalls != tc.calls {
				t.Fatalf("%d %v probes=%d", code, err, p.ProbeCalls)
			}
		})
	}
}
func TestAnalyticsPlanContainsNoProviderAccountIdentity(t *testing.T) {
	w, b, p := newWorker()
	p.Sites = []AnalyticsSiteIdentity{{ConnectionRef: "example", SiteTag: "site"}}
	_, err := w.Run(t.Context(), true)
	if err != nil {
		t.Fatal(err)
	}
	for _, call := range b.Calls {
		if call.Action == "analytics-plan" {
			want := []AnalyticsSiteIdentity{{ConnectionRef: "example", SiteTag: "site"}}
			if !reflect.DeepEqual(call.Payload, want) {
				t.Fatalf("%#v", call.Payload)
			}
		}
	}
}

// Each pass prints its contract line, key for key.
func TestPassOutputKeysAreTheContracts(t *testing.T) {
	keys := func(value any) []string {
		raw, err := json.Marshal(value)
		if err != nil {
			t.Fatal(err)
		}
		var fields map[string]json.RawMessage
		_ = json.Unmarshal(raw, &fields)
		found := []string{}
		for key := range fields {
			found = append(found, key)
		}
		slices.Sort(found)
		return found
	}
	for name, tc := range map[string]struct {
		value any
		want  []string
	}{
		"idle":    {IdlePassOutput{OK: true, Mode: PassModeApply}, []string{"claimed", "mode", "ok"}},
		"plan":    {PlanPassOutput{Connections: []ConnectionRecord{}, Warnings: []string{}}, []string{"claimed", "connections", "mode", "ok", "plan", "warnings"}},
		"applied": {AppliedOperationOutput{}, []string{"changed", "ok", "operation", "resource"}},
		"refused": {RefusedOperationOutput{}, []string{"message", "ok", "operation", "resource"}},
	} {
		if got := keys(tc.value); !reflect.DeepEqual(got, tc.want) {
			t.Errorf("%s: %v, want %v", name, got, tc.want)
		}
	}
	raw, _ := json.Marshal(PlanPassOutput{})
	if !strings.Contains(string(raw), `"plan":null`) {
		t.Errorf("an empty plan must print null: %s", raw)
	}
}

// sealedPending is a claimed action on the vector's resource, whose kind
// needs material carrying the vector's sealed value.
func sealedPending(t *testing.T) (*Worker, *fakeBridge, *fakeProviders, vector) {
	t.Helper()
	v := readVector(t)
	w, b, p := newWorker()
	p.Material = true
	claimed := pending("first")
	claimed.Resource.Key = v.ResourceKey
	b.Pending = []Pending{claimed}
	b.Responses["material"] = Material{Fullchain: "example chain", Domains: []string{"a.example"}, Slots: map[string]string{v.Slot: v.Sealed}}
	return w, b, p, v
}

// The run's keys open each sealed slot, and the action is handed the
// plaintext with the public parts of its material.
func TestMaterialIsOpenedForTheActionThatNeedsIt(t *testing.T) {
	w, _, p, v := sealedPending(t)
	w.Opener = vectorOpener(t)

	if _, refusal, err := w.queue().applyOne(t.Context()); err != nil || refusal != nil {
		t.Fatalf("%v %v", refusal, err)
	}
	opened, ok := p.Executed[0].Spec["material"].(OpenedMaterial)
	if !ok || opened.Secrets[v.Slot] != v.Plaintext || opened.Fullchain != "example chain" || !slices.Equal(opened.Domains, []string{"a.example"}) {
		t.Fatalf("the action was handed %#v", p.Executed[0].Spec["material"])
	}
}

// A sealed value this run cannot open refuses its action, says which slot,
// and the pass goes on to sweep.
func TestASealedValueThatDoesNotOpenFailsOnlyItsAction(t *testing.T) {
	empty, err := NewOpener(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	for name, opener := range map[string]Unsealer{
		"no seed for its key": empty,
		"no keys lent":        nil,
		"keys unreadable":     Unopenable{Err: errors.New("the sealing keys could not be read")},
	} {
		t.Run(name, func(t *testing.T) {
			w, b, p, v := sealedPending(t)
			w.Opener = opener

			code, err := w.Run(t.Context(), true)

			if err != nil || code != 1 || len(p.Executed) != 0 {
				t.Fatalf("%d %v executed %d", code, err, len(p.Executed))
			}
			reported := false
			for _, call := range b.Calls {
				if report, ok := call.Payload.(ControllerReport); ok && call.Action == "report" {
					reported = !report.Success && strings.Contains(report.Message, v.Slot)
				}
			}
			if !reported || !slices.Contains(b.actions(), "schedule") {
				t.Fatalf("calls %v", b.Calls)
			}
		})
	}
}
