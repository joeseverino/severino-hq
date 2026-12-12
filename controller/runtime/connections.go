package runtime

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"maps"
	"os"
	"path/filepath"
	"reflect"
	"regexp"
	"slices"
	"strconv"
	"strings"

	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/internal/mask"
)

// Environment is what the launcher tells a run that is not a connection: who
// the controller is, where the bridge is, and the files mounted for it. Each
// fact is a field read once from the variable its tag names, so nothing is
// looked up by a name spelled at the call. It holds no credential.
type Environment struct {
	// ID is the controller's name; ControllerID falls back to the machine's.
	ID string `env:"HQ_CONTROLLER_ID"`
	// BridgeSocket is HQ's bridge socket. There is no other way to reach HQ.
	BridgeSocket string `env:"SEVERINO_BRIDGE_SOCKET"`
	// EventsBridgeSocket is the listener's, which serves the events action
	// alone.
	EventsBridgeSocket string `env:"SEVERINO_EVENTS_BRIDGE_SOCKET"`
	// LocalEventsSocket is the listener's socket to the events Worker on
	// this host, and LocalEventsToken the file holding its bearer, both
	// mounted for the listener alone; unset where the host runs none.
	LocalEventsSocket string `env:"SEVERINO_LOCAL_EVENTS_SOCKET"`
	LocalEventsToken  string `env:"SEVERINO_LOCAL_EVENTS_TOKEN_FILE"`
	// ConnectionsFile is the connections document the launcher mounts.
	// Connections arrive in that document and never in the container's
	// environment, where `docker inspect` would show them.
	ConnectionsFile string `env:"HQ_CONTROLLER_CONNECTIONS"`
	// CAFile is the roots this host added to its own trust store.
	CAFile string `env:"HQ_CONTROLLER_CA_FILE"`
	// SSHDir holds the identities, signing keys and known hosts connections name.
	SSHDir string `env:"HQ_CONTROLLER_SSH_DIR"`
	// ACMEDir is the certificate lineage directory, and the one directory of
	// its own a pass may write that outlives it: a key file of the manager's
	// is kept there too (PocketIDKeyFiles).
	ACMEDir                string `env:"HQ_ACME_DIR"`
	ACMEPropagationSeconds string `env:"ACME_PROPAGATION_SECONDS"`
	// SealKeyDir holds the private keys HQ's web seals to (NewOpener),
	// mounted read-only.
	SealKeyDir string `env:"HQ_SEAL_DIR"`
	// Doorbell is the file HQ replaces to ring this controller, in its
	// directory mounted read-only (Rings).
	Doorbell string `env:"SEVERINO_CONTROLLER_DOORBELL"`
	// Runs is the registry of hq-host's runs in flight (host.RunsDir),
	// mounted read-only.
	Runs string `env:"HQ_CONTROLLER_RUNS"`
	// Image is the image this run was started from, and SourceRepository the
	// repository that delivers it.
	Image            string `env:"HQ_CONTROLLER_IMAGE"`
	SourceRepository string `env:"SEVERINO_HQ_SOURCE_REPOSITORY"`
	// Files the launcher writes for the readings taken of this machine.
	TailnetStatus string `env:"SEVERINO_TAILNET_STATUS"`
	TailnetLock   string `env:"SEVERINO_TAILNET_LOCK"`
	HostFirewall  string `env:"SEVERINO_HOST_FIREWALL"`
	// RenderStatus names the secret renderers' status documents, as name=path
	// pairs separated by commas. The names are the launcher's own.
	RenderStatus string `env:"SEVERINO_RENDER_STATUS"`
	// HostUnits is what `systemctl show` printed for the shipped units.
	HostUnits string `env:"SEVERINO_HOST_UNITS"`
	// HostForeignUnits is what it printed for the services outside that set
	// that systemd has restarted on its own or holds as failed.
	HostForeignUnits string `env:"SEVERINO_HOST_FOREIGN_UNITS"`
	// HostFilesystems is root's statfs of each real filesystem on the
	// machine (hostcore.FilesystemReading).
	HostFilesystems string `env:"SEVERINO_HOST_FILESYSTEMS"`
	// HostReboot is root's reading of whether the machine waits on a
	// restart, and the shutdown logind has scheduled (hostcore.RebootReading).
	HostReboot string `env:"SEVERINO_HOST_REBOOT"`
	// UnitSocket is where root's `hq-host unit --serve` answers on the
	// machine the controller runs on: the one way a run asks a container's
	// systemd unit to stop, start or restart.
	UnitSocket string `env:"SEVERINO_UNIT_SOCKET"`
	// ClientKey is what holds HQ's manager key for Pocket ID, as the host's
	// configuration chose it (host.ClientKey): `file`, or `tpm:` and the
	// socket of root's `hq-host sign --serve controller`.
	ClientKey string `env:"SEVERINO_CLIENT_KEY"`
	// DependencyRun is root's result of the last dependency update run, given
	// read-only.
	DependencyRun string `env:"SEVERINO_DEPENDENCY_RUN"`
	// RehearsalPages is root's walk of every page in the last release's
	// rehearsal (host.WalkedPages), given read-only.
	RehearsalPages string `env:"SEVERINO_REHEARSAL_PAGES"`
	// Backup is the host's newest backup archive, its ciphertext alone, given
	// read-only to an applying pass for the off-site copy.
	Backup string `env:"SEVERINO_BACKUP_ARCHIVE"`
	// Out is the directory this run may hand files to root through; root
	// reads it after the run exits.
	Out string `env:"HQ_CONTROLLER_OUT"`
	// Grants is root's list of the grants due this pass (host.GrantRequests),
	// given read-only.
	Grants string `env:"HQ_CONTROLLER_GRANTS"`
	// PortainerInspectConcurrency bounds container inspections in flight.
	PortainerInspectConcurrency string `env:"HQ_PORTAINER_INSPECT_CONCURRENCY"`
	// inherited is what a child process may inherit (childEnvironment).
	inherited map[string]string
}

