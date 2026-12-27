package providers

import (
	"bytes"
	"context"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/internal/mask"
	"github.com/joeseverino/severino-hq/controller/internal/secret"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// A child that prints a secret it was handed, by its environment, its input
// or its arguments fails with its last
// line in the controller's log, the error it reports and the step it records,
// and the secret struck from each.
func TestAChildsStderrNeverCarriesItsSecret(t *testing.T) {
	const sentinel = "sentinel-child-token-0123"
	held := runtime.NewConnections(connections.Connection{Ref: "example", Provider: "example", ServiceAccount: &connections.ServiceAccount{APIToken: secret.New(sentinel)}})
	account, err := runtime.Need(held.All()[0].ServiceAccount)
	if err != nil {
		t.Fatal(err)
	}
	var log bytes.Buffer
	commands := &Commands{Supplied: held, Log: mask.Logger(&log), Exec: func(context.Context, []string, []byte, []string) ([]byte, []byte, int, error) {
		return nil, []byte("starting\nerror: token " + sentinel + " refused\n"), 1, nil
	}}
	_, err = commands.Run(t.Context(), []string{"example", account.APIToken.Reveal()}, []byte(account.APIToken.Reveal()), "example step", "", map[string]string{"EXAMPLE_TOKEN": account.APIToken.Reveal()})
	if err == nil {
		t.Fatal("a child that exited 1 did not fail")
	}
	for where, text := range map[string]string{"log": log.String(), "report": runtime.ReportText(err.Error()), "step": commands.StepFailures()[0].Reason} {
		if !strings.Contains(text, "error: token "+mask.Redacted+" refused") {
			t.Errorf("the %s does not carry the child's last line, its secret struck: %s", where, text)
		}
	}
}

func TestCommandOutputPastTheLimitIsAFailedStep(t *testing.T) {
	env, err := runtime.ReadEnvironment([]string{"PATH=/usr/bin:/bin"})
	if err != nil {
		t.Fatal(err)
	}
	commands := &Commands{Env: env}
	_, err = commands.Run(t.Context(), []string{"sh", "-c", "head -c 16777217 /dev/zero"}, nil, "a step", "edge", nil)
	if err == nil || err.Error() != "a step: output over limit" {
		t.Fatalf("%v", err)
	}
	if failures := commands.StepFailures(); len(failures) != 1 || failures[0].Reason != "output over limit" {
		t.Fatalf("%#v", failures)
	}
}
