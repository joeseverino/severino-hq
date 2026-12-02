package runtime

import (
	"context"
	"log/slog"
	"slices"
)

func (w *Worker) sweep(ctx context.Context, q *queue) error {
	verdict, err := w.Bridge.SweepDue(ctx, w.ID)
	if err != nil {
		w.logger().Warn("sweep policy unavailable", slog.Any("error", err))
		verdict.Carry, verdict.OnlyKinds = nil, nil
		verdict.Steps = []SweepStep{SweepStepConnections, SweepStepAnalytics}
	} else if !verdict.Due {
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
	var told []ForcedRead
	if len(verdict.OnlyKinds) != 0 {
		told = verdict.Forced
	}
	inventory, err := w.Providers.Inventory(ctx, verdict.OnlyKinds, verdict.CarryKinds, told)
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
		w.logger().Warn("analytics sweep skipped", slog.String("phase", "analytics"), slog.Any("error", err))
		return nil
	}
	w.post("analytics", w.Bridge.Analytics(ctx, w.ID, readings))
	return nil
}

// Told is what of kind a pass told forced was asked for, as its provider
// names each (a repository), or nil for all of it: a pass due on its own
// clock, or one a read of the whole kind forces.
func Told(forced []ForcedRead, kind ResourceKind) []string {
	var told []string
	for _, read := range forced {
		if read.Kinds != nil && !slices.Contains(read.Kinds, kind) {
			continue
		}
		if read.Subject == "" {
			return nil
		}
		told = append(told, read.Subject)
	}
	return told
}

// connections probes every connection, but the carried, and tells HQ.
func (w *Worker) connections(ctx context.Context, carry []string) {
	connections, err := w.Providers.Connections(ctx, carry)
	if err != nil {
		w.logger().Warn("connections sweep skipped", slog.Any("error", err))
		return
	}
	if connections == nil {
		connections = []ConnectionRecord{}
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
