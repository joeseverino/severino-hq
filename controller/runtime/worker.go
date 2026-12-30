package runtime

import (
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"time"

	"github.com/joeseverino/severino-hq/controller/internal/clock"
)

const ApplyLimit = 5

type Worker struct {
	ID        string
	Bridge    Bridge
	Providers Providers
	Output    io.Writer
	Log       *slog.Logger
	// Bell receives each time HQ rings this controller's doorbell (Rings),
	// so work queued while a pass sweeps is claimed at once; nil hears
	// nothing, and that work waits for the claim after the sweep.
	Bell <-chan struct{}
}

func (w *Worker) logger() *slog.Logger {
	return cmp.Or(w.Log, slog.Default())
}

func (w *Worker) emit(value any) error {
	if w.Output == nil {
		return errors.New("controller output is not configured")
	}
	return json.NewEncoder(w.Output).Encode(value)
}

// post reports to HQ. A report HQ did not take is logged and the pass goes on:
// the next pass reports again.
func (w *Worker) post(action string, err error) {
	if err != nil {
		w.logger().Warn("controller report skipped", slog.String("action", action), slog.Any("error", err))
	}
}

// claimable is every kind:action this controller has a handler for.
func (w *Worker) claimable() []string {
	capabilities := []string{}
	for _, capability := range w.Providers.Capabilities() {
		capabilities = append(capabilities, string(capability.Kind)+":"+capability.Action)
	}
	return capabilities
}

// Run claims queued work, sweeps while claiming whatever the doorbell rings
// for, and claims once more after the sweep. A failed operation stops its
// queue, but does not prevent observing the estate.
func (w *Worker) Run(ctx context.Context) (int, error) {
	var phases PassPhases
	took := lap()
	q, err := w.apply(ctx, &phases, took)
	w.post("steps", w.Bridge.Steps(ctx, w.ID, w.Providers.StepFailures()))
	phases.Steps = took()
	if err != nil {
		return 1, err
	}
	if q.applied == 0 && !q.stopped {
		if err := w.emit(IdlePassOutput{OK: true, Mode: PassModeApply, Phases: phases}); err != nil {
			return 1, err
		}
	}
	if q.failed {
		return 1, nil
	}
	return 0, nil
}

// apply claims, sweeps, schedules and claims again, recording into phases
// what each took, so the pass's own line says where its time went.
func (w *Worker) apply(ctx context.Context, phases *PassPhases, took func() int64) (*queue, error) {
	q := w.queue()
	q.drain(ctx)
	phases.Drain = took()
	stop := q.listen(ctx)
	sweepErr := w.sweep(ctx, q)
	phases.Sweep = took()
	if sweepErr == nil {
		sweepErr = w.Bridge.Schedule(ctx, w.ID)
		phases.Schedule = took()
	}
	stop()
	if q.err != nil {
		return q, q.err
	}
	if sweepErr != nil {
		return q, sweepErr
	}
	q.drain(ctx)
	phases.Claim = took()
	return q, q.err
}

// lap answers the milliseconds since it was made or last called.
func lap() func() int64 {
	last := time.Now()
	return func() int64 {
		now := time.Now()
		elapsed := now.Sub(last).Milliseconds()
		last = now
		return elapsed
	}
}

// GlanceLimit bounds the readings one glance pass takes.
const GlanceLimit = 3

// Glances is a glance pass, the whole of one: it reads again while HQ is
// still waiting on a panel, which after a reading it reported is a request
// made during that reading, up to GlanceLimit readings. It fails only when
// HQ gave it no plan at all.
func (w *Worker) Glances(ctx context.Context) (int, error) {
	for range GlanceLimit {
		again, err := w.glance(ctx)
		if err != nil {
			return 1, err
		}
		if !again {
			break
		}
	}
	return 0, nil
}