// PocketIDKeyFile is where, in acme (ACMEDir), the manager's key file for
// one client of one Pocket ID is kept, named by digest so no part of an
// address or an id becomes a path; PocketIDKeyFiles matches every one, which
// the host's signer removes once the TPM holds the manager's key.
func PocketIDKeyFile(acme, issuer, client string) string {
	digest := sha256.Sum256([]byte(issuer + "\x00" + client))
	return filepath.Join(acme, "pocket-id", hex.EncodeToString(digest[:8])+".seed")
}

// PocketIDKeyFiles is the pattern PocketIDKeyFile's paths in acme match.
func PocketIDKeyFiles(acme string) string { return filepath.Join(acme, "pocket-id", "*.seed") }

// ControllerID is control_plane.providers.controller_id: HQ_CONTROLLER_ID, or
// the machine's own name.
func (e Environment) ControllerID() string {
	if e.ID != "" {
		return e.ID
	}
	name, _ := os.Hostname()
	return name
}

// environmentFields maps each variable an Environment reads to its field.
var environmentFields = func() map[string]int {
	fields := map[string]int{}
	environment := reflect.TypeFor[Environment]()
	for index := range environment.NumField() {
		if name := environment.Field(index).Tag.Get("env"); name != "" {
			fields[name] = index
		}
	}
	return fields
}()

// connectionMarker ends the name of the variable a connection once carried
// its ref in.
const connectionMarker = "_CONNECTION_REF"

