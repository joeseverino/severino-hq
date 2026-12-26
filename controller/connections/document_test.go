package connections

import (
	"bytes"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/internal/secret"
)

const secretValue = "sentinel-document-secret"

var kept = Store{Vault: "example-vault", Item: "example-item"}

func valid() Document {
	return Document{SchemaVersion: SchemaVersion, Connections: []Connection{
		{Ref: "example-b", Provider: "example", Store: kept, ServiceAccount: &ServiceAccount{APIToken: secret.New(secretValue)}},
		{Ref: "example-a", Provider: "example", Manages: true, Store: kept, Login: &Login{URL: "https://a.example.com", Username: "reader", Password: secret.New(secretValue)}},
	}}
}

func TestEncodeIsDeterministicAndRoundTrips(t *testing.T) {
	first, err := valid().Encode()
	if err != nil {
		t.Fatal(err)
	}
	reordered := valid()
	reordered.Connections[0], reordered.Connections[1] = reordered.Connections[1], reordered.Connections[0]
	second, err := reordered.Encode()
	if err != nil || string(first) != string(second) {
		t.Fatalf("encoding depends on order: %v", err)
	}
	decoded, err := Decode(first)
	if err != nil {
		t.Fatal(err)
	}
	a, b := decoded.Connections[0], decoded.Connections[1]
	if a.Ref != "example-a" || !a.Manages || a.Login == nil || a.Login.Password != secret.New(secretValue) || a.Shape() != "login" {
		t.Fatalf("the first connection did not round trip: %s", a)
	}
	if b.Ref != "example-b" || b.Manages || b.ServiceAccount == nil || b.ServiceAccount.APIToken != secret.New(secretValue) || b.Login != nil {
		t.Fatalf("the second connection did not round trip: %s", b)
	}
}

func TestDecodeRefusals(t *testing.T) {
	good := `{"schema_version":2,"connections":[{"ref":"a","provider":"example","manages":false,"store":{"vault":"v","item":"i"},"service_account":{"api_token":"` + secretValue + `"}}]}`
	if _, err := Decode([]byte(good)); err != nil {
		t.Fatal(err)
	}
	second := `,{"ref":"a","provider":"example","manages":false,"store":{"vault":"v","item":"i"},"service_account":{"api_token":"x"}}]}`
	cases := map[string]string{
		"an older schema version": strings.Replace(good, `"schema_version":2`, `"schema_version":1`, 1),
		"missing schema version":  strings.Replace(good, `"schema_version":2,`, ``, 1),
		"unknown top field":       strings.Replace(good, `{"schema_version"`, `{"extra":true,"schema_version"`, 1),
		"the older format":        `{"schema_version":2,"connections":[{"ref":"a","prefix":"A","values":{"CONNECTION_REF":"a"}}]}`,
		"not json":                `SECRET=` + secretValue,
		"null connections":        `{"schema_version":2,"connections":null}`,
		"missing connections":     `{"schema_version":2}`,
		"invalid ref":             strings.Replace(good, `"ref":"a"`, `"ref":"../a"`, 1),
		"no provider":             strings.Replace(good, `"provider":"example"`, `"provider":""`, 1),
		"multi-line provider":     strings.Replace(good, `"provider":"example"`, `"provider":"a\nb"`, 1),
		"no shape":                strings.Replace(good, `,"service_account":{"api_token":"`+secretValue+`"}`, ``, 1),
		"two shapes":              strings.Replace(good, `"service_account"`, `"oauth_client":{"client_id":"i","client_secret":"s"},"service_account"`, 1),
		"an unknown shape":        strings.Replace(good, `"service_account"`, `"example_shape"`, 1),
		"an undeclared setting":   strings.Replace(good, `"api_token":"`, `"url":"https://a.example.com","api_token":"`, 1),
		"multi-line value":        strings.Replace(good, secretValue, secretValue+`\nINJECTED=x`, 1),
		"nul in value":            strings.Replace(good, secretValue, secretValue+`\u0000`, 1),
		"empty required value":    strings.Replace(good, secretValue, ``, 1),
		"missing required value":  strings.Replace(good, `"api_token":"`+secretValue+`"`, ``, 1),
		"no store":                strings.Replace(good, `"store":{"vault":"v","item":"i"},`, ``, 1),
		"an empty store item":     strings.Replace(good, `"item":"i"`, `"item":""`, 1),
		"a multi-line bootstrap":  strings.Replace(good, `"item":"i"`, `"item":"i","bootstrap":"op://a/b\nc"`, 1),
		"duplicate ref":           strings.Replace(good, `]}`, second, 1),
	}
	for name, input := range cases {
		t.Run(name, func(t *testing.T) {
			_, err := Decode([]byte(input))
			if !errors.Is(err, ErrInvalid) {
				t.Fatalf("accepted: %v", err)
			}
			if strings.Contains(err.Error(), secretValue) {
				t.Fatalf("the error carries a value: %v", err)
			}
		})
	}
	if _, err := Decode(make([]byte, MaxBytes+1)); !errors.Is(err, ErrInvalid) {
		t.Fatal("an oversized document was accepted")
	}
}

