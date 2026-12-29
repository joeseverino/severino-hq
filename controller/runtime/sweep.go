package runtime

import (
	"context"
	"log/slog"
	"slices"
)

// sweep reads what HQ says is due and reports it. Without a verdict it reads
// nothing: HQ would not take the report either, and the reads would spend an
// allowance others share.
//
// What somebody asked for is read and reported first, by itself. The rest,
// which the clock made due, gives way once the doorbell rings: it starts no
// more reads and reports those it made, and the ring starts the next pass,
// which reads what was asked for first. HQ has each kind left out due again
// once this pass's take of it lapses.
func (w *Worker) sweep(ctx context.Context, q *queue) error {
	verdict, err := w.Bridge.SweepDue(ctx, w.ID)
	if err != nil {
		w.logger().Warn("sweep skipped: HQ did not say what is due", slog.Any("error", err))
		return nil
	}
	if !verdict.Due || verdict.Plan == nil {
		return nil
	}
	ctx, closeSnapshot := w.Providers.BeginSnapshot(ctx, *verdict.Plan)
	defer closeSnapshot()
	q.reads()
	asked := SweepRead{Kinds: verdict.Read.Asked, Subjects: verdict.Read.Subjects}
	if err := w.read(ctx, q, asked); err != nil {
		return err
	}
	// Each step runs when HQ names it, on its own clock, whatever kinds the
	// pass reads.
	if slices.Contains(verdict.Steps, SweepStepConnections) {
		w.connections(ctx, verdict.Carry)
	}
	clocked := SweepRead{Kinds: slices.DeleteFunc(slices.Clone(verdict.Read.Kinds), func(kind ResourceKind) bool {
		return slices.Contains(verdict.Read.Asked, kind)
	})}
	if err := w.read(GivingWay(ctx, q.rung.Load), q, clocked); err != nil {
		return err
	}
	if !slices.Contains(verdict.Steps, SweepStepAnalytics) {
		return nil
	}
	sites, err := w.Providers.AnalyticsSites(ctx)
	if err != nil {
		w.logger().Warn("analytics sweep skipped", slog.String("phase", "sites"), slog.Any("error", err))
		return nil
	}
	readings, err := w.Providers.Analytics(ctx, sites, w.analyticsWindows(ctx, sites))
	if err != nil {
		w.logger().Warn("analytics sweep left sites out", slog.String("phase", "analytics"), slog.Any("error", err))
	}
	if len(readings.Sites) == 0 && err != nil {
		return nil
	}
	w.post("analytics", w.Bridge.Analytics(ctx, w.ID, readings))
	return nil
}

type giveWayKey struct{}

// GivingWay marks the reads under ctx as ones that give way once rung.
func GivingWay(ctx context.Context, rung func() bool) context.Context {
	return context.WithValue(ctx, giveWayKey{}, rung)
}

// GivesWay is whether the reads under ctx are the clock's and the doorbell has
// rung since: what has begun is finished, and no more is started.
func GivesWay(ctx context.Context) bool {
	rung, _ := ctx.Value(giveWayKey{}).(func() bool)
	return rung != nil && rung()
}

// read reads kinds and reports them.
func (w *Worker) read(ctx context.Context, q *queue, kinds SweepRead) error {
	if len(kinds.Kinds) == 0 {
		return nil
	}
	inventory, err := w.Providers.Inventory(ctx, kinds)
	if err != nil {
		return err
	}
	q.settle(inventory, func(inventory Inventory) { w.post("inventory", w.Bridge.Inventory(ctx, w.ID, inventory)) })
	return nil
}

// connections probes every connection, but the carried, and tells HQ.
func (w *Worker) connections(ctx context.Context, carry []string) {
	connections, err := w.Providers.Connections(ctx, carry)
	if err != nil {
		w.logger().Warn("connections sweep skipped", slog.Any("error", err))
		return
	}
	w.post("connections", w.Bridge.Connections(ctx, w.ID, connections))
}

func (w *Worker) analyticsWindows(ctx context.Context, sites []AnalyticsSiteIdentity) []AnalyticsWindow {
	if len(sites) == 0 {
		return []AnalyticsWindow{}
	}
	plan, err := w.Bridge.AnalyticsPlan(ctx, sites)
	if err != nil {
		w.logger().Warn("analytics plan unavailable", slog.Any("error", err))
		return []AnalyticsWindow{}
	}
	return plan.Windows
}
