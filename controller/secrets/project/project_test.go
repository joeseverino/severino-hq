package project

import (
	"cmp"
	"encoding/json"
	jsonv2 "encoding/json/v2"
	"encoding/pem"
	"errors"
	"maps"
	"os"
	"slices"
	"strings"
	"testing"

	"golang.org/x/crypto/ssh"

	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/internal/secret"
	"github.com/joeseverino/severino-hq/controller/secrets/connectapi"
	"github.com/joeseverino/severino-hq/controller/secrets/connecttest"
)

type (
	item  = connecttest.Item
	field = connecttest.Field
)

var f, b, id = connecttest.F, connecttest.B, connecttest.ID

const secretValue = "sentinel-credential-value"

// shipped is the registry the repository carries: HQ's registry emits it, and
// it names no connection.
const shipped = "../../../hq/config/controller-connections.json"

func registry(t testing.TB) Registry {
	t.Helper()
	data, err := os.ReadFile(shipped)
	if err != nil {
		t.Fatal(err)
	}
	parsed, err := ParseRegistry(data)
	if err != nil {
		t.Fatal(err)
	}
	return parsed
}

// envItem is an application environment item: four variables, one of them
// secret, and extra.
func envItem(extra ...field) item {
	fields := []field{f("DJANGO_TIME_ZONE", "UTC"), f("EXAMPLE_KEY", secretValue), f("EXAMPLE_A", "value"), f("EXAMPLE_B", "value")}
	return item{ID: id(900), Title: "example env", Fields: append(fields, extra...)}
}

func apiToken(n int, ref, prefix string, extra ...field) item {
	return item{ID: id(n), Title: "Example " + ref, Fields: append([]field{
		f("connection_ref", ref), f("projection", "api_token"), f("env_prefix", prefix),
		b("credential", secretValue), f("website", "https://api.example.com"),
	}, extra...)}
}

// changed is an item after each change to it.
func changed(i item, changes ...func(*item)) item {
	for _, change := range changes {
		change(&i)
	}
	return i
}

// set is an item's field given another value.
func set(label, value string) func(*item) {
	return func(i *item) {
		for index := range i.Fields {
			if i.Fields[index].Label == label {
				i.Fields[index].Value = &value
			}
		}
	}
}

func drop(label string) func(*item) {
	return func(i *item) {
		i.Fields = slices.DeleteFunc(slices.Clone(i.Fields), func(each field) bool { return each.Label == label })
	}
}

func input(t testing.TB, items ...item) Input {
	t.Helper()
	in := Input{
		Registry: registry(t), EnvItem: "example env",
		Vault: Vault{Configured: connecttest.VaultName, ID: connecttest.VaultID, Name: connecttest.VaultName},
	}
	for _, each := range append(items, envItem()) {
		in.Items = append(in.Items, each.Full())
	}
	return in
}

// refused asserts a refusal that names why and carries no credential.
func refused(t *testing.T, in Input, want string) {
	t.Helper()
	out, err := Project(in)
	if !errors.Is(err, ErrContent) {
		t.Fatalf("accepted (wanted %q): %v", want, err)
	}
	if !strings.Contains(err.Error(), want) {
		t.Fatalf("refused with %q, wanted %q", err, want)
	}
	if strings.Contains(err.Error(), secretValue) || strings.Contains(err.Error(), "PRIVATE KEY") {
		t.Fatalf("the refusal carries a credential: %v", err)
	}
	if out.AppEnv != nil || out.Document.Connections != nil || out.SSH != nil {
		t.Fatal("a refused render still returned output")
	}
}

// entries is a document as one name per fact, for assertions: each connection
// under its ref in capitals, its settings by their registry names beside what
// every connection states of itself.
func entries(t testing.TB, document connections.Document) map[string]string {
	t.Helper()
	found := map[string]string{}
	for _, connection := range document.Connections {
		prefix := strings.ToUpper(strings.NewReplacer("-", "_", ".", "_").Replace(connection.Ref)) + "_"
		found[prefix+RefVariable], found[prefix+ProviderVariable] = connection.Ref, connection.Provider
		found[prefix+StoreVault], found[prefix+StoreItem] = connection.Store.Vault, connection.Store.Item
		if connection.Manages {
			found[prefix+ManagesVariable] = "true"
		}
		if connection.Store.Bootstrap != "" {
			found[prefix+Bootstrap] = connection.Store.Bootstrap
		}
		encoded, err := jsonv2.Marshal(connection, secret.Revealing)
		if err != nil {
			t.Fatal(err)
		}
		var members map[string]json.RawMessage
		if err := json.Unmarshal(encoded, &members); err != nil {
			t.Fatal(err)
		}
		var settings map[string]string
		if err := json.Unmarshal(members[connection.Shape()], &settings); err != nil {
			t.Fatalf("connection %s holds no one shape: %v", connection.Ref, err)
		}
		for name, value := range settings {
			found[prefix+strings.ToUpper(name)] = value
		}
	}
	return found
}

// rendered is what the controller reads in the document an input renders.
func rendered(t *testing.T, in Input) map[string]string {
	t.Helper()
	out, err := Project(in)
	if err != nil {
		t.Fatal(err)
	}
	encoded, err := out.Document.Encode()
	if err != nil {
		t.Fatal(err)
	}
	decoded, err := connections.Decode(encoded)
	if err != nil {
		t.Fatalf("rendered a document the controller refuses: %v", err)
	}
	return entries(t, decoded)
}