// glance reads the dashboard panels HQ is waiting on and reports them;
// whether it read and HQ took the report, so a pass may read again, and the
// error when HQ gave no plan. Each observation carries the plan's as_of, so
// HQ answers only the requests the plan saw: one made while this reads waits
// for a reading begun after it.
func (w *Worker) glance(ctx context.Context) (bool, error) {
	plan, err := w.Bridge.GlancePlan(ctx, w.ID)
	if err != nil {
		w.logger().Warn("glance plan unavailable", slog.Any("error", err))
		return false, err
	}
	if len(plan.Panels) == 0 {
		return false, nil
	}
	result, err := w.Providers.Glance(ctx, plan)
	if err != nil {
		w.logger().Warn("glance read failed", slog.Any("error", err))
		return false, nil
	}
	for i := range result {
		result[i].AsOf = plan.AsOf
	}
	err = w.Bridge.Glance(ctx, w.ID, result)
	w.post("glance", err)
	return err == nil, nil
}

// Probe is a probe pass, the whole of one: it asks every connection whether
// it answers, and claims and reports nothing.
// It fails when probeHealth says the connections are not healthy.
func (w *Worker) Probe(ctx context.Context) (int, error) {
	connections, err := w.Providers.Connections(ctx, nil)
	if err != nil {
		return 1, err
	}
	healthy, warnings := probeHealth(connections)
	err = w.emit(ProbePassOutput{OK: healthy, Mode: PassModeProbe, Connections: connections, Warnings: warnings})
	if err != nil {
		return 1, err
	}
	if !healthy {
		return 1, nil
	}
	return 0, nil
}

// applyQueued applies up to ApplyLimit operations; how many applied, whether
// a refused one stopped the queue, and whether that refusal is a failure. A
// refusal for an allowance spent stops the queue without failing the pass:
// HQ is told it was limited and queues the operation again for the next round.
func (q *queue) applyQueued(ctx context.Context) (applied int, stopped, failed bool, err error) {
	for range ApplyLimit {
		claimed, refusal, err := q.applyOne(ctx)
		if err != nil {
			return applied, false, false, err
		}
		if !claimed {
			return applied, false, false, nil
		}
		if refusal != nil {
			return applied, true, !refusal.Limited, nil
		}
		applied++
	}
	return applied, false, false, nil
}

