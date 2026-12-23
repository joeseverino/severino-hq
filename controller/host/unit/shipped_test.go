package unit

import (
	"context"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/host"
	"github.com/joeseverino/severino-hq/controller/host/hosttest"
)

// release is a machine whose installed release ships a timer and a service,
// beside the container estate, acting through a fake that records each call.
func release(t *testing.T) (*Runner, *hosttest.Programs) {
	m := estate(t)
	m.units["example-job.timer"], m.units["example-job.service"] = show("example-job.timer"), show("example-job.service")
	m.Answer = func(hosttest.Call) error { return nil }
	runner := &Runner{
		EUID: 0, Units: m,
		Command: m.Command,
		Shipped: func() ([]string, error) {
			return []string{"example-job.service", "example-job.service.d/limits.conf", "example-job.timer"}, nil
		},
		DeployLock: filepath.Join(t.TempDir(), "deploy.lock"),
	}
	return runner, &m.Programs
}

func TestEachShippedVerbActsOnAUnitTheReleaseShips(t *testing.T) {
	// A start or restart is queued without waiting.
	for line, ran := range map[string]string{
		"start example-job.timer":          "systemctl start --no-block -- example-job.timer",
		"restart example-job.service":      "systemctl restart --no-block -- example-job.service",
		"reset-failed example-job.service": "systemctl reset-failed -- example-job.service",
		"enable example-job.timer":         "systemctl enable -- example-job.timer",
	} {
		runner, calls := release(t)
		if result := runner.Run(context.Background(), line); result.Outcome != Done {
			t.Fatalf("%q: %+v", line, result)
		}
		if calls.Lines()[len(calls.Lines())-1] != ran {
			t.Errorf("%q ran %v", line, calls.Lines())
		}
		if slices.ContainsFunc(calls.Lines(), func(call string) bool { return strings.HasPrefix(call, "docker") }) {
			t.Errorf("%q read docker: %v", line, calls.Lines())
		}
	}
}

func TestOnlyAUnitTheReleaseShipsTakesTheSecondGrammar(t *testing.T) {
	for _, line := range []string{
		// Not shipped: the container grammar, which takes neither.
		"enable ssh.service",
		"reset-failed hermes.service",
		"start other.timer",
		// Shipped, but a drop-in or a template is no unit to ask for.
		"enable example-job.service.d/limits.conf",
		"start example-job@.service",
		// Shipped, but a verb the second grammar does not take.
		"stop example-job.timer",
	} {
		runner, calls := release(t)
		result := runner.Run(context.Background(), line)
		if result.Outcome != Refused || slices.ContainsFunc(calls.Lines(), func(call string) bool {
			return strings.HasPrefix(call, "systemctl ")
		}) {
			t.Errorf("%q: %+v, calls %v", line, result, calls.Lines())
		}
	}
}

func TestAShippedUnitIsRefusedWhileADeployHoldsTheRelease(t *testing.T) {
	runner, calls := release(t)
	release, err := host.Lock{Path: runner.DeployLock}.Exclusive(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	defer release()
	result := runner.Run(context.Background(), "start example-job.timer")
	if result.Outcome != Refused || !strings.Contains(result.Reason, "deploy") || len(calls.Lines()) != 0 {
		t.Fatalf("%+v, calls %v", result, calls.Lines())
	}
}
