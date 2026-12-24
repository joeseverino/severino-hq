package secrets

import (
	"context"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"strings"
)

// Web is the web container: the one consumer that has to be restarted to load
// a changed application environment.
type Web interface {
	// Installed reports whether the container exists on this host.
	Installed(ctx context.Context) bool
	// Restart returns once HQ is healthy, or an error where it is not.
	Restart(ctx context.Context) error
}

// UnitWeb drives HQ through its unit, which is the only thing that runs the
// container.
type UnitWeb struct{ Unit string }

// Installed is whether HQ is running or starting, so may have read an
// environment this run replaces. A unit that is neither reads the file when
// it next starts.
func (u UnitWeb) Installed(ctx context.Context) bool {
	out, err := hostcore.Command(ctx, "systemctl", "show", "--property", "ActiveState", "--value", u.Unit).Output()
	if err != nil {
		return false
	}
	switch strings.TrimSpace(string(out)) {
	case "active", "activating", "reloading":
		return true
	}
	return false
}

// Restart is one systemctl call, which waits for the unit to be ready: it is
// only when HQ answers its health check (hq-host run-web, Type=notify).
func (u UnitWeb) Restart(ctx context.Context) error {
	return hostcore.Command(ctx, "systemctl", "restart", u.Unit).Run()
}
