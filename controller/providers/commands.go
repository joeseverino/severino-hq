package providers

import (
	"cmp"
	"context"
	"errors"
	"fmt"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"io/fs"
	"log/slog"
	"os/exec"
	"path/filepath"
	"strconv"
	"sync"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// Exec runs one local process. A start failure is err; a non-zero exit is exit.
type Exec func(ctx context.Context, argv []string, stdin []byte, env []string) (stdout, stderr []byte, exit int, err error)

// RemoteOperation makes one forced operation on the host of the SSH
// connection ref, with payload on its standard input, and answers as Exec
// does: a failure to reach the remote command is err or exit 255, and the
// command's own failure is its exit.
type RemoteOperation func(ctx context.Context, ref, operation string, payload []byte) (stdout, stderr []byte, exit int, err error)

// Commands runs local tools and SSH operations for one pass. A failure is
// recorded as a step HQ can see, with the last line the tool wrote to stderr;
// nothing else it prints reaches a result.
// Exec and Remote replace the process runner and the SSH client, each nil for
// the real one.
type Commands struct {
	Env      runtime.Environment
	Supplied runtime.Connections
	Exec     Exec
	Remote   RemoteOperation
	Log      *slog.Logger

	mu       sync.Mutex
	failures []runtime.StepFailure
}

// CommandOutputLimit bounds what one local tool or SSH call may print, per
// stream. More is a failed step, not a controller run out of memory.
const CommandOutputLimit = 16 << 20

// errOutputLimit is a child that printed more than CommandOutputLimit.
var errOutputLimit = errors.New("output over limit")

func execProcess(ctx context.Context, argv []string, stdin []byte, env []string) ([]byte, []byte, int, error) {
	ctx, cancel := context.WithTimeout(ctx, runtime.CommandTimeout)
	defer cancel()
	cmd := hostcore.Feed(hostcore.Process(ctx, env, argv[0], argv[1:]...), stdin)
	stdout, stderr := runtime.BoundedBuffer{Limit: CommandOutputLimit}, runtime.BoundedBuffer{Limit: CommandOutputLimit}
	cmd.Stdout, cmd.Stderr = &stdout, &stderr
	err := cmd.Run()
	if ctx.Err() != nil {
		return nil, nil, 0, context.DeadlineExceeded
	}
	if stdout.Overflow || stderr.Overflow {
		return nil, nil, 0, errOutputLimit
	}
	if exited, ok := errors.AsType[*exec.ExitError](err); ok {
		return stdout.Bytes(), stderr.Bytes(), exited.ExitCode(), nil
	}
	return stdout.Bytes(), stderr.Bytes(), 0, err
}

func (c *Commands) logger() *slog.Logger {
	return cmp.Or(c.Log, slog.Default())
}

// StepFailures is what this pass could not finish, in the order it failed.
func (c *Commands) StepFailures() []runtime.StepFailure {
	c.mu.Lock()
	defer c.mu.Unlock()
	return append([]runtime.StepFailure{}, c.failures...)
}

func (c *Commands) record(step, subject, reason string) {
	c.mu.Lock()
	c.failures = append(c.failures, runtime.StepFailure{Step: step, Subject: subject, Reason: reason})
	c.mu.Unlock()
}

// environment is what a child gets: the allowlisted variables plus this call's
// overrides. Connection credentials are never inherited.
func (c *Commands) environment(overrides map[string]string) []string {
	return c.Env.ChildEnvironment(overrides)
}

// startFailure names why a process did not run to an exit code, never with
// its argv or output.
func startFailure(err error) string {
	switch {
	case errors.Is(err, context.DeadlineExceeded):
		return "timed out"
	case errors.Is(err, exec.ErrNotFound), errors.Is(err, fs.ErrNotExist):
		return "not found"
	case errors.Is(err, fs.ErrPermission):
		return "permission denied"
	}
	return "could not start"
}

// Run runs a local command. step names what failed; env is added for this one
// call. A secret it holds is a learned one (runtime.Need), so the logger
// strikes it from the stderr line a failure logs.
func (c *Commands) Run(ctx context.Context, argv []string, input []byte, step, subject string, env map[string]string) ([]byte, error) {
	run := c.Exec
	if run == nil {
		run = execProcess
	}
	stdout, stderr, exit, err := run(ctx, argv, input, c.environment(env))
	return c.result(step, subject, stdout, stderr, exit, err)
}

// result is a call's output, or the failure Run and SSH both record: a start
// failure by its kind, a non-zero exit by its code and the last line the tool
// wrote to stderr, with every learned secret struck (runtime.LastLine).
func (c *Commands) result(step, subject string, stdout, stderr []byte, exit int, err error) ([]byte, error) {
	if errors.Is(err, errOutputLimit) {
		c.logger().Warn(fmt.Sprintf("controller step failed: %s (output over limit)", step),
			slog.String("event", "controller.step.failed"), slog.String("step", step))
		c.record(step, subject, "output over limit")
		return nil, &ProviderError{Message: step + ": output over limit"}
	}
	if err != nil {
		kind := startFailure(err)
		c.logger().Warn(fmt.Sprintf("controller step failed: %s (%s)", step, kind),
			slog.String("event", "controller.step.failed"), slog.String("step", step), slog.String("exception", kind))
		c.record(step, subject, kind)
		return nil, &ProviderError{Message: step + ": " + kind}
	}
	if exit != 0 {
		reason := "exit " + strconv.Itoa(exit)
		if said := runtime.LastLine(string(stderr)); said != "" {
			reason += ": " + said
		}
		c.logger().Warn("controller step failed: "+step+" ("+reason+")",
			slog.String("event", "controller.step.failed"), slog.String("step", step), slog.Int("exit_code", exit))
		c.record(step, subject, reason)
		return nil, &ProviderError{Message: step + ": " + reason}
	}
	return stdout, nil
}

// ErrNoShell is a reader whose kind HQ does not declare to log in (and so asks
// for whenever a page opens) asking for a shell; a host counts its logins.
var ErrNoShell = runtime.Words("its kind is not declared to log in to a machine")

type shellRefusedKey struct{}

// SSH runs one forced operation on a connection's host, with host keys pinned
// and nothing read from an SSH config. The remote side receives operation as
// the command, which a forced command reads as SSH_ORIGINAL_COMMAND, and
// payload on its standard input.
func (c *Commands) SSH(ctx context.Context, ref, operation string, payload []byte) ([]byte, error) {
	if kind, refused := ctx.Value(shellRefusedKey{}).(string); refused {
		return nil, &ProviderError{Message: kind, Err: ErrNoShell}
	}
	target, err := c.Supplied.SSH(ref)
	if err != nil {
		return nil, err
	}
	dir := c.Env.SSHDir
	if dir == "" {
		return nil, &ProviderError{Err: runtime.ErrSettingMissing}
	}
	remote := c.Remote
	if remote == nil {
		call := sshCall{
			target:         target,
			identity:       filepath.Join(dir, ref),
			knownHosts:     filepath.Join(dir, "known_hosts"),
			connectTimeout: runtime.SSHConnectTimeout,
		}
		remote = func(ctx context.Context, _, operation string, payload []byte) ([]byte, []byte, int, error) {
			return call.run(ctx, operation, payload)
		}
	}
	stdout, stderr, exit, err := remote(ctx, ref, operation, payload)
	return c.result("SSH "+operation+" for "+ref, ref, stdout, stderr, exit, err)
}