// Each item declares its own connection, and nothing an item does not say is
// read as if it had: only an explicit yes lets HQ change things through one,
// and a transport that names no provider is a way in to a machine.
func TestAnItemDeclaresItsOwnConnection(t *testing.T) {
	key := connecttest.Ed25519Key(t)
	keyItem := connecttest.KeyItem(id(2), "Edge deploy key", key.PKCS8, key.Public)
	bootstrap := "op://Operator Vault/Example bootstrap"
	hostile := `$(touch /tmp/executed) ` + "`id`" + ` $HOME ' \"quoted" <>&;| {"json":true} é end`
	login := item{ID: id(1), Fields: []field{f("connection_ref", "example"), f("projection", "login"), f("env_prefix", "EXAMPLE"),
		b("username", "reader"), b("password", secretValue)}, URLs: []connecttest.URL{{Href: "https://login.example.com", Primary: true}}}
	// What the api_token item renders, before its own changes.
	token := map[string]string{
		"EXAMPLE_CONNECTION_REF": "example", "EXAMPLE_API_TOKEN": secretValue, "EXAMPLE_URL": "https://api.example.com",
		// An item that names no provider is for the one its env_prefix spells.
		"EXAMPLE_PROVIDER": "example",
		// Where the credential is kept: the vault and item it was rendered from.
		"EXAMPLE_STORE_VAULT": connecttest.VaultName, "EXAMPLE_STORE_ITEM": id(1),
	}
	type want = map[string]string
	type row struct {
		items []item
		// whole is every name rendered; otherwise want is laid over token.
		whole bool
		want  want
	}
	one := func(want want, i item) row { return row{items: []item{i}, want: want} }
	rows := map[string]row{
		"as it stands":          one(nil, apiToken(1, "example", "EXAMPLE")),
		"a provider named":      one(want{"EXAMPLE_PROVIDER": "portainer"}, apiToken(1, "example", "EXAMPLE", f("provider", "portainer"))),
		"one of HQ's providers": one(want{"EXAMPLE_PROVIDER": "portainer"}, changed(apiToken(1, "example", "EXAMPLE", f("provider", "portainer")), drop("projection"), drop("env_prefix"))),
		"an empty provider":     one(want{"EXAMPLE_PROVIDER": "example_api"}, apiToken(1, "example", "EXAMPLE_API", f("provider", ""))),
		"a bootstrap":           one(want{"EXAMPLE_BOOTSTRAP": bootstrap}, apiToken(1, "example", "EXAMPLE", f("bootstrap", bootstrap))),
		"a hostile credential":  one(want{"EXAMPLE_API_TOKEN": hostile}, changed(apiToken(1, "example", "EXAMPLE"), set("credential", hostile))),
		"a note of several lines": one(nil, apiToken(1, "example", "EXAMPLE",
			field{ID: "notesPlain", Type: "STRING", Label: "notesPlain", Purpose: "NOTES", Value: new("line one\nline two")})),
		"among what is no such": {items: []item{
			apiToken(1, "example", "EXAMPLE"), {ID: id(2), Title: "Unrelated", Fields: []field{f("username", "someone")}},
			// An SSH key item spans lines, and nothing renders it as a connection.
			connecttest.KeyItem(id(3), "Unused key", key.PKCS8, key.Public),
			{ID: id(4), Title: "Empty ref", Fields: []field{f("connection_ref", ""), f("notes", "a\nb")}}, {ID: id(5), Title: "No fields"},
		}},
		"a URL, by its index": {items: []item{login}, whole: true, want: want{
			"EXAMPLE_CONNECTION_REF": "example", "EXAMPLE_PROVIDER": "example", "EXAMPLE_USERNAME": "reader", "EXAMPLE_PASSWORD": secretValue,
			"EXAMPLE_URL": "https://login.example.com", "EXAMPLE_STORE_VAULT": connecttest.VaultName, "EXAMPLE_STORE_ITEM": id(1)}},
		"a service account": {items: []item{{ID: id(1), Fields: []field{f("connection_ref", "publisher"), f("projection", "service_account"),
			f("env_prefix", "ONEPASSWORD"), f("provider", "onepassword"), b("credential", secretValue)}}}, whole: true, want: want{
			"PUBLISHER_CONNECTION_REF": "publisher", "PUBLISHER_API_TOKEN": secretValue, "PUBLISHER_PROVIDER": "onepassword",
			"PUBLISHER_STORE_VAULT": connecttest.VaultName, "PUBLISHER_STORE_ITEM": id(1)}},
	}
	for value, manages := range map[string]bool{"": false, "false": false, "0": false, "read": false, "no": false,
		"TRUE": true, "yes": true, "1": true, " true ": true} { //nolint:gocritic // the padded key is the case that the value is trimmed
		settings := want{}
		if manages {
			settings["EXAMPLE_MANAGES"] = "true"
		}
		rows["manages="+value] = one(settings, apiToken(1, "example", "EXAMPLE", f("manages", value)))
	}
	for name, row := range rows {
		t.Run(name, func(t *testing.T) {
			settings := want{}
			if !row.whole {
				maps.Copy(settings, token)
			}
			maps.Copy(settings, row.want)
			if values := rendered(t, input(t, row.items...)); !maps.Equal(values, settings) {
				t.Fatalf("rendered %v, wanted %v", slices.Sorted(maps.Keys(values)), slices.Sorted(maps.Keys(settings)))
			}
		})
	}
	for named, extra := range map[string][]field{"ssh": nil, "example": {f("provider", "example")}} {
		if values := rendered(t, input(t, sshConnection(extra...), keyItem)); values["EDGE_PROVIDER"] != named {
			t.Errorf("a transport for %s is for %q", named, values["EDGE_PROVIDER"])
		}
	}
	// Each connection holds its own settings, so no two can collide.
	if rendered := rendered(t, input(t, apiToken(1, "example", "A"),
		item{ID: id(2), Fields: []field{f("connection_ref", "other"), f("projection", "service_account"), f("env_prefix", "A_API"), b("credential", secretValue)}},
		apiToken(3, "third", "A_API_TOKEN_X"))); rendered["OTHER_API_TOKEN"] != secretValue || rendered["THIRD_URL"] == "" {
		t.Error("two connections with prefixes in one another collided")
	}
}

