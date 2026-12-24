package project

import (
	"bytes"
	"cmp"
	"errors"
	"io/fs"
	"regexp"
	"slices"
	"strconv"
	"strings"

	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/internal/mask"
	"github.com/joeseverino/severino-hq/controller/internal/secret"
	"github.com/joeseverino/severino-hq/controller/secrets/connectapi"
)

// ErrContent is every refusal of what the vault holds; match with errors.Is.
// Messages name a connection through refuseConnection and never carry a
// field's value.
var ErrContent = errors.New("the vault's content was refused")

type contentError struct{ message string }

func (e *contentError) Error() string { return e.message }
func (e *contentError) Unwrap() error { return ErrContent }

func refuse(parts ...string) error { return &contentError{message: strings.Join(parts, "")} }

// refuseConnection refuses one connection item, named so the operator can find
// it in the vault: by its connection_ref, or by its position in id order while
// the ref is unchecked, since an invalid one may carry anything.
func refuseConnection(name string, parts ...string) error {
	return refuse(append([]string{"Connection ", name}, parts...)...)
}

// Vault is the vault being rendered: how the host names it, and what Connect
// says its identifier and name are.
type Vault struct{ Configured, ID, Name string }

// Input is one consistent read of the vault and what to make of it.
type Input struct {
	Registry Registry
	Vault    Vault
	// EnvItem is the title or identifier of the application environment item.
	EnvItem string
	Items   []connectapi.FullItem
	// HoldsConnections reports whether the installed connections document holds
	// any, or cannot be shown not to. If so, a read that resolves none keeps them,
	// so an emptied vault never silently replaces a good inventory.
	HoldsConnections bool
}

// File is one file of the controller's SSH directory.
type File struct {
	Name string
	Data []byte
	Mode fs.FileMode
	// Same reports whether an installed file already is this one. Nil compares bytes.
	Same func(installed []byte) bool
}

// Output is everything one render installs.
type Output struct {
	AppEnv       []byte
	AppVariables int
	// Withheld is why the connections, the identities and the signing keys
	// were not rendered while the application environment was. Nil when the
	// whole read was rendered.
	Withheld error
	Document connections.Document
	// SSH holds known_hosts, each identity and its public half, and each
	// signing key and its public half, sorted by name.
	SSH         []File
	Identities  int
	SigningKeys int
}

// Text is an optional Connect string, empty when Connect left it out.
func Text(value *string) string {
	if value == nil {
		return ""
	}
	return *value
}

func fields(item connectapi.FullItem) []connectapi.Field {
	if item.Fields == nil {
		return nil
	}
	return *item.Fields
}

// byLabel is one field's value by label, or empty. Two fields with the label
// are refused: which one answers must never depend on order.
func byLabel(item connectapi.FullItem, name, label string) (string, error) {
	found, value := 0, ""
	for _, field := range fields(item) {
		if Text(field.Label) == label {
			found++
			value = Text(field.Value)
		}
	}
	if found > 1 {
		return "", refuseConnection(name, " has more than one ", label, " field.")
	}
	return value, nil
}

// named is the items whose title or identifier is name.
func named(items []connectapi.FullItem, name string) []connectapi.FullItem {
	var found []connectapi.FullItem
	for _, item := range items {
		if Text(item.Id) == name || Text(item.Title) == name {
			found = append(found, item)
		}
	}
	return found
}

var appVariable = regexp.MustCompile(`^[A-Z][A-Z0-9_]+$`)

