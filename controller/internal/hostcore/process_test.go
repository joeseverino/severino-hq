package hostcore

import (
	"context"
	"errors"
	"os/exec"
	"slices"
	"strings"
	"testing"
)

func TestAProgramGetsOnlyTheEnvironmentItIsHanded(t *testing.T) {
	t.Setenv("HQ_EXAMPLE_SECRET", "inherited")
	env, err := exec.LookPath("env")
	if err != nil {
		t.Skip("no env program")
	}
	for name, given := range map[string][]string{"nil": nil, "empty": {}, "one": {"LC_ALL=C"}} {
		t.Run(name, func(t *testing.T) {
			out, err := Process(context.Background(), given, env).Output()
			if err != nil {
				t.Fatal(err)
			}
			got := strings.Fields(string(out))
			if !slices.Equal(got, given) {
				t.Errorf("the program saw %v, was handed %v", got, given)
			}
		})
	}
}

func TestAProcessEnvironmentIsItsOwnCopy(t *testing.T) {
	shared := []string{"LC_ALL=C"}
	first := Process(context.Background(), shared, "true")
	first.Env[0] = "LC_ALL=example"
	if shared[0] != "LC_ALL=C" || Process(context.Background(), shared, "true").Env[0] != "LC_ALL=C" {
		t.Error("one command's environment changed another's")
	}
}

// A program given no input reads the null device, never an empty pipe: a
// tool that reads a piped stdin as its request (`op item edit` reads a JSON
// item template) refuses an empty one.
func TestAProgramGivenNoInputReadsTheNullDevice(t *testing.T) {
	out, err := Feed(Process(t.Context(), nil, "/bin/sh", "-c", `[ ! -p /dev/stdin ] || echo "stdin is a pipe"`), nil).Output()
	if err != nil || len(out) != 0 {
		t.Fatalf("%v: %s", err, out)
	}
}

// Every program HQ starts is made by Process, whose bound on a command's pipes
// is kept here and shortened: with none the read waits for the orphan to end.
func TestACommandReturnsPastAnOrphanHoldingItsPipe(t *testing.T) {
	command := Command(t.Context(), "/bin/sh", "-c", "sleep 2 & echo said")
	command.WaitDelay /= 500
	if out, err := command.Output(); !errors.Is(err, exec.ErrWaitDelay) || string(out) != "said\n" {
		t.Errorf("the command ended %q, %v, not by the bound on its pipes", out, err)
	}
}