// ReadEnvironment is the process environment as the facts a run reads, each
// with the space around it removed. A connection set in the environment is an
// error: connections arrive in the connections document and nowhere else.
func ReadEnvironment(entries []string) (Environment, error) {
	env := Environment{inherited: map[string]string{}}
	fields := reflect.ValueOf(&env).Elem()
	for _, entry := range entries {
		name, value, ok := strings.Cut(entry, "=")
		if !ok {
			continue
		}
		if strings.HasSuffix(name, connectionMarker) && value != "" {
			return Environment{}, errors.New("a connection is set in the environment; connections arrive in the connections document")
		}
		if index, known := environmentFields[name]; known {
			fields.Field(index).SetString(strings.TrimSpace(value))
		}
		if slices.Contains(childEnvironment, name) {
			env.inherited[name] = value
		}
	}
	return env, nil
}

// Connections is every connection a run was given, each a typed value held
// under its ref. It is never serialized or logged.
type Connections struct {
	byRef map[string]connections.Connection
	// whole holds each ref whose connection has every setting its shape requires.
	whole map[string]bool
}

// NewConnections holds each connection under its ref, with the space around
// its settings removed. A ref two connections share names neither, so which
// credential answers never depends on order. Every secret setting is learned
// (mask.Learn), so no log or report of this process carries one.
func NewConnections(list ...connections.Connection) Connections {
	found := map[string]connections.Connection{}
	shared := map[string]bool{}
	for _, connection := range list {
		if _, seen := found[connection.Ref]; seen {
			shared[connection.Ref] = true
		}
		found[connection.Ref] = connection.Trimmed()
		mask.Learn(found[connection.Ref].Secrets()...)
	}
	whole := map[string]bool{}
	for ref := range shared {
		delete(found, ref)
	}
	for ref, connection := range found {
		whole[ref] = connection.Complete()
	}
	return Connections{byRef: found, whole: whole}
}

// LoadConnections reads the connections document the environment names. The
// document must be this account's own private file. No document is no
// connection.
func LoadConnections(env Environment) (Connections, error) {
	if env.ConnectionsFile == "" {
		return NewConnections(), nil
	}
	document, err := connections.ReadFile(env.ConnectionsFile, os.Geteuid())
	if err != nil {
		return Connections{}, err
	}
	return NewConnections(document.Connections...), nil
}

// Why a connection could not be used; match with errors.Is.
var (
	// ErrSettingMissing never names the setting: a report must not carry
	// what a connection is made of.
	ErrSettingMissing      = Words("a setting this needs is not configured on the controller")
	ErrNoSuchConnection    = Words("not supplied to the controller")
	ErrForeignConnection   = Words("belongs to another provider")
	ErrAmbiguousConnection = Words("more than one connection answers; the resource has to name one")
	ErrBadSSHTarget        = Words("not a usable SSH destination")
)

// All is every connection, in ref order.
func (c Connections) All() []connections.Connection {
	found := make([]connections.Connection, 0, len(c.byRef))
	for _, ref := range slices.Sorted(maps.Keys(c.byRef)) {
		found = append(found, c.byRef[ref])
	}
	return found
}

// Get is the connection held under ref.
func (c Connections) Get(ref string) (connections.Connection, bool) {
	connection, ok := c.byRef[ref]
	return connection, ok
}

// Refs is every connection of a provider, in ref order.
func (c Connections) Refs(provider ConnectionProvider) []string {
	refs := []string{}
	for _, connection := range c.All() {
		if ConnectionProvider(connection.Provider) == provider {
			refs = append(refs, connection.Ref)
		}
	}
	return refs
}

// For is the provider's connection: the one ref names, or its only one. A
// named connection still has to be the provider's, or its credential goes to
// a vendor it was never issued for. One that lacks a setting its shape
// requires is not usable.
func (c Connections) For(provider ConnectionProvider, ref string) (connections.Connection, error) {
	if ref == "" {
		refs := c.Refs(provider)
		if len(refs) > 1 {
			return connections.Connection{}, &ProviderError{Message: string(provider) + " connections", Err: ErrAmbiguousConnection}
		}
		if len(refs) == 0 {
			return connections.Connection{}, &ProviderError{Err: ErrSettingMissing}
		}
		ref = refs[0]
	}
	connection, ok := c.byRef[ref]
	if !ok {
		return connections.Connection{}, &ProviderError{Message: "connection " + ref, Err: ErrNoSuchConnection}
	}
	if ConnectionProvider(connection.Provider) != provider {
		return connections.Connection{}, &ProviderError{Message: fmt.Sprintf("connection %s for %s", ref, provider), Err: ErrForeignConnection}
	}
	if !c.whole[ref] {
		return connections.Connection{}, &ProviderError{Err: ErrSettingMissing}
	}
	return connection, nil
}