// appEnvironment renders the environment item's UPPER_SNAKE fields as
// shell-quoted KEY='value' lines, the format hq/config/settings.py loads.
func appEnvironment(input Input) ([]byte, int, error) {
	matches := named(input.Items, input.EnvItem)
	if len(matches) != 1 {
		return nil, 0, refuse("The application environment item must resolve to exactly one item; found ", strconv.Itoa(len(matches)), ".")
	}
	var out bytes.Buffer
	count := 0
	seen := map[string]bool{}
	for _, field := range fields(matches[0]) {
		label, value := Text(field.Label), Text(field.Value)
		// A field with no value renders no variable, so none renders empty.
		if !appVariable.MatchString(label) || value == "" {
			continue
		}
		if strings.ContainsAny(value, "\x00\r") {
			// The loader reads the file as text: a carriage return would not
			// come back as it was written.
			return nil, 0, refuse("Refusing: an application variable holds a NUL byte or a carriage return.")
		}
		if seen[label] {
			// Which one wins would depend on who reads the file.
			return nil, 0, refuse("Refusing: an application variable is set twice.")
		}
		seen[label] = true
		// Whatever the field's type, the web reads it as its configuration,
		// which holds its secrets: no log line of the renderer carries one.
		mask.Learn(value)
		out.WriteString(label + "=" + Quoted(value) + "\n")
		count++
	}
	if out.Len() == 0 {
		return nil, 0, refuse("Refusing an empty render.")
	}
	if bytes.Contains(out.Bytes(), []byte("op://")) {
		return nil, 0, refuse("Refusing: an unresolved reference survived injection.")
	}
	if missing := Unset(input.Registry.RequiredAppVariables, seen); len(missing) > 0 {
		return nil, 0, refuse("Refusing an application environment without ", strings.Join(missing, ", "), ".")
	}
	return out.Bytes(), count, nil
}

// Unset is each required name not rendered, in the registry's order. Names
// only: they are the registry's, never the item's values.
func Unset(required []string, rendered map[string]bool) []string {
	var missing []string
	for _, name := range required {
		if !rendered[name] {
			missing = append(missing, name)
		}
	}
	return missing
}

// Quoted is value as one single-quoted shell word: the form each value of the
// application environment takes, and a value in a command HQ prints.
func Quoted(value string) string {
	return "'" + strings.ReplaceAll(value, "'", `'\''`) + "'"
}

// Rendered is each variable an application environment appEnvironment
// rendered sets, read back from its KEY='value' lines; anything else is
// refused, naming no value.
func Rendered(env []byte) (map[string]bool, error) {
	set := map[string]bool{}
	for rest := string(env); rest != ""; {
		name, value, ok := strings.Cut(rest, "='")
		if !ok || !appVariable.MatchString(name) {
			return nil, refuse("Refusing: the application environment is not one the renderer wrote.")
		}
		// A value ends at a quote that no \'' continues.
		for rest = value; ; {
			end := strings.IndexByte(rest, '\'')
			if end < 0 {
				return nil, refuse("Refusing: the application environment ends inside a value.")
			}
			if rest, ok = strings.CutPrefix(rest[end+1:], `\''`); !ok {
				break
			}
		}
		if rest, ok = strings.CutPrefix(rest, "\n"); !ok {
			return nil, refuse("Refusing: the application environment is not one the renderer wrote.")
		}
		set[name] = true
	}
	return set, nil
}

// reservedPrefixes are the namespaces of what the launcher and the image set
// for the controller and for HQ's own process. A connection under one would
// collide with those settings, and the controller would strip them all from
// the bridge as that connection's.
var reservedPrefixes = []string{"HQ", "SEVERINO", "DJANGO", "PYTHON", "OP", "SSL", "LC"}

func reserved(prefix string) bool {
	for _, name := range reservedPrefixes {
		if prefix == name || strings.HasPrefix(prefix, name+"_") {
			return true
		}
	}
	return false
}

func hasControl(value string) bool {
	return strings.ContainsFunc(value, func(r rune) bool { return r < 0x20 || r == 0x7f })
}

// projected is one connection item as a connection, and the env_prefix the
// item names itself by.
type projected struct {
	connection connections.Connection
	prefix     string
}

// manages reads an item's manages field: only an explicit yes allows writes.
func manages(value string) bool {
	switch strings.ToLower(strings.TrimSpace(value)) {
	case "1", "true", "yes":
		return true
	}
	return false
}

// isNote reports 1Password's own note, by what the item says the field is for:
// one someone labeled "notes" is a field like any other.
func isNote(field connectapi.Field) bool {
	return field.Purpose != nil && *field.Purpose == connectapi.FieldPurposeNOTES
}