// An optional setting may be absent; a required one may not.
func TestAnOptionalSettingMayBeAbsent(t *testing.T) {
	transport := Connection{Ref: "edge", Provider: "ssh", Store: kept, SSHTransport: &SSHTransport{
		Host: "edge.example.com", HostKey: "ssh-ed25519 example", Identity: "example identity", Port: "22", User: "deploy"}}
	document := Document{SchemaVersion: SchemaVersion, Connections: []Connection{transport}}
	encoded, err := document.Encode()
	if err != nil {
		t.Fatalf("a transport with no role was refused: %v", err)
	}
	if bytes.Contains(encoded, []byte(`"role"`)) {
		t.Fatal("an absent optional setting was written")
	}
	transport.SSHTransport = &SSHTransport{Host: "edge.example.com", Port: "22", User: "deploy"}
	document.Connections[0] = transport
	if _, err := document.Encode(); !errors.Is(err, ErrInvalid) {
		t.Fatalf("a transport with no host key was encoded: %v", err)
	}
}

func TestWithSettingsNamesOnlyWhatTheShapeDeclares(t *testing.T) {
	base := Connection{Ref: "example", Provider: "example", Store: kept}
	typed, err := base.WithSettings("login", map[string]secret.Value{"URL": secret.New("https://a.example.com"), "USERNAME": secret.New("reader"), "PASSWORD": secret.New(secretValue)})
	if err != nil || typed.Login == nil || typed.Login.Username != "reader" || typed.Login.Password != secret.New(secretValue) || typed.Shape() != "login" {
		t.Fatalf("a login was not typed: %v", err)
	}
	if base.Login != nil {
		t.Fatal("the connection it was built from changed")
	}
	if _, err := base.WithSettings("login", map[string]secret.Value{"URL": secret.New("https://a.example.com"), "API_TOKEN": secret.New(secretValue)}); !errors.Is(err, ErrInvalid) || strings.Contains(err.Error(), secretValue) {
		t.Fatalf("a setting the shape does not declare was accepted: %v", err)
	}
	if _, err := base.WithSettings("example_shape", nil); !errors.Is(err, ErrInvalid) {
		t.Fatalf("an unknown shape was accepted: %v", err)
	}
}

func TestTrimmedAndComplete(t *testing.T) {
	spaced := Connection{Ref: "example", Provider: " example ", Store: kept, Login: &Login{URL: " https://a.example.com ", Username: "reader", Password: secret.New(" ")}}
	trimmed := spaced.Trimmed()
	if trimmed.Provider != "example" || trimmed.Login.URL != "https://a.example.com" || !trimmed.Login.Password.IsZero() {
		t.Fatalf("not trimmed: %q %q", trimmed.Provider, trimmed.Login.URL)
	}
	if spaced.Login.URL != " https://a.example.com " {
		t.Fatal("trimming changed the connection it was given")
	}
	if trimmed.Complete() {
		t.Fatal("a login with a blank password is complete")
	}
	trimmed.Login.Password = secret.New(secretValue)
	if !trimmed.Complete() {
		t.Fatal("a whole login is not complete")
	}
	if (Connection{Ref: "example"}).Complete() {
		t.Fatal("a connection with no shape is complete")
	}
}

// A connection that reaches a log or an error by accident names itself and
// carries none of its settings, the ones that are no secret included.
func TestAConnectionNeverPrintsItsSettings(t *testing.T) {
	for _, shape := range Shapes() {
		settings := map[string]secret.Value{}
		for _, setting := range shape.Settings {
			settings[setting.Name] = secret.New(secretValue)
		}
		connection, err := (Connection{Ref: "example", Provider: "example", Store: kept}).WithSettings(shape.Name, settings)
		if err != nil {
			t.Fatal(err)
		}
		for _, printed := range []string{fmt.Sprintf("%#v", connection), fmt.Sprintf("%+v", &connection), connection.LogValue().String()} {
			if strings.Contains(printed, secretValue) || !strings.Contains(printed, "example") {
				t.Errorf("a %s connection prints as %s", shape.Name, printed)
			}
		}
	}
}

