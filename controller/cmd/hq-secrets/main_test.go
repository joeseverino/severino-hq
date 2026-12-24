package main

import (
	"bytes"
	"context"
	"errors"
	"github.com/joeseverino/severino-hq/controller/secrets"
	"strings"
	"testing"
)

const sentinel = "sentinel.token.in-the-environment"

func environment(values map[string]string) func(string) string {
	return func(name string) string { return values[name] }
}

func complete() map[string]string {
	return map[string]string{
		"SEVERINO_SECRETS_VAULT": "Example Vault", "SEVERINO_ENV_ITEM": "example env",
		"SEVERINO_CONNECT_CREDENTIAL": "op_connect_example", "OP_CONNECT_HOST": "http://127.0.0.1:880",
		"CREDENTIALS_DIRECTORY": "/run/credentials/example",
	}
}

func TestConfigurationRefusals(t *testing.T) {
	cases := map[string]struct {
		change func(map[string]string)
		euid   int
		args   []string
		want   string
	}{
		"a Connect token in the env":  {func(e map[string]string) { e["OP_CONNECT_TOKEN"] = sentinel }, 0, nil, "Remove OP_CONNECT_TOKEN"},
		"a service token in the env":  {func(e map[string]string) { e["OP_SERVICE_ACCOUNT_TOKEN"] = sentinel }, 0, nil, "Remove OP_SERVICE_ACCOUNT_TOKEN"},
		"not root":                    {func(map[string]string) {}, 10001, nil, "must run as root"},
		"no vault":                    {func(e map[string]string) { delete(e, "SEVERINO_SECRETS_VAULT") }, 0, nil, "SEVERINO_SECRETS_VAULT is required"},
		"no environment item":         {func(e map[string]string) { delete(e, "SEVERINO_ENV_ITEM") }, 0, nil, "SEVERINO_ENV_ITEM is required"},
		"no credential name":          {func(e map[string]string) { delete(e, "SEVERINO_CONNECT_CREDENTIAL") }, 0, nil, "SEVERINO_CONNECT_CREDENTIAL is required"},
		"no endpoint":                 {func(e map[string]string) { delete(e, "OP_CONNECT_HOST") }, 0, nil, "IPv4 loopback"},
		"a remote endpoint":           {func(e map[string]string) { e["OP_CONNECT_HOST"] = "https://example.com" }, 0, nil, "IPv4 loopback"},
		"a tailnet endpoint":          {func(e map[string]string) { e["OP_CONNECT_HOST"] = "http://192.0.2.10:8080" }, 0, nil, "IPv4 loopback"},
		"a port any account can bind": {func(e map[string]string) { e["OP_CONNECT_HOST"] = "http://127.0.0.1:8080" }, 0, nil, "only root can listen there"},
		"the first unprivileged port": {func(e map[string]string) { e["OP_CONNECT_HOST"] = "http://127.0.0.1:1024" }, 0, nil, "below 1024"},
		"an argument":                 {func(map[string]string) {}, 0, []string{"render"}, "usage"},
		"an unknown flag":             {func(map[string]string) {}, 0, []string{"-fallback"}, "usage"},
	}
	for name, c := range cases {
		t.Run(name, func(t *testing.T) {
			env := complete()
			c.change(env)
			var stderr bytes.Buffer
			code := run(context.Background(), c.args, environment(env), c.euid, func() (int, error) { return 1024, nil }, &stderr)
			if want := exitCodes["config"]; code != want {
				t.Fatalf("exit %d, wanted %d: %s", code, want, &stderr)
			}
			if !strings.Contains(stderr.String(), c.want) || !strings.Contains(stderr.String(), "event=secrets.render.failed") {
				t.Fatalf("the failure line does not say why: %s", &stderr)
			}
			if strings.Contains(stderr.String(), sentinel) {
				t.Fatalf("the failure line carries the token: %s", &stderr)
			}
		})
	}
}

func TestEveryFailureClassHasItsOwnExitCode(t *testing.T) {
	seen := map[int]secrets.Failure{0: "success"}
	for _, class := range secrets.Failures {
		code, ok := exitCodes[class]
		if !ok || code == 0 {
			t.Fatalf("%s has no exit code", class)
		}
		if other, taken := seen[code]; taken {
			t.Fatalf("%s and %s share exit code %d", class, other, code)
		}
		seen[code] = class
	}
}

// A dry run reads the port floor with no configuration at all, and fails when
// the floor cannot be read, as a render would.
func TestADryRunFailsOnAnUnreadablePortFloor(t *testing.T) {
	var stderr bytes.Buffer
	read := false
	floor := func() (int, error) { read = true; return 0, errors.New("hidden") }
	if code := run(context.Background(), []string{"dry-run"}, environment(nil), 0, floor, &stderr); code == 0 || !read {
		t.Fatalf("a dry run that could not read the port floor exited %d, having read it: %t: %s", code, read, &stderr)
	}
}