// A connection the host keeps is read as the vault item it would be, whatever
// its provider: with every setting its shape has, and with those it requires.
func TestAKeptConnectionIsReadAsItsItemWouldBe(t *testing.T) {
	parsed, key := registry(t), connecttest.Ed25519Key(t)
	values := map[string]string{"HOST": "edge.example.com", "PORT": "22", "USER": "deploy", "HOST_KEY": hostKey}
	for provider, declared := range parsed.Providers {
		for _, whole := range []bool{true, false} {
			kept, want := Kept{Provider: provider, Manages: whole, Settings: map[string]string{}}, map[string]string{"KEPT_CONNECTION_REF": "kept", "KEPT_PROVIDER": provider, "KEPT_STORE_VAULT": "", "KEPT_STORE_ITEM": ""}
			if whole {
				want["KEPT_MANAGES"] = "true"
			}
			for name, entry := range parsed.Projections[declared.Projection] {
				// A machine and a profile are a runner's alone.
				if envelope(name) || entry.Optional && (!whole || declared.Projection == "ssh_transport") {
					continue
				}
				value, read := cmp.Or(values[name], "value of "+name), ""
				if entry.Key {
					value, read = key.OpenSSH, "key of kept"
				}
				kept.Settings[name], want["KEPT_"+name] = value, cmp.Or(read, value)
			}
			items, err := kept.Items(parsed, "kept")
			if err != nil {
				t.Fatal(err)
			}
			if values := rendered(t, Input{Registry: parsed, Items: items}); !maps.Equal(values, want) {
				t.Errorf("%s rendered %v, wanted %v", provider, slices.Sorted(maps.Keys(values)), slices.Sorted(maps.Keys(want)))
			}
		}
	}
	for want, kept := range map[string]Kept{
		"a provider this release does not have": {Provider: "example"},
		"a setting its provider does not have":  {Provider: "portainer", Settings: map[string]string{"CONNECTION_REF": "other"}},
		"has no API_TOKEN":                      {Provider: "portainer", Settings: map[string]string{"URL": "https://portainer.example.com"}},
		"a private key that cannot be read":     {Provider: "github_app", Settings: map[string]string{"APP_ID": "1", "SIGNING_KEY": secretValue}},
	} {
		if _, err := kept.Items(parsed, "kept"); !errors.Is(err, ErrContent) || !strings.Contains(err.Error(), want) || strings.Contains(err.Error(), secretValue) {
			t.Errorf("%q was not refused: %v", want, err)
		}
	}
}

