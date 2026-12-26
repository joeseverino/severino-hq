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
	blank := tokenConnection("blank", "tailscale")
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
		{"tailscale", "blank", ErrSettingMissing, ""},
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

func load(entries ...string) (Connections, error) {
	env, err := ReadEnvironment(entries)
	if err != nil {
		return Connections{}, err
	}
	return LoadConnections(env)
}

// A run's connections are those of the document it was handed, and none
// without one. The automation worker's transport is among them and never one
// the controller dials: its account takes a shell, where every reader speaks
// to the forced command, so a sweep that tried it would fail on every pass.
func TestConnectionsArriveInTheDocumentNotTheEnvironment(t *testing.T) {
	managed, edge, worker := tokenConnection("example-a", "example"), transport("edge"), transport("machine")
	managed.Manages, edge.SSHTransport.Role = true, "edge"
	worker.SSHTransport.Role, worker.SSHTransport.Machine, worker.SSHTransport.Profile = "runner", "example-machine", "example"
	document := connections.Document{SchemaVersion: connections.SchemaVersion, Connections: []connections.Connection{edge, managed, worker}}
	data, err := document.Encode()
	if err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(t.TempDir(), "connections.json")
	if err := os.WriteFile(path, data, 0o400); err != nil {
		t.Fatal(err)
	}
	const named = "HQ_CONTROLLER_CONNECTIONS="
	held, err := load("PATH=/bin", named+path)
	if err != nil || !reflect.DeepEqual(held.All(), document.Connections) {
		t.Fatalf("%v: %v", held.All(), err)
	}
	if !held.Manages("example-a") || held.Manages("edge") || !slices.Equal(held.Refs("example"), []string{"example-a"}) {
		t.Error("the connection did not resolve")
	}
	if !slices.Equal(held.SSHRefs(), []string{"edge"}) || !slices.Equal(held.RoleRefs("edge"), []string{"edge"}) || len(held.RoleRefs("runner")) != 0 {
		t.Errorf("the controller dials %v", held.SSHRefs())
	}
	if held, err := load("PATH=/bin"); err != nil || len(held.All()) != 0 {
		t.Errorf("an environment without a document: %v", err)
	}
	// What makes a document unsafe is the connections package's to say.
	for why, entries := range map[string][]string{
		"a refused document":                    {named + path + ".absent"},
		"a connection beside a document":        {named + path, "B_CONNECTION_REF=other", "B_API_TOKEN=x"},
		"a connection in the environment alone": {"B_CONNECTION_REF=other"},
	} {
		if held, err := load(entries...); err == nil || len(held.All()) != 0 {
			t.Errorf("%s was accepted", why)
		}
	}
}

// A setting in the environment is not a connection's: nothing reads it, so a
// variable that looks like one changes nothing a provider is handed.
func TestTheEnvironmentHoldsNoConnectionSetting(t *testing.T) {
	env, err := ReadEnvironment([]string{"HQ_CONTROLLER_ID= example ", "ADGUARD_PASSWORD=synthetic", "HQ_ACME_DIR=/acme", "NOT_AN_ENTRY"})
	if err != nil || env.ControllerID() != "example" || env.ACMEDir != "/acme" {
		t.Fatalf("%+v: %v", env, err)
	}
	for field := range reflect.TypeFor[Environment]().Fields() {
		if field.IsExported() && (field.Type.Kind() != reflect.String || field.Tag.Get("env") == "") {
			t.Errorf("%s is not one named fact: a provider could look a setting up in it", field.Name)
		}
	}
}
