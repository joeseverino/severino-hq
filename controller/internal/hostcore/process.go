package hostcore

import (
	"bytes"
	"context"
	"errors"
	"os"
	"os/exec"
	"strings"
	"syscall"
	"time"
)

// ProcessWaitDelay bounds how long a killed child's pipes are waited on, so a
// grandchild holding them open cannot outlive the deadline.
const ProcessWaitDelay = 5 * time.Second

// RootPath is where root's own programs are, the PATH a command run for root
// gets whatever its caller's was.
const RootPath = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

// RootEnvironment is root's own environment, never a caller's: a docker CLI
// run with a caller's $HOME or $DOCKER_CONFIG would load that caller's
// plugins and credential helpers as root.
func RootEnvironment() []string {
	return []string{"LC_ALL=C", "PATH=" + RootPath, "HOME=/root"}
}

// Process is the one way the controller's binaries start a program: fixed
// arguments, a bounded wait for its pipes, and env as its whole environment.
// An exec.Cmd whose Env is nil inherits every variable of this process, so
// an empty or nil env here gives the program none.
func Process(ctx context.Context, env []string, name string, args ...string) *exec.Cmd {
	command := exec.CommandContext(ctx, name, args...)
	command.WaitDelay = ProcessWaitDelay
	command.Env = append([]string{}, env...)
	return command
}

// Feed hands a program input on its standard input, and leaves a program
// with none reading the null device, as os/exec gives a nil Stdin. An empty
// pipe is not the same: a tool that reads a piped stdin as its request, as
// `op item edit` reads a JSON template, refuses an empty one.
func Feed(command *exec.Cmd, input []byte) *exec.Cmd {
	if len(input) > 0 {
		command.Stdin = bytes.NewReader(input)
	}
	return command
}

// Cmd is a program to run, or what Stand does in this process in its place:
// how a test answers a command without starting one, as k8s.io/utils/exec's
// fake does.
type Cmd struct {
	*exec.Cmd
	Stand func(*exec.Cmd) error
}

// Run runs the program to its end.
func (c *Cmd) Run() error {
	if c.Stand != nil {
		return c.Stand(c.Cmd)
	}
	return c.Cmd.Run()
}

// Exec replaces this process with the program, and answers only when it could
// not be started.
func (c *Cmd) Exec() error {
	if c.Stand != nil {
		return c.Stand(c.Cmd)
	}
	return syscall.Exec(c.Path, c.Args, c.Env)
}

// Output is what the program writes to its standard output.
func (c *Cmd) Output() ([]byte, error) {
	if c.Stand == nil {
		return c.Cmd.Output()
	}
	var out bytes.Buffer
	c.Stdout = &out
	err := c.Run()
	return out.Bytes(), err
}

// Said is what the program writes to its standard output, trimmed. The error of
// one that failed reads as what it wrote to its standard error, where it wrote
// anything.
func (c *Cmd) Said() (string, error) {
	out, err := c.Output()
	if exited, ok := errors.AsType[*exec.ExitError](err); ok {
		if said := strings.TrimSpace(string(exited.Stderr)); said != "" {
			err = &failure{err, said}
		}
	}
	return strings.TrimSpace(string(out)), err
}

// failure is a program's failure in its own words.
type failure struct {
	error
	said string
}

func (f *failure) Error() string { return f.said }

func (f *failure) Unwrap() error { return f.error }

// CombinedOutput is what the program writes to either output.
func (c *Cmd) CombinedOutput() ([]byte, error) {
	var out bytes.Buffer
	c.Stdout, c.Stderr = &out, &out
	err := c.Run()
	return out.Bytes(), err
}

// Command runs a program with fixed arguments and an environment that holds
// nothing of this process's but where to find programs and docker.
func Command(ctx context.Context, name string, args ...string) *Cmd {
	env := []string{}
	for _, variable := range []string{"PATH", "HOME", "DOCKER_HOST", "DOCKER_CONFIG"} {
		if value, ok := os.LookupEnv(variable); ok {
			env = append(env, variable+"="+value)
		}
	}
	return &Cmd{Cmd: Process(ctx, env, name, args...)}
}

// Docker is a docker command, as Command runs one.
func Docker(ctx context.Context, args ...string) *Cmd {
	return Command(ctx, "docker", args...)
}

// Health is a container's health status as docker inspects it, or empty when
// docker does not answer. docker builds the command, which a test replaces.
func Health(ctx context.Context, docker func(context.Context, ...string) *Cmd, container string) string {
	health, _ := docker(ctx, "inspect", "--format", "{{.State.Health.Status}}", container).Said()
	return health
}