// applyOne claims and applies one operation: whether one was claimed, and the
// provider's refusal of it, which HQ has been told.
func (q *queue) applyOne(ctx context.Context) (bool, *ProviderError, error) {
	w := q.w
	pending, err := w.Bridge.Claim(ctx, w.ID, w.claimable())
	if err != nil {
		return false, nil, err
	}
	if pending.Operation == nil {
		return false, nil, nil
	}
	resource := pending.Resource
	q.begin(resource.Kind)
	defer q.end(resource.Kind)
	release := w.hold(ctx, pending.Operation.ID)
	// A grant GitHub already made is handed over though the pass is ending.
	keeping := WithKeeping(ctx, func(kept GitHubGrantKept) error {
		ctx := context.WithoutCancel(ctx)
		var answer GitHubGrantAnswer
		err := untilAnswered(ctx, func() (err error) {
			answer, err = w.Bridge.KeepGrant(ctx, w.ID, pending.Operation.ID, kept)
			return err
		})
		if err != nil {
			return &ProviderError{Message: "HQ could not save this GitHub sign-in. Connect the account again.", Err: err}
		}
		if answer.Refused != "" {
			return &ProviderError{Message: answer.Refused}
		}
		return nil
	})
	var madeAs *GitHubMadeAs
	naming := WithMadeAs(keeping, func(as GitHubMadeAs) {
		// The merge that was asked for comes first; what HQ puts back after it is its own.
		if madeAs == nil {
			madeAs = &as
		}
	})
	var renewal *CertificateRenewal
	deciding := WithRenewal(naming, func(due *CertificateRenewal) { renewal = due })
	result, err := w.execute(WithReached(deciding, func(status any) {
		var progress RunProgress
		if data, err := json.Marshal(status); err == nil && json.Unmarshal(data, &progress.Status) == nil {
			_ = w.Bridge.Renew(ctx, w.ID, pending.Operation.ID, progress)
		}
	}), pending, resource)
	release()
	var refusal *ProviderError
	if err != nil && !errors.As(err, &refusal) {
		return true, nil, err
	}
	var message, detail string
	if refusal != nil {
		reason, cause := Said(err)
		message, detail = ReportText(reason), ReportText(cause)
		result = Result{Status: refusal.Status, Message: message, Conditions: []Condition{
			{Type: ConditionDegraded, Status: true, Reason: "ProviderError", Message: message},
		}}
	}
	report := ControllerReport{
		Success:            refusal == nil,
		ObservedGeneration: resource.Generation,
		Status:             result.Status,
		Conditions:         result.Conditions,
		Message:            result.Message,
		Changed:            result.Changed,
		Detail:             detail,
		MadeAs:             madeAs,
		Renewal:            renewal,
		Limited:            refusal != nil && refusal.Limited,
		Unreachable:        refusal != nil && refusal.Failure == FailureClassNetwork,
	}
	if err := q.report(func() error { return w.report(ctx, pending.Operation.ID, report) }); err != nil {
		if _, refused := errors.AsType[*BridgeRefusal](err); !refused {
			return true, nil, err
		}
		// HQ ended this one with why, so the next is claimed.
		return true, nil, w.emit(RefusedOperationOutput{OK: false, Operation: pending.Operation.ID, Resource: resource.Key, Message: ReportText(err.Error())})
	}
	var output any = AppliedOperationOutput{OK: true, Operation: pending.Operation.ID, Resource: resource.Key, Changed: result.Changed}
	if refusal != nil {
		output = RefusedOperationOutput{OK: false, Operation: pending.Operation.ID, Resource: resource.Key, Message: message, Detail: detail}
	}
	return true, refusal, w.emit(output)
}

// How often work under way renews its lease, and how soon a call HQ did not
// answer is made again.
const (
	RenewEvery = 40 * time.Second
	retryEvery = 5 * time.Second
)

// hold renews the operation's lease until the function it returns is called,
// which waits for a renewal under way. A write to a provider is never cut
// short: what HQ answers is for the report to hear.
func (w *Worker) hold(ctx context.Context, operation string) func() {
	ctx, cancel := context.WithCancel(ctx)
	ended := make(chan struct{})
	go func() {
		defer close(ended)
		for wait := RenewEvery; clock.Sleep(ctx, wait) == nil; {
			wait = RenewEvery
			if w.Bridge.Renew(ctx, w.ID, operation, RunProgress{}) != nil {
				wait = retryEvery
			}
		}
	}()
	return func() { cancel(); <-ended }
}

// report sends how the operation ended until HQ answers. One HQ refuses after a
// try whose answer was lost, it took then, which ended the operation.
func (w *Worker) report(ctx context.Context, operation string, report ControllerReport) error {
	lost := false
	return untilAnswered(ctx, func() error {
		err := w.Bridge.Report(ctx, w.ID, operation, report)
		if _, refused := errors.AsType[*BridgeRefusal](err); refused && lost {
			return nil
		}
		lost = err != nil
		return err
	})
}

// untilAnswered tells HQ something until it answers, for as long as a lease
// stands.
func untilAnswered(ctx context.Context, tell func() error) error {
	for until := time.Now().Add(time.Duration(ClaimLeaseSeconds) * time.Second); ; {
		err := tell()
		_, refused := errors.AsType[*BridgeRefusal](err)
		if err == nil || refused || time.Now().After(until) || clock.Sleep(ctx, retryEvery) != nil {
			return err
		}
	}
}

// execute applies a claimed action.
func (w *Worker) execute(ctx context.Context, pending Pending, resource Resource) (Result, error) {
	return w.Providers.Execute(WithPending(ctx, pending), resource, pending.Operation.Action)
}