// A runner transport is one login to one machine as one privilege profile, so
// a machine's read and change logins are two connections, and no two logins
// answer for the same machine and profile.
func TestARunnerTransportNamesOneMachineAndProfile(t *testing.T) {
	runner := func(ref, machine, profile string) Connection {
		return Connection{Ref: ref, Provider: "ssh", Store: kept, SSHTransport: &SSHTransport{
			Host: "192.0.2.10", HostKey: "ssh-ed25519 example", Identity: ref, Port: "22", User: "example-read",
			Role: RunnerRole, Machine: machine, Profile: profile}}
	}
	encode := func(connections ...Connection) error {
		_, err := Document{SchemaVersion: SchemaVersion, Connections: connections}.Encode()
		return err
	}
	if err := encode(runner("app-read", "app.example.com", ReadProfile), runner("app-change", "app.example.com", "example.change")); err != nil {
		t.Fatalf("a machine's read and change logins were refused: %v", err)
	}
	notRunner := runner("edge", "edge.example.com", ReadProfile)
	notRunner.SSHTransport.Role = ""
	refused := map[string][]Connection{
		"no machine":                    {runner("app-read", "", ReadProfile)},
		"no profile":                    {runner("app-read", "app.example.com", "")},
		"a profile that is no name":     {runner("app-read", "app.example.com", "Read Only")},
		"a machine that is no name":     {runner("app-read", "-oProxyCommand=true", ReadProfile)},
		"one machine and profile twice": {runner("app-a", "app.example.com", ReadProfile), runner("app-b", "app.example.com", ReadProfile)},
		"a profile on another's login":  {notRunner},
	}
	for name, connections := range refused {
		t.Run(name, func(t *testing.T) {
			if err := encode(connections...); !errors.Is(err, ErrInvalid) {
				t.Fatalf("accepted: %v", err)
			}
		})
	}
}

// A document any other account could read is not one the controller takes.
func TestReadFileRefusesAFileOpenToAnotherAccount(t *testing.T) {
	data, err := valid().Encode()
	if err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(t.TempDir(), "connections.json")
	for mode, taken := range map[os.FileMode]bool{0o400: true, 0o440: false, 0o404: false} {
		if err := errors.Join(os.WriteFile(path, data, 0o600), os.Chmod(path, mode)); err != nil {
			t.Fatal(err)
		}
		if _, err := ReadFile(path, os.Getuid()); (err == nil) != taken || err != nil && !errors.Is(err, ErrInvalid) {
			t.Errorf("mode %o: %v", mode, err)
		}
		if err := os.Chmod(path, 0o600); err != nil {
			t.Fatal(err)
		}
	}
}

func FuzzDecode(f *testing.F) {
	good, _ := valid().Encode()
	f.Add(good)
	f.Add([]byte(`{"schema_version":2,"connections":[{"ref":"a","provider":"p","manages":true,"store":{"vault":"v","item":"i"},"oauth_client":{"client_id":"i","client_secret":"s"}}]}`))
	f.Add([]byte(`{"schema_version":2,"connections":[{"ref":"a","provider":"p","manages":true,"store":{"vault":"v","item":"i"},"oauth_client":{"client_id":"i","client_secret":"s"}}]}{}`))
	f.Add([]byte(`{"schema_version":1,"connections":[{"ref":"a","prefix":"A","values":{"CONNECTION_REF":"a"}}]}`))
	f.Add([]byte(`[]`))
	f.Fuzz(func(t *testing.T, data []byte) {
		document, err := Decode(data)
		if err != nil {
			if !errors.Is(err, ErrInvalid) {
				t.Fatalf("an untyped refusal: %v", err)
			}
			return
		}
		// What decodes must re-encode, decode to the same connections, and
		// hold every invariant a reader relies on.
		encoded, err := document.Encode()
		if err != nil {
			t.Fatalf("decoded but not encodable: %v", err)
		}
		again, err := Decode(encoded)
		if err != nil {
			t.Fatalf("encoded but not decodable: %v", err)
		}
		reencoded, err := again.Encode()
		if err != nil || !bytes.Equal(encoded, reencoded) {
			t.Fatal("round trip changed the connections")
		}
		for _, connection := range again.Connections {
			if !ValidRef(connection.Ref) || connection.Shape() == "" || connection.Provider == "" {
				t.Fatal("round trip admitted a connection a reader cannot use")
			}
		}
	})
}
