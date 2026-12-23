package runtime

import (
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/internal/secret"
)

var kept = connections.Store{Vault: "example-vault", Item: "example-item"}

func tokenConnection(ref, provider string) connections.Connection {
	return connections.Connection{Ref: ref, Provider: provider, Store: kept, APIToken: &connections.APIToken{APIToken: secret.New("example-token"), URL: "https://api.example.com"}}
}

func transport(ref string) connections.Connection {
	return connections.Connection{Ref: ref, Provider: "ssh", Store: kept, SSHTransport: &connections.SSHTransport{
		Host: "host.example", User: "reader", Port: "22", HostKey: "ssh-ed25519 example", Identity: "example identity"}}
}

// A provider is handed the one connection that is its own, by name or as the
// only one: never another vendor's, one of two, one two items share, or one
// that lacks a setting. A refusal does not name the provider asked for.
func TestAProviderIsHandedItsOwnConnectionOrNone(t *testing.T) {
	blank := tokenConnection("blank", "npm")
	blank.APIToken.APIToken = secret.New("   ")
	held := NewConnections(tokenConnection("a", "adguard"), tokenConnection("b", "adguard"), tokenConnection("dns", "cloudflare_api"),
		tokenConnection("shared", "portainer"), tokenConnection("shared", "portainer"), blank)
	for _, tc := range []struct {
		provider ConnectionProvider
		ref      string
		want     error
		found    string
	}{
		{"adguard", "", ErrAmbiguousConnection, ""},
		{"adguard", "b", nil, "b"},
		{"adguard", "absent", ErrNoSuchConnection, ""},
		{"adguard", "dns", ErrForeignConnection, ""},
		{"cloudflare_api", "", nil, "dns"},
		{"portainer", "shared", ErrNoSuchConnection, ""},
		{"npm", "blank", ErrSettingMissing, ""},
		{"private_provider", "", ErrSettingMissing, ""},
	} {
		connection, err := held.For(tc.provider, tc.ref)
		if !errors.Is(err, tc.want) || err == nil && connection.Ref != tc.found || err != nil && strings.Contains(err.Error(), "private_provider") {
			t.Errorf("%s %q: %s %v", tc.provider, tc.ref, connection.Ref, err)
		}
	}
	// One that arrived in another shape lacks every setting of this one.
	connection, _ := held.For("cloudflare_api", "dns")
	if _, err := Need(connection.Login); !errors.Is(err, ErrSettingMissing) {
		t.Errorf("a token was read as a login: %v", err)
	}
}

func TestSSHRejectsDestinationOptionsAndMalformedPorts(t *testing.T) {
	for field, values := range map[string][]string{
		"host": {"-oProxyCommand=x", "host other", "user@host", ""},
		"user": {"-oProxyCommand=x", "root@host", "root user", ""},
		"port": {"0", "65536", "x", "-22", ""},
	} {
		for _, value := range values {
			connection := transport("example")
			switch field {
			case "host":
				connection.SSHTransport.Host = value
			case "user":
				connection.SSHTransport.User = value
			case "port":
				connection.SSHTransport.Port = value
			}
			if _, err := NewConnections(connection).SSH("example"); err == nil || !errors.As(err, new(*ProviderError)) {
				t.Errorf("accepted %s=%q: %v", field, value, err)
			}
		}
	}
	held := NewConnections(transport("example"), tokenConnection("api", "example"))
	if target, err := held.SSH("example"); err != nil || target.Host != "host.example" || target.Port != 22 || target.User != "reader" {
		t.Fatalf("%+v %v", target, err)
	}
	if _, err := held.SSH("api"); !errors.Is(err, ErrNoSuchConnection) {
		t.Fatalf("a connection that is no transport gave an SSH target: %v", err)
	}
	if !slices.Equal(held.SSHRefs(), []string{"example"}) {
		t.Fatalf("ssh refs: %v", held.SSHRefs())
	}
}

// The automation worker's transport is never one the controller dials: its
// account takes a shell, where every reader speaks to the forced command, so
// a sweep that tried it would fail on every pass.
func TestTheAutomationWorkersTransportIsNotTheControllers(t *testing.T) {
	worker, plain := transport("example-machine"), transport("plain")
	worker.SSHTransport.Role = "runner"
	held := NewConnections(worker, plain)
	if !slices.Equal(held.SSHRefs(), []string{"plain"}) || len(held.RoleRefs("runner")) != 0 {
		t.Fatalf("the controller dials %v", held.SSHRefs())
	}
}

// The settings of a shape no provider owns come from the one connection that
// arrived in it.
func TestOnlyFindsTheOneConnectionOfAShape(t *testing.T) {
	account := func(ref string) connections.Connection {
		return connections.Connection{Ref: ref, Provider: "acme", Store: kept, ACME: &connections.ACME{DirectoryURL: "https://acme.example.com/directory", Email: "ops@example.com"}}
	}
	pick := func(c connections.Connection) *connections.ACME { return c.ACME }
	if _, err := Only(NewConnections(tokenConnection("example", "example")), pick); !errors.Is(err, ErrSettingMissing) {
		t.Fatalf("no account: %v", err)
	}
	if settings, err := Only(NewConnections(account("acme"), tokenConnection("example", "example")), pick); err != nil || settings.Email != "ops@example.com" {
		t.Fatalf("one account: %v", err)
	}
	if _, err := Only(NewConnections(account("acme"), account("other")), pick); !errors.Is(err, ErrAmbiguousConnection) {
		t.Fatalf("two accounts: %v", err)
	}
}

