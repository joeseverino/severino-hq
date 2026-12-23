// Package hosttest answers, inside the test's own process, every program the
// host's binaries run: docker, systemctl, nft and the rest.
package hosttest

import (
	"context"
	"io"
	"os"
	"os/exec"
	"slices"
	"strconv"
	"strings"
	"sync"

	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
)

// Call is one program as it is run: Line is its command line, Ctx what ends
// it, and the command holds its arguments, its input and where its output
// goes.
type Call struct {
	*exec.Cmd
	Ctx  context.Context
	Line string
}

// Is is whether the call's line starts with any of prefixes.
func (c Call) Is(prefixes ...string) bool {
	return slices.ContainsFunc(prefixes, func(prefix string) bool { return strings.HasPrefix(c.Line, prefix) })
}

// Says is a program that prints out and exits 0.
func (c Call) Says(out string) error { return c.Exits(0, out, "") }

// Fails is a program that writes said to its standard error and exits 1.
func (c Call) Fails(said string) error { return c.Exits(1, "", said) }

// Exits is a program that prints out, writes said to its standard error and
// ends with code, as os/exec tells its caller.
func (c Call) Exits(code int, out, said string) error {
	if c.Stdout != nil {
		_, _ = io.WriteString(c.Stdout, out)
	}
	if c.Stderr != nil {
		_, _ = io.WriteString(c.Stderr, said)
	}
	if code == 0 {
		return nil
	}
	return exited(code, said)
}

// Hangs is a program that runs until it is killed.
func (c Call) Hangs() error {
	<-c.Ctx.Done()
	return exited(1, "")
}

// Runs is the real program, where what it does is what is tested.
func (c Call) Runs() error {
	program := hostcore.Command(c.Ctx, c.Args[0], c.Args[1:]...)
	program.Stdin, program.Stdout, program.Stderr = c.Stdin, c.Stdout, c.Stderr
	return program.Run()
}

// Given is what the program reads on its standard input.
func (c Call) Given() string {
	if c.Stdin == nil {
		return ""
	}
	given, _ := io.ReadAll(c.Stdin)
	return string(given)
}

var states sync.Map

// exited is os/exec's error for a program that exited with code. Only a real
// process has a status, so one is started for each code, once.
func exited(code int, said string) error {
	state, held := states.Load(code)
	if !held {
		ended := hostcore.Process(context.Background(), nil, "/bin/sh", "-c", "exit "+strconv.Itoa(code))
		_ = ended.Run()
		state, _ = states.LoadOrStore(code, ended.ProcessState)
	}
	return &exec.ExitError{ProcessState: state.(*os.ProcessState), Stderr: []byte(said)}
}

// Programs is every program of one host. Each call is kept in the order it
// was run, then answered.
type Programs struct {
	// Answer is what the host does when a program is run.
	Answer func(Call) error
	mu     sync.Mutex
	calls  [][]string
}

// Command is what a machine under test runs its programs with.
func (p *Programs) Command(ctx context.Context, name string, args ...string) *hostcore.Cmd {
	argv := append([]string{name}, args...)
	return &hostcore.Cmd{Cmd: &exec.Cmd{Path: name, Args: argv}, Stand: func(command *exec.Cmd) error {
		p.mu.Lock()
		p.calls = append(p.calls, argv)
		p.mu.Unlock()
		if ctx.Err() != nil {
			return ctx.Err()
		}
		return p.Answer(Call{Cmd: command, Ctx: ctx, Line: strings.Join(argv, " ")})
	}}
}

// Docker is Command for docker alone.
func (p *Programs) Docker(ctx context.Context, args ...string) *hostcore.Cmd {
	return p.Command(ctx, "docker", args...)
}

// Over has over answer each call first, and what answered before it only
// those over does not hold.
func (p *Programs) Over(over func(Call) (held bool, err error)) {
	under := p.Answer
	p.Answer = func(c Call) error {
		if held, err := over(c); held {
			return err
		}
		return under(c)
	}
}

// Calls is every program run, as its arguments.
func (p *Programs) Calls() [][]string {
	p.mu.Lock()
	defer p.mu.Unlock()
	return slices.Clone(p.calls)
}

// Forget drops the calls kept so far.
func (p *Programs) Forget() { p.calls = nil }

// Lines is every program run, as its command line.
func (p *Programs) Lines() []string {
	var lines []string
	for _, call := range p.Calls() {
		lines = append(lines, strings.Join(call, " "))
	}
	return lines
}