// A vault holding one item HQ cannot read exactly renders nothing, and the
// refusal names the connection and what is wrong with it.
func TestAVaultThatCannotBeReadExactlyIsRefused(t *testing.T) {
	const (
		own       = "the controller's own settings use"
		line      = `Connection example has a NUL byte or a line break in field "credential"`
		bootstrap = "keeps its bootstrap credential in the vault the controller reads"
	)
	key, other := connecttest.Ed25519Key(t), connecttest.Ed25519Key(t)
	keyNamed := func(n int, title, private, public string) item {
		return connecttest.KeyItem(id(n), title, private, public)
	}
	deploy, app := keyNamed(2, "Edge deploy key", key.PKCS8, key.Public), keyNamed(2, "Example app key", key.PKCS8, key.Public)
	example := func(want string, changes ...func(*item)) (Input, string) {
		return input(t, changed(apiToken(1, "example", "EXAMPLE"), changes...)), want
	}
	edge := func(want string, changes ...func(*item)) (Input, string) {
		return input(t, changed(sshConnection(), changes...), deploy), want
	}
	edgeKey := func(want string, keys ...item) (Input, string) {
		return input(t, append(keys, sshConnection())...), want
	}
	signing := func(want, ref, name string, key item) (Input, string) {
		return input(t, signingConnection(ref, name), key), want
	}
	add := func(extra ...field) func(*item) {
		return func(i *item) { i.Fields = append(slices.Clone(i.Fields), extra...) }
	}
	login := func(want string, urls ...connecttest.URL) (Input, string) {
		return input(t, item{ID: id(1), URLs: urls, Fields: []field{f("connection_ref", "example"), f("projection", "login"),
			f("env_prefix", "EXAMPLE"), b("username", "reader"), b("password", secretValue)}}), want
	}
	try := func(name string) func(Input, string) {
		return func(in Input, want string) { t.Run(name, func(t *testing.T) { refused(t, in, want) }) }
	}
	try("undeclared projection")(example("declares no projection or env_prefix", drop("projection")))
	try("undeclared prefix")(example("declares no projection or env_prefix", drop("env_prefix")))
	try("unknown projection")(example("names an unknown projection", set("projection", "nonexistent")))
	for prefix, want := range map[string]string{"EXAMPLE;id": "invalid env_prefix", "example": "invalid env_prefix", "HQ": own,
		"HQ_CONTROLLER": own, "SEVERINO": own, "DJANGO_X": own, "OP": own} {
		try("prefix " + prefix)(example(want, set("env_prefix", prefix)))
	}
	for _, ref := range []string{"../example", "exam ple"} {
		try("ref " + ref)(example("Connection at position 0 has an invalid connection_ref", set("connection_ref", ref)))
	}
	for _, value := range []string{"token\nINJECTED=x", "token\rINJECTED=x", "token\x00"} {
		try("credential " + value)(example(line, set("credential", value)))
	}
	try("multi-line unprojected field")(example(`Connection example has a NUL byte or a line break in field "notes"`, add(f("notes", "line one\nline two"))))
	try("tab")(example("control character in URL", set("website", "https://api.example.com\tinjected")))
	try("escape")(example("control character in API_TOKEN", set("credential", "token\x1b[0m")))
	try("missing required field")(example("exactly one field label=website; found 0", drop("website")))
	try("missing credential")(example("exactly one field id=credential; found 0", func(i *item) {
		i.Fields = slices.DeleteFunc(slices.Clone(i.Fields), func(each field) bool { return each.ID == "credential" })
	}))
	try("empty required field")(example("is missing URL", set("website", "")))
	try("duplicate projected field")(example("exactly one field label=website; found 2", add(f("website", "https://other.example.com"))))
	try("duplicate credential id")(example("exactly one field id=credential; found 2", add(b("credential", "another"))))
	for _, label := range []string{"env_prefix", "projection", "bootstrap"} {
		try("duplicate " + label)(example("Connection example has more than one "+label+" field", add(f(label, "a"), f(label, "b"))))
	}
	try("duplicate connection_ref")(example("Connection at position 0 has more than one connection_ref field", add(f("connection_ref", "other"))))
	try("unresolved reference")(example("Connection example holds an unresolved reference in API_TOKEN", set("credential", "op://Example Vault/item/credential")))
	try("a document over the controller's bound")(example("the controller would not read", set("credential", strings.Repeat("a", connections.MaxBytes))))
	try("two items, one ref")(input(t, apiToken(1, "example", "EXAMPLE"), apiToken(2, "example", "OTHER")), "Connection example is declared by more than one 1Password item")
	try("two refs, one prefix")(input(t, apiToken(1, "example", "EXAMPLE"), apiToken(2, "other", "EXAMPLE")), "Connection other declares the env_prefix connection example declares")
	try("no URL")(login("is missing URL"))
	try("a URL of two lines")(login("Connection example has a NUL byte or a line break in URL 0.", connecttest.URL{Href: "https://login.example.com\nINJECTED=x"}))

	// A bootstrap credential is one item of a vault the controller cannot read,
	// however the item and the host each spell the vault that it does.
	vault, vaultID := connecttest.VaultName, connecttest.VaultID
	for reference, want := range map[string]string{
		"op://" + vault + "/Example bootstrap": bootstrap, "op://" + vaultID + "/Example bootstrap": bootstrap,
		"op://" + vault + "/Example bootstrap/field": bootstrap, "op://" + vault: bootstrap, "op://" + vault + " /Example bootstrap": bootstrap,
		"op:// " + vault + "/Example bootstrap": bootstrap, "op://" + strings.ToLower(vault) + "/Example bootstrap": bootstrap,
		"op://" + strings.ToUpper(vault) + "/Example bootstrap": bootstrap, "op://" + strings.ToUpper(vaultID) + "/Example bootstrap": bootstrap,
		"op://Operator Vault/Example bootstrap/credential":         "name the item",
		"op://Operator Vault/Example bootstrap/section/credential": "name the item",
		"not-a-reference": "invalid bootstrap reference", "op://": "invalid bootstrap reference", "op://Operator Vault": "invalid bootstrap reference",
		"op://Operator Vault/": "invalid bootstrap reference", "op:///Example bootstrap": "invalid bootstrap reference",
		"https://example.com/op://Operator Vault/Example bootstrap": "invalid bootstrap reference",
		"op://Operator Vault/Example\tbootstrap":                    "invalid bootstrap reference",
	} {
		in, want := example(want, add(f("bootstrap", reference)))
		try("bootstrap "+reference)(in, want)
		if want == bootstrap {
			in.Vault.Configured = vaultID
			try("bootstrap "+reference+" of a vault named by identifier")(in, want)
		}
	}

	try("halves differ")(edgeKey("do not match", keyNamed(2, "Edge deploy key", key.PKCS8, other.Public)))
	try("identity item ambiguous")(edgeKey("the vault holds 2 of", deploy, keyNamed(3, "Edge deploy key", other.PKCS8, other.Public)))
	try("private key unreadable")(edgeKey("cannot be read", keyNamed(2, "Edge deploy key", "-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n", key.Public)))
	try("public key unreadable")(edgeKey("cannot be read", keyNamed(2, "Edge deploy key", key.PKCS8, "ssh-ed25519 not-base64")))
	try("no private key field")(edgeKey("no single private key", item{ID: id(2), Title: "Edge deploy key", Fields: []field{f("public key", key.Public)}}))
	try("two private key fields")(edgeKey("no single private key", item{ID: id(2), Title: "Edge deploy key", Fields: []field{
		f("private key", key.PKCS8), f("private key", other.PKCS8), f("public key", key.Public)}}))
	for _, c := range [][3]string{
		{"identity", "op://Elsewhere/key", "unresolved reference"}, {"identity", "op:Elsewhere", "names an invalid identity item"},
		{"identity", "a/b", "names an invalid identity item"}, {"identity", "No such key", "the vault holds 0 of"},
		{"host", "edge.example.com\tinjected", "control character in HOST"}, {"host", "-oProxyCommand=x", "invalid host"},
		{"host", "root@edge.example.com", "invalid host"}, {"host", "-edge.example.com", "invalid host"},
		{"user", "-oProxyCommand", "invalid user"}, {"user", "root@other", "invalid user"}, {"user", "deploy user", "invalid user"},
		{"port", "22x", "invalid port"}, {"port", "0", "invalid port"}, {"port", "65536", "invalid port"}, {"port", "+22", "invalid port"},
		{"host_key", "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAAAgQC7", "must pin an ssh-ed25519 host key"},
		{"host_key", "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIexample", "must pin an ssh-ed25519 host key"},
		{"host_key", `command="x" ` + hostKey, "must pin an ssh-ed25519 host key"},
		{"connection_ref", "known_hosts", "collide"}, {"connection_ref", "edge.pub", "collide"}, {"connection_ref", "edge.key", "collide"},
	} {
		try(c[0] + " " + c[1])(edge(c[2], set(c[0], c[1])))
	}

	try("signing key halves differ")(signing("do not match", "github", "Example app key", keyNamed(2, "Example app key", key.PKCS8, other.Public)))
	try("signing key is a reference")(signing("unresolved reference", "github", "op://Elsewhere/key", app))
	try("signing key is an op: name")(signing("names an invalid signing key item", "github", "op:Elsewhere", app))
	try("signing key holds a slash")(signing("names an invalid signing key item", "github", "a/b", app))
	try("signing key item absent")(signing("the vault holds 0 of", "github", "No such key", app))
	for _, ref := range []string{"github.key", "known_hosts"} {
		try("signing key for " + ref)(signing("invalid name", ref, "Example app key", app))
	}

	// A projection that is no shape of the document cannot be written, even
	// from a registry built past the parser.
	in := input(t, item{ID: id(1), Fields: []field{f("connection_ref", "a"), f("projection", "one"), f("env_prefix", "A"), f("website", "https://api.example.com")}})
	in.Registry = Registry{SchemaVersion: 1, Projections: map[string]map[string]Entry{"one": {
		RefVariable: {Source: SourceRef}, "URL": {Source: SourceField, Label: "website"}}}}
	refused(t, in, "names a projection the controller does not read")
	in.Registry.Projections["api_token"] = in.Registry.Projections["one"]
	in.Registry.Projections["api_token"]["EXAMPLE"] = Entry{Source: SourceRef}
	in.Items[0] = item{ID: id(1), Fields: []field{f("connection_ref", "a"), f("projection", "api_token"), f("env_prefix", "A"), f("website", "https://api.example.com")}}.Full()
	refused(t, in, "names a projection the controller does not read")
}

