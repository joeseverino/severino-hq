package runtime

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"slices"
	"strings"
	"sync"
	"testing"
	"testing/synctest"
	"time"
	"unicode/utf8"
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
	// Away is how many calls after a claim go unanswered.
	Away int
	// Plans answer glance-plan in turn, then Responses does.
	Plans []GlancePlan
	// Reported, when set, is called after each report HQ is handed.
	Reported func()
}

func (b *fakeBridge) call(action string, payload, into any) error {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.Calls = append(b.Calls, bridgeCall{action, payload})
	if b.Away > 0 && action != "claim" {
		b.Away--
		return errors.New("HQ is restarting")
	}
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
func (b *fakeBridge) Claim(context.Context, string, []string) (pending Pending, err error) {
	err = b.call("claim", nil, &pending)
	return pending, err
}
func (b *fakeBridge) Material(context.Context, string) (material Material, err error) {
	err = b.call("material", nil, &material)
	return material, err
}
func (b *fakeBridge) Renew(context.Context, string, string) error { return b.call("renew", nil, nil) }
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
	Found      []ConnectionRecord
	ProbeCalls int
	ExecErr    error
	Carried    []string
	// Read is what the sweep was told to read, nil before it reads.
	Read           *SweepRead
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
func (p *fakeProviders) Execute(ctx context.Context, resource Resource, _ string) (Result, error) {
	p.InSweep = append(p.InSweep, ctx.Value(sweepKey{}) != nil)
	p.Executed = append(p.Executed, resource)
	return Result{Changed: true, Status: Object{"ready": true}, Message: "Current."}, p.ExecErr
}
func (p *fakeProviders) Connections(_ context.Context, carry []string) ([]ConnectionRecord, error) {
	p.Carried = carry
	p.ProbeCalls++
	return append([]ConnectionRecord{}, p.Found...), nil
}
func (p *fakeProviders) Inventory(_ context.Context, told SweepRead) (Inventory, error) {
	p.Read = &told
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
	b := &fakeBridge{Responses: map[string]any{"sweep-due": goldenVerdict("nothing swept yet")}, Fail: map[string]error{}}
	p := &fakeProviders{}
	w := &Worker{ID: "example-controller", Bridge: b, Providers: p, Output: io.Discard, Log: slog.New(slog.NewTextHandler(io.Discard, nil))}
	return w, b, p
}
func pending(id string) Pending {
	return Pending{Operation: &Operation{ID: id, Action: "reconcile"}, Resource: Resource{Key: "example", Kind: "example.kind", Generation: 7, Spec: Object{}}}
}

// observing reads two panels for any plan.
type observing struct{ *fakeProviders }

func (observing) Glance(context.Context, GlancePlan) (GlanceObservations, error) {
	return GlanceObservations{{PanelID: GlancePanelIDInfrastructure}, {PanelID: GlancePanelIDWeather}}, nil
}

// A glance pass reads again while HQ still waits on a panel, which after a
// reported reading is a request made during it, and a bounded number of
// times. It asks HQ for nothing else, and a report HQ refused is not repeated.
// Every observation carries the as_of of the plan it answers, which is how HQ
// tells a request the reading began after from one made during it.
func TestAGlancePassReadsWhileHQWaitsOnAPanel(t *testing.T) {
	waiting, settled := GlancePlan{Panels: []GlancePanelID{GlancePanelIDInfrastructure}, AsOf: "2026-01-02T03:04:05+00:00"}, GlancePlan{Panels: []GlancePanelID{}}
	read := []string{"glance-plan", "glance"}
	for name, tc := range map[string]struct {
		plans []GlancePlan
		then  GlancePlan
		fail  string
		code  int
		want  []string
	}{
		"asked again while it read": {[]GlancePlan{waiting, waiting}, settled, "", 0, []string{"glance-plan", "glance", "glance-plan", "glance", "glance-plan"}},
		"asked without end":         {nil, waiting, "", 0, slices.Repeat(read, GlanceLimit)},
		"its report refused":        {nil, waiting, "glance", 0, read},
		"no plan":                   {nil, waiting, "glance-plan", 1, read[:1]},
	} {
		t.Run(name, func(t *testing.T) {
			w, b, p := newWorker()
			w.Providers = observing{p}
			b.Plans, b.Responses["glance-plan"] = tc.plans, tc.then
			if tc.fail != "" {
				b.Fail[tc.fail] = errors.New("HQ refused it")
			}
			if code, err := w.Glances(t.Context()); code != tc.code || (err != nil) != (tc.code != 0) || !slices.Equal(b.actions(), tc.want) {
				t.Errorf("%d %v %v", code, err, b.actions())
			}
			for _, call := range b.Calls {
				reported, _ := call.Payload.(GlanceObservations)
				if call.Action == "glance" && len(reported) != 2 || slices.ContainsFunc(reported, func(o GlanceObservation) bool { return o.AsOf != waiting.AsOf }) {
					t.Errorf("reported %+v for the plan of %s", reported, waiting.AsOf)
				}
			}
		})
	}
}

// A pass sweeps after its work whatever became of it, stops its queue at the
// first operation that failed, and exits as the work did. What it reports is
// cut to what HQ takes.
func TestAPassSweepsWhateverBecameOfItsWork(t *testing.T) {
	sweep := []string{"sweep-due", "connections", "inventory", "analytics", "schedule"}
	two := []Pending{pending("first"), pending("second")}
	unavailable := error(&BridgeRefusal{BridgeError{"report refused"}})
	long := func(text string) bool { return utf8.RuneCountInString(text) > ReportTextLimit }
	for name, tc := range map[string]struct {
		pending           []Pending
		refused, unheard  error
		code              int
		before, afterward []string
	}{
		"nothing to do":      {nil, nil, nil, 0, []string{"claim"}, []string{"claim", "steps"}},
		"a provider refused": {two, &ProviderError{Message: strings.Repeat("é", ReportTextLimit+50), Status: Object{"partial": true}}, nil, 1, []string{"claim", "report"}, []string{"steps"}},
		"a report not taken": {two, nil, unavailable, 1, []string{"claim", "report"}, []string{"steps"}},
	} {
		t.Run(name, func(t *testing.T) {
			w, b, p := newWorker()
			b.Pending, p.ExecErr, b.Fail["report"] = tc.pending, tc.refused, tc.unheard
			code, err := w.Run(t.Context())
			if want := slices.Concat(tc.before, sweep, tc.afterward); code != tc.code || !errors.Is(err, tc.unheard) || !slices.Equal(b.actions(), want) {
				t.Fatalf("%d %v %v", code, err, b.actions())
			}
			if p.SnapshotOpen {
				t.Error("the snapshot outlived its sweep")
			}
			for _, call := range b.Calls {
				if report, ok := call.Payload.(ControllerReport); ok && (report.Success != (tc.refused == nil) || report.ObservedGeneration != 7 ||
					long(report.Message) || slices.ContainsFunc(report.Conditions, func(c Condition) bool { return long(c.Message) })) {
					t.Errorf("reported %+v", report)
				}
			}
		})
	}
}

// Without a verdict from HQ a pass reads nothing, a provider's shared allowance
// included, and still schedules and claims what is queued.
func TestAPassWithNoVerdictSkipsItsSweep(t *testing.T) {
	w, b, _ := newWorker()
	b.Fail["sweep-due"] = errors.New("HQ did not answer")

	code, err := w.Run(t.Context())

	if want := []string{"claim", "sweep-due", "schedule", "claim", "steps"}; code != 0 || err != nil || !slices.Equal(b.actions(), want) {
		t.Fatalf("%d %v %v", code, err, b.actions())
	}
}

// An operation stopped for an allowance spent is reported to HQ as not
// applied and limited, in the provider's words, and stops the queue; the pass
// still exits 0, since nothing failed. Any other refusal fails the pass.
func TestAStopForAnAllowanceSpentDoesNotFailThePass(t *testing.T) {
	for name, tc := range map[string]struct {
		err  error
		code int
	}{
		"the controller's budget": {&ProviderError{Message: "the sweep's budget is spent, the last reading is kept", Limited: true}, 0},
		"wrapped":                 {fmt.Errorf("reconcile rewrite: %w", &ProviderError{Message: "rate limited until 17:47 UTC", Limited: true}), 0},
		"a refusal":               {&ProviderError{Message: "provider answered 403", Failure: FailureClassPermission, HTTPStatus: 403}, 1},
	} {
		t.Run(name, func(t *testing.T) {
			w, b, p := newWorker()
			var out strings.Builder
			w.Output = &out
			b.Pending = []Pending{pending("first"), pending("second")}
			p.ExecErr = tc.err

			code, err := w.Run(t.Context())

			if err != nil || code != tc.code || len(p.Executed) != 1 {
				t.Fatalf("exit %d (want %d), %v, applied %d", code, tc.code, err, len(p.Executed))
			}
			reports := 0
			for _, call := range b.Calls {
				if report, ok := call.Payload.(ControllerReport); ok && call.Action == "report" {
					reports++
					if report.Success || report.Message != tc.err.Error() || report.Limited != (tc.code == 0) {
						t.Fatalf("HQ is told the operation did not apply, why, and whether it was limited: %#v", report)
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

	code, err := w.Run(t.Context())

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
	code, err := w.Run(t.Context())
	if code != 0 || err != nil || len(p.Executed) != 2*ApplyLimit {
		t.Fatalf("%d %v calls=%d", code, err, len(p.Executed))
	}
}
func TestOnlyAPartialNetworkOutageIsForgiven(t *testing.T) {
	bad := ConnectionRecord{ConnectionRef: "a", OK: false, Failure: "network", Detail: "no answer", Probed: true}
	good := ConnectionRecord{ConnectionRef: "b", OK: true, Probed: true}
	refused := ConnectionRecord{ConnectionRef: "c", OK: false, Failure: "credential", Probed: true}
	for _, tc := range []struct {
		name  string
		found []ConnectionRecord
		code  int
	}{
		{"partial", []ConnectionRecord{bad, good}, 0},
		{"total", []ConnectionRecord{bad}, 1},
		{"credential", []ConnectionRecord{refused, good}, 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			w, _, p := newWorker()
			p.Found = tc.found
			code, err := w.Probe(t.Context())
			if err != nil || code != tc.code {
				t.Fatalf("%d %v", code, err)
			}
		})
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
	unlent, err := NewOpener("")
	if err != nil {
		t.Fatal(err)
	}
	for name, opener := range map[string]Unsealer{
		"no directory of keys": unlent,
		"no seed for its key":  empty,
		"no keys lent":         nil,
		"keys unreadable":      Unopenable{Err: errors.New("the sealing keys could not be read")},
	} {
		t.Run(name, func(t *testing.T) {
			w, b, p, v := sealedPending(t)
			w.Opener = opener

			code, err := w.Run(t.Context())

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

// slowProviders works for longer than a lease, then calls done.
type slowProviders struct {
	*fakeProviders
	done func()
}

func (p slowProviders) Execute(ctx context.Context, resource Resource, action string) (Result, error) {
	time.Sleep(2*time.Duration(ClaimLeaseSeconds)*time.Second + time.Second)
	p.done()
	return p.fakeProviders.Execute(ctx, resource, action)
}

// Work longer than its lease stays leased, and its report is sent until HQ
// answers: one refused at first is the pass's error, and one refused after a
// try whose answer was lost was taken then.
func TestLongWorkStaysLeasedAndItsReportIsSentUntilAnswered(t *testing.T) {
	refused := &BridgeRefusal{BridgeError{"not claimed"}}
	for _, c := range []struct {
		away       int
		says, want error
	}{{3, nil, nil}, {1, refused, nil}, {0, refused, refused}} {
		synctest.Test(t, func(t *testing.T) {
			w, b, p := newWorker()
			w.Providers = slowProviders{p, func() { b.mu.Lock(); b.Away = c.away; b.mu.Unlock() }}
			b.Pending = []Pending{pending("one")}
			b.Fail["report"] = c.says
			_, _, err := w.queue().applyOne(t.Context())
			sent := map[string]int{}
			for _, action := range b.actions() {
				sent[action]++
			}
			if !errors.Is(err, c.want) || sent["report"] != c.away+1 || sent["renew"] < 2*ClaimLeaseSeconds/int(RenewEvery/time.Second)-1 {
				t.Errorf("away for %d: %v, sent %v", c.away, err, sent)
			}
		})
	}
}
