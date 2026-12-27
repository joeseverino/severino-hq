package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/internal/secret"
)

// A pass whose bridge refuses it with a connection's secret in the refusal,
// prints and logs none of it: the binary learns the secret from
// the connections document it is handed.
func TestASecretInARefusalNeverLeavesTheBinary(t *testing.T) {
	binary, bridge := setUp(t)
	const sentinel = "sentinel-binary-token-0123"
	document, err := connections.Document{SchemaVersion: connections.SchemaVersion, Connections: []connections.Connection{{
		Ref: "example", Provider: "example", Store: connections.Store{Vault: "example-vault", Item: "example-item"},
		ServiceAccount: &connections.ServiceAccount{APIToken: secret.New(sentinel)},
	}}}.Encode()
	if err != nil {
		t.Fatal(err)
	}
	held := filepath.Join(t.TempDir(), "connections.json")
	if err := os.WriteFile(held, document, 0o600); err != nil {
		t.Fatal(err)
	}
	bridge.refusal = "token " + sentinel + " refused"
	got := runBinary(t, binary, bridge, "", []string{"HQ_CONTROLLER_CONNECTIONS=" + held}, "--apply")
	if got.code == 0 || !strings.Contains(got.stdout, "bridge failed") {
		t.Fatalf("exit %d, the refusal was not reported: %s", got.code, got.stdout)
	}
	if strings.Contains(got.stdout+got.stderr, sentinel) {
		t.Errorf("the sentinel is printed: %s\nor logged: %s", got.stdout, got.stderr)
	}
}
