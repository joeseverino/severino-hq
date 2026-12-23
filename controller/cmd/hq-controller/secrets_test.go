package main

import (
	"encoding/base64"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/internal/secret"
)

// A pass whose bridge refuses it with a connection's secret in the refusal,
// in any form, prints and logs none of it: the binary learns the secret from
// the connections document it is handed.
func TestASecretInARefusalNeverLeavesTheBinary(t *testing.T) {
	binary, bridge := setUp(t)
	sentinel := `sentinel "binary" token/0123+&`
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
	encoded := base64.StdEncoding.EncodeToString([]byte(sentinel))
	quoted := strconv.Quote(sentinel)
	for name, form := range map[string][2]string{
		"plain":        {"token " + sentinel + " refused", sentinel},
		"base64":       {"Basic " + encoded + " refused", encoded[2 : len(encoded)-2]},
		"url-encoded":  {"GET /v1?token=" + url.QueryEscape(sentinel), url.QueryEscape(sentinel)},
		"quote-escape": {"token " + quoted + " refused", quoted[1 : len(quoted)-1]},
	} {
		t.Run(name, func(t *testing.T) {
			bridge.refusal = form[0]
			got := runBinary(t, binary, bridge, "", []string{"HQ_CONTROLLER_CONNECTIONS=" + held}, "--apply")
			if got.code == 0 || !strings.Contains(got.stdout, "bridge failed") {
				t.Fatalf("exit %d, the refusal was not reported: %s", got.code, got.stdout)
			}
			for where, text := range map[string]string{"stdout": got.stdout, "stderr": got.stderr} {
				if strings.Contains(text, form[1]) {
					t.Errorf("%s carries the sentinel: %s", where, text)
				}
			}
		})
	}
}