func TestApplicationEnvironment(t *testing.T) {
	in := input(t, apiToken(1, "example", "EXAMPLE"))
	env := item{ID: id(900), Title: "example env", Fields: []field{
		f("PLAIN", "value"), f("QUOTED", `it's a "value" $HOME `+"`id`"), f("MULTI", "line one\nline two"),
		f("lower_case", "skipped"), f("X", "single letters are not variables"), f("EMPTY", ""),
		{ID: "novalue", Type: "STRING", Label: "NO_VALUE"}, f("notes", "skipped"), f("WITH_1_DIGIT", "kept"),
	}}
	in.Items[len(in.Items)-1] = env.Full()
	out, err := Project(in)
	if err != nil {
		t.Fatal(err)
	}
	want := "PLAIN='value'\nQUOTED='it'\\''s a \"value\" $HOME `id`'\nMULTI='line one\nline two'\nWITH_1_DIGIT='kept'\n"
	if string(out.AppEnv) != want || out.AppVariables != 4 {
		t.Fatalf("%d variables:\n%s", out.AppVariables, out.AppEnv)
	}

	base := envItem().Fields
	with := func(extra ...field) []field { return append(slices.Clone(base), extra...) }
	replace := func(fields ...field) Input {
		changed := input(t, apiToken(1, "example", "EXAMPLE"))
		changed.Items[len(changed.Items)-1] = item{ID: id(900), Title: "example env", Fields: fields}.Full()
		return changed
	}
	for name, c := range map[string]struct {
		fields []field
		want   string
	}{
		"nothing":                 {nil, "empty render"},
		"nothing that renders":    {[]field{f("lower", "only")}, "empty render"},
		"an unresolved reference": {with(f("REFERENCE", "op://Example Vault/item/field")), "unresolved reference"},
		"a NUL":                   {with(f("BINARY", "a\x00b")), "NUL"},
		// Read back as text, a carriage return would not be the byte that was written.
		"a Windows line": {with(f("WINDOWS", "line one\r\nline two")), "carriage return"},
		"a bare return":  {with(f("BARE", "a\rb")), "carriage return"},
		// Django takes the first of two, a shell sourcing the file the last.
		"one set twice":        {with(f("EXAMPLE_A", "another")), "set twice"},
		"one set the same way": {with(f("TWICE", "one"), f("TWICE", "one")), "set twice"},
	} {
		t.Run(name, func(t *testing.T) { refused(t, replace(c.fields...), c.want) })
	}
	for name, c := range map[string]struct {
		fields []field
		count  int
		holds  string
	}{
		"one variable": {[]field{f("EXAMPLE_A", "value")}, 1, ""},
		// A line that looks like an empty assignment is inside its quotes.
		"a value of more lines": {with(f("MULTI", "first\nINJECTED=\nlast")), 5, "MULTI='first\nINJECTED=\nlast'\n"},
		// A repeated label that renders nothing is not a variable set twice.
		"repeated labels that are none": {with(f("notes", "a"), f("notes", "b"), f("EMPTY", ""), f("EMPTY", "")), 4, ""},
	} {
		if out, err := Project(replace(c.fields...)); err != nil || out.AppVariables != c.count || !strings.Contains(string(out.AppEnv), c.holds) {
			t.Errorf("%s: %d variables, %v", name, out.AppVariables, err)
		}
	}

	missing := input(t, apiToken(1, "example", "EXAMPLE"))
	missing.EnvItem = "another env"
	refused(t, missing, "exactly one item; found 0")
	twice := input(t, apiToken(1, "example", "EXAMPLE"), item{ID: id(901), Title: "example env", Fields: base})
	refused(t, twice, "exactly one item; found 2")
	both := input(t, apiToken(1, "example", "EXAMPLE"))
	both.HostSettings = []string{"DJANGO_TIME_ZONE"}
	refused(t, both, "DJANGO_TIME_ZONE is set in host.json's settings")
	byID := input(t, apiToken(1, "example", "EXAMPLE"))
	byID.EnvItem = id(900)
	if _, err := Project(byID); err != nil {
		t.Fatalf("the environment item was not found by identifier: %v", err)
	}
}