func writeConnections(t *testing.T, document connections.Document, mode os.FileMode) string {
	t.Helper()
	data, err := document.Encode()
	if err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(t.TempDir(), "connections.json")
	if err := os.WriteFile(path, data, mode); err != nil {
		t.Fatal(err)
	}
	return path
}

func load(entries []string) (Connections, error) {
	env, err := ReadEnvironment(entries)
	if err != nil {
		return Connections{}, err
	}
	return LoadConnections(env)
}

func TestConnectionsArriveInTheDocumentNotTheEnvironment(t *testing.T) {
	managed := tokenConnection("example-a", "example")
	managed.Manages = true
	edge := connections.Connection{Ref: "edge", Provider: "ssh", Store: kept, SSHTransport: &connections.SSHTransport{
		Host: "edge.example.com", Port: "2222", User: "deploy", HostKey: "ssh-ed25519 example", Identity: "example identity", Role: "edge"}}
	document := connections.Document{SchemaVersion: connections.SchemaVersion, Connections: []connections.Connection{managed, edge}}
	path := writeConnections(t, document, 0o400)
	held, err := load([]string{"PATH=/bin", "HQ_CONTROLLER_CONNECTIONS=" + path})
	if err != nil {
		t.Fatal(err)
	}
	connection, err := held.For("example", "example-a")
	if err != nil || connection.APIToken == nil || connection.APIToken.APIToken != secret.New("example-token") {
		t.Fatalf("token: %v", err)
	}
	if !held.Manages("example-a") || !slices.Equal(held.Refs("example"), []string{"example-a"}) {
		t.Fatal("the connection did not resolve")
	}
	if target, err := held.SSH("edge"); err != nil || target.Host != "edge.example.com" || target.Port != 2222 || !slices.Equal(held.RoleRefs("edge"), []string{"edge"}) {
		t.Fatalf("ssh: %+v %v", target, err)
	}
	// No document named: no connection, as a run given none has it.
	held, err = load([]string{"PATH=/bin"})
	if err != nil || len(held.All()) != 0 {
		t.Fatalf("an environment without a document: %v", err)
	}
}

func TestAnUnsafeOrAmbiguousConnectionsDocumentIsRefused(t *testing.T) {
	held := tokenConnection("example", "example")
	held.APIToken.APIToken = secret.New("sentinel-token-value")
	document := connections.Document{SchemaVersion: connections.SchemaVersion, Connections: []connections.Connection{held}}
	refused := func(why string, entries []string) {
		t.Helper()
		held, err := load(entries)
		if err == nil || len(held.All()) != 0 {
			t.Fatalf("%s was accepted", why)
		}
		if strings.Contains(err.Error(), "sentinel-token-value") {
			t.Fatalf("%s: the refusal carries a value: %v", why, err)
		}
	}
	const named = "HQ_CONTROLLER_CONNECTIONS="
	private := writeConnections(t, document, 0o400)
	refused("a missing document", []string{named + private + ".absent"})
	refused("a document readable by others", []string{named + writeConnections(t, document, 0o444)})
	link := filepath.Join(t.TempDir(), "link.json")
	if err := os.Symlink(private, link); err != nil {
		t.Fatal(err)
	}
	refused("a linked document", []string{named + link})
	// A connection in the environment is refused, beside a document or alone.
	refused("a connection in the environment", []string{named + private, "B_CONNECTION_REF=other", "B_API_TOKEN=x"})
	refused("a connection in the environment alone", []string{"B_CONNECTION_REF=other"})
	garbage := filepath.Join(t.TempDir(), "garbage.json")
	older := `{"schema_version":1,"connections":[{"ref":"a","prefix":"A","values":{"CONNECTION_REF":"a","API_TOKEN":"sentinel-token-value"}}]}`
	if err := os.WriteFile(garbage, []byte(older), 0o400); err != nil {
		t.Fatal(err)
	}
	refused("a document of an older version", []string{named + garbage})
	if err := os.Chmod(garbage, 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(garbage, []byte(`A_API_TOKEN='sentinel-token-value'`), 0o600); err != nil {
		t.Fatal(err)
	}
	refused("a shell environment file", []string{named + garbage})
}

// A setting in the environment is not a connection's: nothing reads it, so a
// variable that looks like one changes nothing a provider is handed.
func TestTheEnvironmentHoldsNoConnectionSetting(t *testing.T) {
	env, err := ReadEnvironment([]string{"HQ_CONTROLLER_ID= example ", "NPM_PASSWORD=synthetic", "HQ_ACME_DIR=/acme", "NOT_AN_ENTRY"})
	if err != nil {
		t.Fatal(err)
	}
	if env.ControllerID() != "example" || env.ACMEDir != "/acme" {
		t.Fatalf("%+v", env)
	}
	environment := reflect.TypeFor[Environment]()
	for field := range environment.Fields() {
		if !field.IsExported() {
			continue
		}
		if field.Type.Kind() != reflect.String || field.Tag.Get("env") == "" {
			t.Errorf("%s is not one named fact: a provider could look a setting up in it", field.Name)
		}
	}
	if (Environment{}).ControllerID() == "" {
		t.Skip("this machine has no name")
	}
}
