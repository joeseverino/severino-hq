package runtime

import (
	"context"
	"log/slog"
	"slices"
)

// sweep reads what HQ says is due and reports it. Without a verdict it reads
// nothing: HQ would not take the report either, and the reads would spend an
// allowance others share.
func (w *Worker) sweep(ctx context.Context, q *queue) error {
	verdict, err := w.Bridge.SweepDue(ctx, w.ID)
	if err != nil {
		w.logger().Warn("sweep skipped: HQ did not say what is due", slog.Any("error", err))
		return nil
	}
	if !verdict.Due {
		return nil
	}
	ctx, closeSnapshot := w.Providers.BeginSnapshot(ctx)
	defer closeSnapshot()
	q.reads()
	// Each step runs when HQ names it, on its own clock, whatever kinds the
	// pass reads.
	if slices.Contains(verdict.Steps, SweepStepConnections) {
		w.connections(ctx, verdict.Carry)
	}
	inventory, err := w.Providers.Inventory(ctx, verdict.Read)
	if err != nil {
		return err
	}
	q.settle(inventory, func(inventory Inventory) { w.post("inventory", w.Bridge.Inventory(ctx, w.ID, inventory)) })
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