func sshConnection(extra ...field) item {
	return item{ID: id(1), Fields: append([]field{
		f("connection_ref", "edge"), f("projection", "ssh_transport"), f("env_prefix", "EDGE"),
		f("host", "edge.example.com"), f("port", "2222"), f("user", "deploy"),
		f("host_key", hostKey), f("identity", "Edge deploy key"),
	}, extra...)}
}

// The host key connections pin: a fresh one each run, never a literal.
var hostKey = connecttest.HostKey()

func files(t *testing.T, out Output) map[string]File {
	t.Helper()
	found := map[string]File{}
	for _, file := range out.SSH {
		found[file.Name] = file
	}
	return found
}

func TestSSHIdentitiesRenderWithPinnedHosts(t *testing.T) {
	for name, private := range map[string]func(connecttest.Key) string{
		"stored as PKCS#8":  func(k connecttest.Key) string { return k.PKCS8 },
		"stored as OpenSSH": func(k connecttest.Key) string { return k.OpenSSH },
	} {
		t.Run(name, func(t *testing.T) {
			key := connecttest.Ed25519Key(t)
			out, err := Project(input(t, sshConnection(),
				connecttest.KeyItem(id(2), "Edge deploy key", private(key), key.Public+" a comment")))
			if err != nil {
				t.Fatal(err)
			}
			found := files(t, out)
			if len(found) != 3 || out.Identities != 1 || out.SigningKeys != 0 {
				t.Fatalf("files: %d", len(found))
			}
			if string(found[KnownHosts].Data) != "[edge.example.com]:2222 "+hostKey+"\n" || found[KnownHosts].Mode != 0o444 {
				t.Fatalf("known_hosts: %q", found[KnownHosts].Data)
			}
			// What ssh reads: an OpenSSH private key for the item's public key.
			block, _ := pem.Decode(found["edge"].Data)
			if block == nil || block.Type != "OPENSSH PRIVATE KEY" || found["edge"].Mode != 0o400 {
				t.Fatal("the identity is not an OpenSSH private key, mode 0400")
			}
			signer, err := ssh.ParsePrivateKey(found["edge"].Data)
			if err != nil || strings.TrimSpace(string(ssh.MarshalAuthorizedKey(signer.PublicKey()))) != key.Public {
				t.Fatalf("the identity is not the item's key: %v", err)
			}
			if string(found["edge.pub"].Data) != key.Public+"\n" || found["edge.pub"].Mode != 0o444 {
				t.Fatalf("public half: %q", found["edge.pub"].Data)
			}
			// A second render of the same key is the same identity, though its
			// bytes differ; another key is not.
			again, err := Project(input(t, sshConnection(),
				connecttest.KeyItem(id(2), "Edge deploy key", private(key), key.Public)))
			if err != nil {
				t.Fatal(err)
			}
			if !found["edge"].Same(files(t, again)["edge"].Data) {
				t.Fatal("the same identity rendered twice reads as changed")
			}
			other := connecttest.Ed25519Key(t)
			if found["edge"].Same([]byte(other.OpenSSH)) || found["edge"].Same([]byte(key.PKCS8)) || found["edge"].Same(nil) {
				t.Fatal("a different or differently encoded key reads as the installed identity")
			}
		})
	}
}