// Need is a connection's settings in the shape a provider reads: member is
// the connection's member for that shape. A connection that arrived in
// another shape lacks every setting of this one. Its secret settings were
// learned when the connection was held (NewConnections).
func Need[S any](member *S) (S, error) {
	if member == nil {
		var none S
		return none, &ProviderError{Err: ErrSettingMissing}
	}
	return *member, nil
}

// Only is the settings of the one connection that arrived in a shape, for a
// shape no provider owns: pick returns a connection's member for it.
func Only[S any](c Connections, pick func(connections.Connection) *S) (S, error) {
	var found *S
	for _, connection := range c.All() {
		member := pick(connection)
		if member == nil || !c.whole[connection.Ref] {
			continue
		}
		if found != nil {
			var none S
			return none, &ProviderError{Err: ErrAmbiguousConnection}
		}
		found = member
	}
	return Need(found)
}

// SSHRefs is every connection that is an SSH transport the controller dials,
// in ref order: every one but the automation worker's
// (connections.RunnerRole).
func (c Connections) SSHRefs() []string {
	refs := []string{}
	for _, connection := range c.All() {
		if transport := connection.SSHTransport; transport != nil && transport.Host != "" && transport.User != "" && transport.Role != connections.RunnerRole {
			refs = append(refs, connection.Ref)
		}
	}
	return refs
}

// RoleRefs is every SSH transport that declares a role, in ref order.
func (c Connections) RoleRefs(role string) []string {
	refs := []string{}
	for _, ref := range c.SSHRefs() {
		if c.byRef[ref].SSHTransport.Role == role {
			refs = append(refs, ref)
		}
	}
	return refs
}

// Manages is whether HQ may change things through a connection.
func (c Connections) Manages(ref string) bool { return c.byRef[ref].Manages }

var sshHost = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9.:-]*$`)
var sshUser = regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_.-]{0,31}$`)

type SSHTarget struct {
	Host, User, HostKey string
	Port                int
}

// SSH is a connection's SSH endpoint. The host is dialed and looked up in
// known_hosts, where a wildcard, a negation or a list would match hosts it
// does not name, so it is a name or an address alone; the user is a login
// name, as the secrets renderer holds both when it writes known_hosts.
func (c Connections) SSH(ref string) (SSHTarget, error) {
	transport := c.byRef[ref].SSHTransport
	if transport == nil || transport.Host == "" {
		return SSHTarget{}, &ProviderError{Message: "connection " + ref + " has no SSH host", Err: ErrNoSuchConnection}
	}
	if transport.Port == "" || transport.User == "" || transport.HostKey == "" {
		return SSHTarget{}, &ProviderError{Err: ErrSettingMissing}
	}
	port, err := strconv.Atoi(transport.Port)
	if err != nil || strings.TrimLeft(transport.Port, "0123456789") != "" || port < 1 || port > 65535 {
		return SSHTarget{}, &ProviderError{Message: "port of " + ref, Err: ErrBadSSHTarget}
	}
	if !sshHost.MatchString(transport.Host) {
		return SSHTarget{}, &ProviderError{Message: "host of " + ref, Err: ErrBadSSHTarget}
	}
	if !sshUser.MatchString(transport.User) {
		return SSHTarget{}, &ProviderError{Message: "user of " + ref, Err: ErrBadSSHTarget}
	}
	return SSHTarget{Host: transport.Host, User: transport.User, HostKey: transport.HostKey, Port: port}, nil
}