// connection projects the item at position in the read, or returns nil for an
// item that is not a connection.
func connection(input Input, item connectapi.FullItem, position int) (*projected, error) {
	unchecked := "at position " + strconv.Itoa(position)
	ref, err := byLabel(item, unchecked, "connection_ref")
	if err != nil {
		return nil, err
	}
	// Items without a connection_ref are not provider connections. The SSH key
	// items connections name are among them.
	if ref == "" {
		return nil, nil
	}
	if !connections.ValidRef(ref) {
		return nil, refuseConnection(unchecked, " has an invalid connection_ref.")
	}
	// Every field, projected or not: a connection item holds single-line
	// values. 1Password's own note is no setting, so it may hold several.
	for _, field := range fields(item) {
		if !isNote(field) && strings.ContainsAny(Text(field.Value), "\x00\r\n") {
			return nil, refuseConnection(ref, " has a NUL byte or a line break in field ", strconv.Quote(Text(field.Label)), ".")
		}
	}
	if item.Urls != nil {
		for index, url := range *item.Urls {
			if strings.ContainsAny(url.Href, "\x00\r\n") {
				return nil, refuseConnection(ref, " has a NUL byte or a line break in URL ", strconv.Itoa(index), ".")
			}
		}
	}
	name, err := byLabel(item, ref, "projection")
	if err != nil {
		return nil, err
	}
	prefix, err := byLabel(item, ref, "env_prefix")
	if err != nil {
		return nil, err
	}
	if name == "" || prefix == "" {
		return nil, refuseConnection(ref, " declares no projection or env_prefix.")
	}
	if !connections.ValidName(prefix) {
		return nil, refuseConnection(ref, " has an invalid env_prefix.")
	}
	if reserved(prefix) {
		return nil, refuseConnection(ref, " declares an env_prefix the controller's own settings use.")
	}
	projection, known := input.Registry.Projections[name]
	if !known {
		return nil, refuseConnection(ref, " names an unknown projection.")
	}
	found := connections.Connection{Ref: ref}
	// A projected value is a secret until it is written where it is used, so
	// no refusal below can carry one.
	settings := map[string]secret.Value{}
	for _, variable := range variables(projection) {
		entry := projection[variable]
		value := secret.Value{}
		switch entry.Source {
		case SourceRef:
			value = secret.New(ref)
		case SourceURL:
			if item.Urls != nil && *entry.Index < len(*item.Urls) {
				value = secret.New((*item.Urls)[*entry.Index].Href)
			}
		case SourceField:
			kind, selector := "label", entry.Label
			if entry.ID != "" {
				kind, selector = "id", entry.ID
			}
			matched := 0
			for _, field := range fields(item) {
				if (kind == "id" && field.Id == selector) || (kind == "label" && Text(field.Label) == selector) {
					matched++
					value = secret.New(Text(field.Value))
				}
			}
			if matched == 0 && entry.Optional {
				value = secret.New(entry.Default)
			} else if matched != 1 {
				return nil, refuseConnection(ref, " must contain exactly one field ", kind, "=", selector, "; found ", strconv.Itoa(matched), ".")
			}
		}
		if value.IsZero() && entry.Optional {
			value = secret.New(entry.Default)
		}
		if value.IsZero() {
			if entry.Optional {
				continue
			}
			return nil, refuseConnection(ref, " is missing ", variable, ".")
		}
		if value.Holds(hasControl) {
			return nil, refuseConnection(ref, " has a control character in ", variable, ".")
		}
		if value.Holds(func(value string) bool { return strings.Contains(value, "op://") }) {
			return nil, refuseConnection(ref, " holds an unresolved reference in ", variable, ".")
		}
		switch variable {
		case RefVariable:
		case ProviderVariable:
			found.Provider = value.Reveal()
		case ManagesVariable:
			found.Manages = value.Holds(manages)
		default:
			settings[variable] = value
		}
	}
	// An item that names no provider is for the one its env_prefix spells.
	if found.Provider == "" {
		found.Provider = strings.ToLower(prefix)
	}
	typed, err := found.WithSettings(name, settings)
	if err != nil {
		return nil, refuseConnection(ref, " names a projection the controller does not read.")
	}
	found = typed
	// Where the credential is kept, so HQ can name the item a replacement is
	// stored into.
	found.Store = connections.Store{Vault: input.Vault.Configured, Item: Text(item.Id)}
	if hasControl(input.Vault.Configured) || input.Vault.Configured == "" {
		return nil, refuse("The vault name is not a single line.")
	}
	bootstrap, err := byLabel(item, ref, "bootstrap")
	if err != nil {
		return nil, err
	}
	if bootstrap != "" {
		if err := checkBootstrap(input.Vault, ref, bootstrap); err != nil {
			return nil, err
		}
		found.Store.Bootstrap = bootstrap
	}
	return &projected{connection: found, prefix: prefix}, nil
}