// ssh looks a host up by bare name on port 22 and as [host]:port otherwise,
// and the controller dials the port as a number.
func TestKnownHostsAreWrittenAsSSHLooksThemUp(t *testing.T) {
	key := connecttest.Ed25519Key(t)
	for port, want := range map[string]string{
		"22":    "edge.example.com " + hostKey + "\n",
		"022":   "edge.example.com " + hostKey + "\n",
		"2222":  "[edge.example.com]:2222 " + hostKey + "\n",
		"02222": "[edge.example.com]:2222 " + hostKey + "\n",
		"65535": "[edge.example.com]:65535 " + hostKey + "\n",
	} {
		out, err := Project(input(t, changed(sshConnection(), set("port", port)), connecttest.KeyItem(id(2), "Edge deploy key", key.PKCS8, key.Public)))
		if err != nil {
			t.Fatal(err)
		}
		if got := string(files(t, out)[KnownHosts].Data); got != want {
			t.Errorf("port %s pinned as %q", port, got)
		}
	}
}

func signingConnection(ref, key string) item {
	return item{ID: id(1), Fields: []field{
		f("connection_ref", ref), f("projection", "github_app"), f("env_prefix", "GITHUB"),
		f("app_id", "12345"), f("signing_key", key),
	}}
}

// However the item stores the key, it renders as the same PKCS#8 one, the item's
// own text where that is what it holds.
func TestASigningKeyRendersAsPKCS8BesideTheIdentities(t *testing.T) {
	key := connecttest.RSAKey(t)
	out, err := Project(input(t, signingConnection("github", "Example app key"),
		connecttest.KeyItem(id(2), "Example app key", key.PKCS8, key.Public)))
	if err != nil {
		t.Fatal(err)
	}
	found := files(t, out)
	if len(found) != 3 || out.SigningKeys != 1 || len(found[KnownHosts].Data) != 0 {
		t.Fatalf("files: %d", len(found))
	}
	again, _ := Project(input(t, signingConnection("github", "Example app key"),
		connecttest.KeyItem(id(2), "Example app key", key.OpenSSH, key.Public)))
	if string(files(t, again)["github.key"].Data) != key.PKCS8 || string(found["github.key"].Data) != key.PKCS8 {
		t.Fatal("the same signing key rendered differently")
	}
}

// good is the least registry that parses, and entryRow its one field's entry.
const (
	good     = `{"schema_version":3,"providers":{"x":{"label":"Example","projection":"p"}},"projections":{"p":{"CONNECTION_REF":{"source":"connection_ref"},"URL":{"source":"field","label":"website"}}}}`
	entryRow = `{"source":"field","label":"website"}`
)

// registryRefusals is each edit of good that is refused, as what it replaces
// and with what.
var registryRefusals = map[string][2]string{
	"wrong schema version":     {`"schema_version":3`, `"schema_version":2`},
	"no projections":           {good, `{"schema_version":3,"projections":{}}`},
	"a provider of no shape":   {`"projection":"p"`, `"projection":"q"`},
	"a provider with no label": {`"label":"Example",`, ``},
	// The vault is the inventory: a registry that lists connections is refused.
	"a connections key":         {`{"schema_version"`, `{"connections":{},"schema_version"`},
	"unknown entry key":         {entryRow, `{"source":"field","label":"website","optinal":true}`},
	"unknown source":            {entryRow, `{"source":"environment","label":"website"}`},
	"no source":                 {entryRow, `{"label":"website"}`},
	"field with id and label":   {entryRow, `{"source":"field","id":"a","label":"b"}`},
	"field with neither":        {entryRow, `{"source":"field"}`},
	"constant with no value":    {entryRow, `{"source":"constant"}`},
	"constant with a selector":  {entryRow, `{"source":"constant","value":"x","label":"y"}`},
	"url with no index":         {entryRow, `{"source":"url"}`},
	"url with negative index":   {entryRow, `{"source":"url","index":-1}`},
	"lowercase variable":        {`"URL"`, `"url"`},
	"renderer's own variable":   {`"URL"`, `"STORE_ITEM"`},
	"bootstrap variable":        {`"URL"`, `"BOOTSTRAP"`},
	"no connection ref":         {`"CONNECTION_REF":{"source":"connection_ref"},`, ``},
	"connection ref from field": {`{"source":"connection_ref"}`, `{"source":"field","label":"connection_ref"}`},
}

func TestRegistryRefusals(t *testing.T) {
	if _, err := parse([]byte(good)); err != nil {
		t.Fatal(err)
	}
	for name, edit := range registryRefusals {
		if !strings.Contains(good, edit[0]) {
			t.Errorf("%s edits nothing", name)
		}
		if _, err := parse([]byte(strings.Replace(good, edit[0], edit[1], 1))); !errors.Is(err, ErrRegistry) {
			t.Errorf("%s was accepted: %v", name, err)
		}
	}
	// Well formed, and still not the shapes a connection arrives in.
	if _, err := ParseRegistry([]byte(good)); !errors.Is(err, ErrRegistry) {
		t.Fatalf("a registry of other shapes was accepted: %v", err)
	}
}

