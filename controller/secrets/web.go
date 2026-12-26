package secrets

import (
	"context"

	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
)

// Web is what reads what a render writes as it starts, and so starts again to
// load a change: the web container its application environment, and the
// inbound-events listener the connections document.
type Web interface {
	// Installed reports whether the container exists on this host.
	Installed(ctx context.Context) bool
	// Restart returns once HQ is healthy on the environment rendered now, or
	// an error where it is not.
	Restart(ctx context.Context) error
	// Relisten queues the listener's restart, where it runs, and does not wait
	// for it.
	Relisten(ctx context.Context) error
}

// ListenerUnit runs the inbound-events listener's container.
const ListenerUnit = "severino-hq-listener.service"

// UnitWeb drives HQ and its listener through their units, the only things that
// run their containers.
type UnitWeb struct{ Unit, Listener string }

// Installed is whether HQ is running or starting, so may have read an
// environment this run replaces. A unit that is neither reads the file when
// it next starts.
func (u UnitWeb) Installed(ctx context.Context) bool {
	return runs(activeState(ctx, u.Unit))
}

func activeState(ctx context.Context, unit string) string {
	out, _ := hostcore.Command(ctx, "systemctl", "show", "--property", "ActiveState", "--value", unit).Said()
	return out
}

func runs(state string) bool { return state == "activating" || serves(state) }

func serves(state string) bool { return state == "active" || state == "reloading" }

// Restart is one systemctl call, which waits until HQ answers its health
// check. An HQ that serves goes on until another does on the new environment
// (hq-host hand-over), and is kept where none will. One still starting may
// have read the environment before, so it starts again.
func (u UnitWeb) Restart(ctx context.Context) error {
	how := "restart"
	if serves(activeState(ctx, u.Unit)) {
		how = "reload"
	}
	return hostcore.Command(ctx, "systemctl", how, u.Unit).Run()
}

// Relisten leaves a stopped listener stopped, since it reads the document when
// it next starts. The listener orders itself after the render, so one that
// waited for it would wait for itself.
func (u UnitWeb) Relisten(ctx context.Context) error {
	if !runs(activeState(ctx, u.Listener)) {
		return nil
	}
	return hostcore.Command(ctx, "systemctl", "restart", "--no-block", u.Listener).Run()
}