// inventory is every connection item of the read, as one document. None is a
// valid answer here; whether it may be installed is Project's to say.
func inventory(input Input) (connections.Document, error) {
	items := append([]connectapi.FullItem{}, input.Items...)
	slices.SortFunc(items, func(a, b connectapi.FullItem) int { return cmp.Compare(Text(a.Id), Text(b.Id)) })
	// Each env_prefix by the ref that declared it first.
	refs, prefixes := map[string]bool{}, map[string]string{}
	document := connections.Document{SchemaVersion: connections.SchemaVersion, Connections: []connections.Connection{}}
	for position, item := range items {
		found, err := connection(input, item, position)
		if err != nil {
			return connections.Document{}, err
		}
		if found == nil {
			continue
		}
		ref := found.connection.Ref
		if refs[ref] {
			return connections.Document{}, refuseConnection(ref, " is declared by more than one 1Password item.")
		}
		if first, taken := prefixes[found.prefix]; taken {
			return connections.Document{}, refuseConnection(ref, " declares the env_prefix connection ", first, " declares.")
		}
		refs[ref], prefixes[found.prefix] = true, ref
		document.Connections = append(document.Connections, found.connection)
	}
	return document, nil
}

// checkBootstrap accepts op://<vault>/<item> in a vault the renderer does not
// read. One in the vault it reads is refused under every name that vault
// answers to: a reader of that vault could then mint.
func checkBootstrap(vault Vault, ref, bootstrap string) error {
	rest, ok := strings.CutPrefix(bootstrap, "op://")
	if !ok || hasControl(bootstrap) {
		return refuseConnection(ref, " has an invalid bootstrap reference.")
	}
	parts := strings.Split(rest, "/")
	// 1Password resolves a vault name without regard to case, and a stray
	// space is still the same vault to whoever reads the reference.
	inVault := strings.TrimSpace(parts[0])
	for _, own := range []string{vault.Configured, vault.ID, vault.Name} {
		if own = strings.TrimSpace(own); own != "" && strings.EqualFold(inVault, own) {
			return refuseConnection(ref, " keeps its bootstrap credential in the vault the controller reads.")
		}
	}
	switch {
	case len(parts) >= 3:
		return refuseConnection(ref, " names a bootstrap field; name the item: op://<vault>/<item>.")
	case len(parts) == 2 && parts[0] != "" && parts[1] != "":
		return nil
	}
	return refuseConnection(ref, " has an invalid bootstrap reference.")
}

// Project renders one read of the vault. Any refusal refuses the whole render.
// The one exception is a read that resolves no connection while connections
// are installed: the application environment is rendered, and the rest is
// withheld so the installed connections stay.
func Project(input Input) (Output, error) {
	var out Output
	var err error
	if out.AppEnv, out.AppVariables, err = appEnvironment(input); err != nil {
		return Output{}, err
	}
	document, err := inventory(input)
	if err != nil {
		return Output{}, err
	}
	if len(document.Connections) == 0 && input.HoldsConnections {
		out.Withheld = refuse("Refusing to replace the installed connections with a vault that resolved none; they are kept.")
		return out, nil
	}
	// Encoded here, with the size bound the controller reads under, so a
	// document it would refuse is a refusal of the vault's content and never
	// replaces the last good one.
	if _, err := document.Encode(); err != nil {
		return Output{}, refuse("Refusing a connections document the controller would not read.")
	}
	out.Document = document
	if out.SSH, out.Identities, out.SigningKeys, err = keys(input, document); err != nil {
		return Output{}, err
	}
	return out, nil
}