// The registry states where each setting comes from; which settings a shape
// has is the generated type's to say. A registry that disagrees is refused
// whole, so a renderer never writes a setting the controller does not read.
func TestARegistryThatIsNotTheDocumentsShapesIsRefused(t *testing.T) {
	data, err := os.ReadFile(shipped)
	if err != nil {
		t.Fatal(err)
	}
	change := func(edit func(projections map[string]map[string]Entry)) []byte {
		t.Helper()
		parsed, err := parse(data)
		if err != nil {
			t.Fatal(err)
		}
		edit(parsed.Projections)
		encoded, err := json.Marshal(parsed)
		if err != nil {
			t.Fatal(err)
		}
		return encoded
	}
	if _, err := ParseRegistry(change(func(map[string]map[string]Entry) {})); err != nil {
		t.Fatalf("the shipped registry does not survive a round trip: %v", err)
	}
	index := 0
	for name, edit := range map[string]func(map[string]map[string]Entry){
		"a shape with no projection": func(p map[string]map[string]Entry) { delete(p, "login") },
		"a projection that is no shape": func(p map[string]map[string]Entry) {
			p["example_shape"] = map[string]Entry{RefVariable: {Source: SourceRef}}
		},
		"a renamed projection": func(p map[string]map[string]Entry) { p["sign_in"] = p["login"]; delete(p, "login") },
		"a setting left out":   func(p map[string]map[string]Entry) { delete(p["login"], "USERNAME") },
		"a setting added": func(p map[string]map[string]Entry) {
			p["service_account"]["URL"] = Entry{Source: SourceURL, Index: &index}
		},
		"a setting renamed": func(p map[string]map[string]Entry) {
			p["login"]["USER"] = p["login"]["USERNAME"]
			delete(p["login"], "USERNAME")
		},
		"a required setting made optional": func(p map[string]map[string]Entry) {
			entry := p["login"]["PASSWORD"]
			entry.Optional = true
			p["login"]["PASSWORD"] = entry
		},
		"an optional setting made required": func(p map[string]map[string]Entry) {
			entry := p["ssh_transport"]["ROLE"]
			entry.Optional = false
			p["ssh_transport"]["ROLE"] = entry
		},
		"a default for a required field": func(p map[string]map[string]Entry) {
			entry := p["login"]["USERNAME"]
			entry.Default = "reader"
			p["login"]["USERNAME"] = entry
		},
	} {
		t.Run(name, func(t *testing.T) {
			if _, err := ParseRegistry(change(edit)); !errors.Is(err, ErrRegistry) {
				t.Fatalf("accepted: %v", err)
			}
		})
	}
}

func FuzzProject(f *testing.F) {
	f.Add("example", "api_token", "EXAMPLE", "token", "https://api.example.com", "op://Operator Vault/item", "edge.example.com", "22")
	f.Add("known_hosts", "ssh_transport", "EDGE", "tok\nen", "x", "op://"+connecttest.VaultName+"/item", "-oProxyCommand=x", "0")
	f.Add("a.key", "github_app", "A_B", "\x00", "", "not-a-reference", "host\tname", "65536")
	f.Add("", "login", "example", "op://x/y/z", "\r", "", "", "")
	key := connecttest.Ed25519Key(f)
	parsed := registry(f)
	f.Fuzz(func(t *testing.T, ref, projection, prefix, credential, website, bootstrap, host, port string) {
		connection := connecttest.Item{ID: id(1), Fields: []field{
			connecttest.F("connection_ref", ref), connecttest.F("projection", projection), connecttest.F("env_prefix", prefix),
			b("credential", credential), b("password", credential), connecttest.F("website", website),
			connecttest.F("bootstrap", bootstrap), connecttest.F("host", host), connecttest.F("port", port),
			connecttest.F("user", "deploy"), connecttest.F("host_key", hostKey), connecttest.F("identity", "Edge deploy key"),
			connecttest.F("app_id", "1"), connecttest.F("signing_key", "Edge deploy key"),
		}, URLs: []connecttest.URL{{Href: website}}}
		in := Input{Registry: parsed, EnvItem: "example env",
			Vault: Vault{Configured: connecttest.VaultName, ID: connecttest.VaultID, Name: connecttest.VaultName},
			Items: []connectapi.FullItem{connection.Full(), envItem().Full(),
				connecttest.KeyItem(id(2), "Edge deploy key", key.PKCS8, key.Public).Full()}}
		// A refusal holds no credential by construction: each projected value
		// is a secret.Value from the moment it is read, which prints redacted.
		out, err := Project(in)
		if err != nil {
			if !errors.Is(err, ErrContent) {
				t.Fatalf("an untyped refusal: %v", err)
			}
			return
		}
		// Whatever renders, the controller must be able to read back exactly.
		encoded, err := out.Document.Encode()
		if err != nil {
			t.Fatalf("rendered a document that does not encode: %v", err)
		}
		decoded, err := connections.Decode(encoded)
		if err != nil {
			t.Fatalf("rendered a document the controller refuses: %v", err)
		}
		for name, value := range entries(t, decoded) {
			if strings.ContainsAny(value, "\x00\r\n\t") || value == "" {
				t.Fatalf("%s rendered a control character or nothing", name)
			}
			if strings.Contains(value, "op://") && !strings.HasSuffix(name, "_"+Bootstrap) {
				t.Fatalf("%s rendered an unresolved reference", name)
			}
		}
		for _, rendered := range decoded.Connections {
			reference := rendered.Store.Bootstrap
			if reference == "" {
				continue
			}
			rest := strings.TrimPrefix(reference, "op://")
			if strings.HasPrefix(rest, connecttest.VaultName+"/") || strings.HasPrefix(rest, connecttest.VaultID+"/") || strings.Count(rest, "/") != 1 {
				t.Fatalf("rendered a bootstrap in the vault being read, or a field reference")
			}
		}
		for _, file := range out.SSH {
			if strings.Contains(file.Name, "/") || strings.HasPrefix(file.Name, ".") {
				t.Fatalf("rendered a file name that leaves the directory: %q", file.Name)
			}
		}
	})
}
