package secrets

import (
	"context"
	"crypto/rand"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"

	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"github.com/joeseverino/severino-hq/controller/secrets/install"
	"github.com/joeseverino/severino-hq/controller/secrets/project"
)

// Web is what reads what a render writes as it starts, and so starts again to
// load a change: the web container its application environment, and the
// inbound-events listener the connections document.
type Web interface {
	// Installed reports whether the container exists on this host.
	Installed(ctx context.Context) bool
	// Try starts the installed release on the environment at path for its
	// settings and system checks alone, and is nil where none is installed.
	Try(ctx context.Context, path string) error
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
// run their containers. Release names the image installed, and Runs registers
// the container a trial makes, so no pass reports it as one nobody started.
type UnitWeb struct{ Unit, Listener, Release, Runs string }

var errWillNotStart = fmt.Errorf("%w: HQ can't start with its new settings, so it kept the old ones; fix the last one you changed", project.ErrContent)

// Try runs what every start of HQ checks first, with no network and no volume
// of HQ's. What it prints may quote a value, so none of it is kept.
func (u UnitWeb) Try(ctx context.Context, path string) error {
	image, err := os.ReadFile(u.Release)
	if errors.Is(err, fs.ErrNotExist) {
		return nil
	}
	nonce := rand.Text()
	run := filepath.Join(u.Runs, nonce)
	if err := errors.Join(err, os.WriteFile(run, nil, 0o600)); err != nil {
		return err
	}
	defer os.Remove(run)
	ctx, cancel := context.WithTimeout(ctx, 45*time.Second)
	defer cancel()
	err = hostcore.Command(ctx, "docker", "run", "--rm", "--pull", "never", "--name", "severino-hq-trial-"+nonce, "--label", hostcore.RunLabel+"="+nonce,
		"--network", "none", "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true", "--read-only", "--tmpfs", "/tmp",
		"--memory", "512m", "--pids-limit", "512", "--log-driver", "none", "--no-healthcheck",
		"--mount", "type=bind,source="+path+",target=/run/environment,readonly", "--env", "SEVERINO_APP_ENV_PATH=/run/environment",
		// Stand-ins for what hq-host gives a web, never the environment's to set.
		"--env", "DJANGO_SECRET_KEY=trial", "--env", "SEVERINO_CLIENT_KEY=file",
		// Django's checks open a database, so they get an empty one of their own.
		"--env", "SEVERINO_DATABASE_PATH=/tmp/trial.sqlite3",
		strings.TrimSpace(string(image)), "python", "manage.py", "check").Run()
	// Docker's own failures are 125 and up.
	if exit, ok := errors.AsType[*exec.ExitError](err); ok && exit.ExitCode() == 1 {
		return errWillNotStart
	}
	if err != nil {
		return install.Refuse("HQ's new settings couldn't be tested, so it kept the old ones: ", err.Error())
	}
	return nil
}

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

func runs(state string) bool { return state == "activating" || state == "active" }

// Restart is one systemctl call, which waits until HQ answers its health
// check, while systemd holds HQ's port and a request that comes waits. One
// still starting may have read the environment before, so it starts again.
func (u UnitWeb) Restart(ctx context.Context) error {
	return hostcore.Command(ctx, "systemctl", "restart", u.Unit).Run()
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
