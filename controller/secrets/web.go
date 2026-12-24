package secrets

import (
	"context"

	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
)

// Web is the web container: the one consumer that has to be replaced to load
// a changed application environment.
type Web interface {
	// Installed reports whether the container exists on this host.
	Installed(ctx context.Context) bool
	// Restart returns once HQ is healthy on the environment rendered now, or
	// an error where it is not.
	Restart(ctx context.Context) error
}

// UnitWeb drives HQ through its unit, which is the only thing that runs the
// container.
type UnitWeb struct{ Unit string }

// Installed is whether HQ is running or starting, so may have read an
// environment this run replaces. A unit that is neither reads the file when
// it next starts.
func (u UnitWeb) Installed(ctx context.Context) bool {
	state := u.state(ctx)
	return state == "activating" || serves(state)
}

func (u UnitWeb) state(ctx context.Context) string {
	out, _ := hostcore.Command(ctx, "systemctl", "show", "--property", "ActiveState", "--value", u.Unit).Said()
	return out
}

func serves(state string) bool { return state == "active" || state == "reloading" }

// Restart is one systemctl call, which waits until HQ answers its health
// check. An HQ that serves goes on until another does on the new environment
// (hq-host hand-over), and is kept where none will. One still starting may
// have read the environment before, so it starts again.
func (u UnitWeb) Restart(ctx context.Context) error {
	how := "restart"
	if serves(u.state(ctx)) {
		how = "reload"
	}
	return hostcore.Command(ctx, "systemctl", how, u.Unit).Run()
}
