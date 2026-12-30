// Package secrets is the root renderer: it reads the host's connections and
// installs what the host's consumers read. They come from one of two places,
// never both: a 1Password vault, through the Connect server on this machine,
// or the files systemd decrypted for this unit (project.Kept). It holds the
// only reader token; no application and no container talks to Connect.
package secrets

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"io/fs"
	"log/slog"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/internal/mask"
	"github.com/joeseverino/severino-hq/controller/internal/ownfile"
	"github.com/joeseverino/severino-hq/controller/secrets/connect"
	"github.com/joeseverino/severino-hq/controller/secrets/connectapi"
	"github.com/joeseverino/severino-hq/controller/secrets/install"
	"github.com/joeseverino/severino-hq/controller/secrets/project"
	"github.com/joeseverino/severino-hq/controller/secretstatus"
)

// Config is the host's configuration, from the unit and its drop-in. One that
// names no part of a vault is a host's that keeps its connections itself.
type Config struct {
	// Vault is the vault's name or identifier; EnvItem the application
	// environment item's title or identifier. Both are host configuration.
	Vault, EnvItem string
	// HostSettings are the variables host.json sets, which the item may not.
	HostSettings []string
	// Endpoint is Connect, on IPv4 loopback.
	Endpoint string
	// CredentialsDir is systemd's CREDENTIALS_DIRECTORY; ConnectCredential the
	// name of the reader token in it, one per consumer.
	CredentialsDir, ConnectCredential string
	Layout                            install.Layout
	// RegistryPath is hq/config/controller-connections.json in the root-owned
	// tree.
	RegistryPath string
	// ConnectTimeout bounds readiness and the whole read of the vault.
	ConnectTimeout time.Duration
	// FullEvery is the longest an unchanged vault goes without a full read.
	FullEvery time.Duration
}

// connects is whether the host reads its connections from a vault.
func (c Config) connects() bool {
	return c.Vault != "" || c.EnvItem != "" || c.Endpoint != "" || c.ConnectCredential != ""
}

// ErrConfig is a configuration the renderer refuses; ErrUnhealthy a web
// container that did not come back; ErrChanging a vault that kept changing
// under the read.
var (
	ErrConfig    = errors.New("the configuration was refused")
	ErrUnhealthy = errors.New("HQ didn't come back healthy after its secrets changed")
	ErrChanging  = errors.New("the vault kept changing while it was read")
)

type refusal struct{ message string }

func (e *refusal) Error() string { return e.message }
func (e *refusal) Unwrap() error { return ErrConfig }

// RefuseConfig is a refusal of the configuration in these words, which are logged.
func RefuseConfig(message string) error { return &refusal{message} }

// errNotRenderers is an installed file that is not as the run left it.
var errNotRenderers = install.Refuse("An installed file could not be read back as the renderer's own.")

// errNotQueued is a connections document left as it was.
var errNotQueued = install.Refuse("Couldn't restart the event listener, so it still uses the old connections.")

// Class is the one word a failure is filed under: in the journal, in the
// status document, and as the exit code (see cmd/hq-secrets). HQ declares the
// words and what each means, and failure.gen.go is generated from them.
//
//go:generate yq --input-format json --output-format yaml --split-exp "\"failure.gen.go\"" --from-file failure.yq ../api/hq-controller.openapi.json
func Class(err error) Failure {
	switch {
	case err == nil:
		return ""
	case errors.Is(err, ErrConfig), errors.Is(err, connect.ErrEndpoint), errors.Is(err, connect.ErrPort), errors.Is(err, project.ErrRegistry):
		return RenderFailureConfig
	case errors.Is(err, install.ErrBusy):
		return RenderFailureBusy
	case errors.Is(err, install.ErrHost):
		return RenderFailureHost
	case errors.Is(err, connect.ErrDenied):
		return RenderFailureConnectDenied
	case errors.Is(err, connect.ErrUnavailable), errors.Is(err, ErrChanging):
		return RenderFailureConnectUnavailable
	case errors.Is(err, connect.ErrResponse), errors.Is(err, connect.ErrRedirect),
		errors.Is(err, connect.ErrNotLoopback), errors.Is(err, connect.ErrIdentifier):
		return RenderFailureConnectResponse
	case errors.Is(err, project.ErrContent):
		return RenderFailureContent
	case errors.Is(err, ErrUnhealthy):
		return RenderFailureWebUnhealthy
	}
	return RenderFailureInternal
}

// Result is what a run did.
type Result struct {
	// Outcome is "current" when the vault and the installed files were
	// unchanged, "rendered" after a full read.
	Outcome string
	// Changed reports whether any installed file changed; WebChanged whether
	// the application environment did; Restarted whether the web container was
	// restarted for it.
	Changed, WebChanged, Restarted bool
}

// Runner is one renderer.
type Runner struct {
	Config Config
	Mounts install.MountChecker
	Web    Web
	Log    *slog.Logger
	Now    func() time.Time
	// Sleep is the Connect client's wait between attempts. It is clock.Sleep
	// outside a test; it stays a field because the render tests reach the Connect fake over real loopback, which a synctest bubble's
	// fake clock cannot hold.
	Sleep func(context.Context, time.Duration) error
	// PortFloor reads the lowest port any account may listen on
	// (net.ipv4.ip_unprivileged_port_start). The endpoint's port must be below
	// it, or "privileged" proves nothing about who answers.
	PortFloor func() (int, error)
	// open makes the Connect client for a test's in-process server; only
	// tests set it. Unset, the client is connect.New and nothing else.
	open func(endpoint string, token connect.Token) (*connect.Client, error)
	// fault fails the run at a named step; only tests set it.
	fault func(step string) error
}

func (r *Runner) at(step string) error {
	if r.fault == nil {
		return nil
	}
	return r.fault(step)
}

// privileged refuses a host where the endpoint's port is one any account may
// listen on: the port rule rests on the kernel reserving it for root.
func (r *Runner) privileged() error {
	port, err := connect.Port(r.Config.Endpoint)
	if err != nil {
		return err
	}
	if r.PortFloor == nil {
		return install.Refuse("Couldn't read net.ipv4.ip_unprivileged_port_start, so HQ can't tell whether only root can use the Connect port.")
	}
	floor, err := r.PortFloor()
	if err != nil {
		return install.Refuse("Couldn't read net.ipv4.ip_unprivileged_port_start, so HQ can't tell whether only root can use the Connect port.")
	}
	if port >= floor {
		return install.Refuse("Any account can listen on the Connect port on this server: net.ipv4.ip_unprivileged_port_start is " +
			strconv.Itoa(floor) + ", and the port must be below it.")
	}
	return nil
}

var credentialName = regexp.MustCompile(`^[A-Za-z0-9_][A-Za-z0-9_.-]{0,254}$`)

// credential reads one of the unit's credentials. Its bytes never leave this
// process by argument, environment, log line or error.
func (r *Runner) credential(name string) ([]byte, error) {
	if !filepath.IsAbs(r.Config.CredentialsDir) {
		return nil, RefuseConfig("CREDENTIALS_DIRECTORY is required: the token comes from the unit's credentials")
	}
	if !credentialName.MatchString(name) || name == "." || name == ".." {
		return nil, RefuseConfig("a credential name is required and must be a plain name")
	}
	// Root's alone to write. systemd shows a read it grants an account as the group's.
	data, err := ownfile.Read(filepath.Join(r.Config.CredentialsDir, name), r.Config.Layout.RootUID, 0o022, 64<<10)
	if err != nil {
		return nil, RefuseConfig("a credential could not be read")
	}
	return data, nil
}

func (r *Runner) validate() error {
	config := r.Config
	switch {
	case !config.connects():
		return nil
	case config.Vault == "":
		return RefuseConfig("SEVERINO_SECRETS_VAULT is required")
	case config.ConnectCredential == "":
		return RefuseConfig("SEVERINO_CONNECT_CREDENTIAL is required")
	case r.open == nil && connect.CheckEndpoint(config.Endpoint) != nil:
		return connect.CheckEndpoint(config.Endpoint)
	}
	return nil
}

func sameVersion(a, b *int) bool { return a != nil && b != nil && *a == *b }

// resolve finds the configured vault among those the token reaches, by
// identifier or by name, and refuses anything but exactly one.
func resolve(vaults []connectapi.Vault, configured string) (connectapi.Vault, error) {
	var found []connectapi.Vault
	for _, vault := range vaults {
		if (vault.Id != nil && *vault.Id == configured) || (vault.Name != nil && *vault.Name == configured) {
			found = append(found, vault)
		}
	}
	if len(found) != 1 || found[0].Id == nil || !connect.ValidID(*found[0].Id) {
		return connectapi.Vault{}, &connect.Error{Op: "resolve vault", Class: connect.ErrResponse, Detail: "exactly one vault must have that name or ID"}
	}
	return found[0], nil
}

// read is one consistent read of the vault: every active item in full,
// bracketed by the vault's content version. A vault edited mid-read is read
// again, so the files installed never mix two states of it.
func (r *Runner) read(ctx context.Context, client *connect.Client, id string) (connectapi.Vault, []connectapi.FullItem, error) {
	for range 3 {
		before, err := client.Vault(ctx, id)
		if err != nil {
			return before, nil, err
		}
		listing, err := client.Items(ctx, id)
		if err != nil {
			return before, nil, err
		}
		items := make([]connectapi.FullItem, 0, len(listing))
		stable := true
		for _, listed := range listing {
			// An archived or deleted item is one the operator retired.
			if listed.State != nil && *listed.State != "" {
				continue
			}
			item, err := client.Item(ctx, id, *listed.Id)
			if err != nil {
				return before, nil, err
			}
			if listed.Version != nil && item.Version != nil && *listed.Version != *item.Version {
				stable = false
				break
			}
			learnConcealed(item)
			items = append(items, item)
		}
		after, err := client.Vault(ctx, id)
		if err != nil {
			return before, nil, err
		}
		unversioned := before.ContentVersion == nil && after.ContentVersion == nil
		if stable && (unversioned || sameVersion(before.ContentVersion, after.ContentVersion)) {
			return after, items, nil
		}
	}
	return connectapi.Vault{}, nil, ErrChanging
}

// learnConcealed learns the value of each field 1Password conceals, so no
// log line of the renderer carries one (mask.Learn).
func learnConcealed(item connectapi.FullItem) {
	if item.Fields == nil {
		return
	}
	for _, field := range *item.Fields {
		if field.Value != nil && (field.Type == connectapi.CONCEALED || field.Type == connectapi.OTP) {
			mask.Learn(*field.Value)
		}
	}
}

func (r *Runner) inputs(salt string, registry []byte) string {
	config := r.Config
	// The document's version is an input: a renderer that writes another
	// format never takes an older render for a current one. The registry is one
	// too.
	return digest(salt, []byte("hq-secrets/1"), registry, []byte(config.Vault), []byte(config.EnvItem),
		[]byte(config.Layout.RuntimeDir), []byte(config.Layout.WebDir),
		[]byte(strconv.Itoa(connections.SchemaVersion)), []byte(strings.Join(config.HostSettings, " ")))
}

// Run renders once. It returns after the lock is released and the staging
// directory is gone, whatever happened.
func (r *Runner) Run(ctx context.Context) (Result, error) {
	if err := r.validate(); err != nil {
		return Result{}, err
	}
	if r.open == nil && r.Config.connects() {
		if err := r.privileged(); err != nil {
			return Result{}, err
		}
	}
	// The host first: nothing is read from Connect onto a directory that could
	// reach a disk.
	tree, err := install.Open(r.Config.Layout, r.Mounts)
	if err != nil {
		return Result{}, err
	}
	defer tree.Close()
	unlock, err := tree.Lock(ctx)
	if err != nil {
		return Result{}, err
	}
	defer unlock()

	status := secretstatus.Status{SchemaVersion: secretstatus.SchemaVersion}
	if data, ok := install.Read(tree.Runtime(), secretstatus.Name, r.Config.Layout.RootUID, 0o644); ok {
		if previous, err := secretstatus.Decode(data); err == nil {
			status = previous
		}
	}
	result, err := r.render(ctx, tree, &status)
	// Whatever the render did, a container that has not loaded the installed
	// environment is restarted now: after a failure, on an unchanged vault,
	// and again every run until it comes back healthy.
	if settleErr := r.settle(ctx, tree, &result); err == nil {
		err = settleErr
	}
	status.LastAttempt = secretstatus.Attempt{At: r.Now().UTC(), Outcome: result.Outcome, Failure: string(Class(err))}
	if err != nil {
		status.LastAttempt.Outcome = secretstatus.OutcomeFailed
	}
	if data, marshalErr := json.Marshal(status); marshalErr != nil || tree.WriteAtomic(secretstatus.Name, append(data, '\n'), 0o644) != nil {
		r.Log.Warn("the status document could not be written", slog.String("event", "secrets.status.unwritten"))
	}
	return result, err
}

// source is what one run read to render from.
type source struct {
	items []connectapi.FullItem
	// vault is as Connect described it when it was read, nil on a host that
	// keeps its connections itself.
	vault *connectapi.Vault
	// current is whether nothing changed since the last render, so no item was
	// read.
	current bool
}

// fromHost reads the connections this host keeps, which systemd decrypted into
// the unit's credentials: each one, or none where any does not read. The
// directory is whole, since systemd starts no renderer whose file does not
// decrypt, so one that is empty says the host keeps none.
func (r *Runner) fromHost(registry project.Registry) (source, error) {
	if r.Config.CredentialsDir == "" {
		return source{}, nil
	}
	entries, err := os.ReadDir(r.Config.CredentialsDir)
	if err != nil {
		return source{}, RefuseConfig("the unit's credentials could not be read")
	}
	var found source
	for _, entry := range entries {
		ref, ok := project.KeptRef(entry.Name())
		if !ok {
			continue
		}
		data, err := r.credential(entry.Name())
		if err != nil {
			return source{}, err
		}
		kept, err := project.ReadKept(ref, data)
		if err != nil {
			return source{}, err
		}
		items, err := kept.Items(registry, ref)
		if err != nil {
			return source{}, err
		}
		for _, item := range items {
			learnConcealed(item)
		}
		found.items = append(found.items, items...)
	}
	return found, nil
}

// settled is Connect's health once its sync is active: after a start of its
// own it knows nothing of it yet, then waits for the first request's token, and
// says so for some seconds after it answered that request. What it says by the
// last look is how it stands, which is what HQ is then told.
func (r *Runner) settled(ctx context.Context, client *connect.Client) (connect.Health, error) {
	for look := 1; ; look++ {
		health, err := client.Health(ctx)
		starts := slices.ContainsFunc(health.Dependencies, func(each connectapi.ServiceDependency) bool {
			return secretstatus.Word(each.Service) == "sync" && secretstatus.Word(each.Status) != "ACTIVE"
		})
		if err != nil || !starts || look == 10 || r.Sleep(ctx, time.Second) != nil {
			return health, err
		}
	}
}

// fromVault reads the vault through Connect, unless it and every installed
// file are as the last full read left them.
func (r *Runner) fromVault(ctx context.Context, tree *install.Tree, status *secretstatus.Status, registryBytes []byte) (source, error) {
	config := r.Config
	raw, err := r.credential(config.ConnectCredential)
	if err != nil {
		return source{}, err
	}
	token, err := connect.NewToken(raw)
	if err != nil {
		return source{}, RefuseConfig(err.Error())
	}
	open := connect.New
	if r.open != nil {
		open = r.open
	}
	client, err := open(config.Endpoint, token)
	if err != nil {
		return source{}, err
	}
	client.Sleep = r.Sleep

	connectCtx, cancel := context.WithTimeout(ctx, config.ConnectTimeout)
	defer cancel()
	// Prove the endpoint and the token before anything else is asked of it.
	vaults, attempts, err := client.WaitReady(connectCtx)
	if health, healthErr := r.settled(connectCtx, client); healthErr == nil {
		status.Connect = connectStatus(health, r.Now().UTC())
	}
	if err != nil {
		return source{}, err
	}
	if attempts > 1 {
		r.Log.Info("Connect answered after retries", slog.String("event", "secrets.connect.ready"), slog.Int("attempts", attempts))
	}
	vault, err := resolve(vaults, config.Vault)
	if err != nil {
		return source{}, err
	}

	// An unchanged vault is not re-read item by item every hour, as long as
	// every installed file is still the one the last full read installed.
	if last, ok := r.loadState(tree); ok && vault.ContentVersion != nil &&
		last.VaultID == *vault.Id && last.ContentVersion == *vault.ContentVersion &&
		((last.AttributeVersion == nil && vault.AttributeVersion == nil) || sameVersion(last.AttributeVersion, vault.AttributeVersion)) &&
		last.Inputs == r.inputs(last.Salt, registryBytes) &&
		r.Now().Sub(last.RenderedAt) < config.FullEvery && r.Now().After(last.RenderedAt.Add(-time.Minute)) &&
		!r.pendingUnreadable(tree) && r.intact(tree, last) {
		status.LastSuccess = &secretstatus.Success{At: r.Now().UTC(), RenderedAt: last.RenderedAt, ContentVersion: vault.ContentVersion,
			AttributeVersion: vault.AttributeVersion, Counts: last.Counts}
		r.Log.Info("Severino HQ secrets are current.", slog.String("event", "secrets.render.current"),
			slog.Int("content_version", *vault.ContentVersion))
		return source{current: true}, nil
	}
	read, items, err := r.read(connectCtx, client, *vault.Id)
	read.Id = vault.Id
	return source{items: items, vault: &read}, err
}

func (r *Runner) render(ctx context.Context, tree *install.Tree, status *secretstatus.Status) (Result, error) {
	config := r.Config
	registryBytes, err := os.ReadFile(config.RegistryPath)
	if err != nil {
		return Result{}, RefuseConfig("the connection registry could not be read")
	}
	registry, err := project.ParseRegistry(registryBytes)
	if err != nil {
		return Result{}, err
	}
	input := project.Input{Registry: registry, EnvItem: config.EnvItem, HostSettings: config.HostSettings}
	var from source
	if config.connects() {
		from, err = r.fromVault(ctx, tree, status, registryBytes)
	} else {
		status.Connect = nil
		from, err = r.fromHost(registry)
	}
	if err != nil {
		return Result{}, err
	}
	if from.current {
		return Result{Outcome: secretstatus.OutcomeCurrent}, nil
	}
	input.Items = from.items
	if from.vault != nil {
		input.HoldsConnections = holdsConnections(tree, config.Layout.RootUID)
		input.Vault = project.Vault{Configured: config.Vault, ID: *from.vault.Id, Name: project.Text(from.vault.Name)}
	}
	out, err := project.Project(input)
	if err != nil {
		return Result{}, err
	}

	// Retrieval and validation are complete. Stage what is renamed into place;
	// only then is anything installed touched.
	layout := config.Layout
	var encoded []byte
	stage, err := tree.NewStage()
	if err != nil {
		return Result{}, err
	}
	defer stage.Close()
	if out.Withheld == nil {
		if encoded, err = stageController(stage, out, layout); err != nil {
			return Result{}, err
		}
	}
	if err := r.at("staged"); err != nil {
		return Result{}, err
	}

	// A changed environment is tried before it replaces one, and before the
	// lock below, which the launcher would wait on meanwhile.
	current, ok := install.Read(tree.Web(), install.AppEnvName, layout.WebUID, 0o400)
	differs := !ok || !bytes.Equal(current, out.AppEnv)
	if _, err := tree.Web().Lstat(install.AppEnvName); err == nil && differs {
		if err := stage.Write("web-env", out.AppEnv, layout.WebUID, layout.WebGID, 0o400); err != nil {
			return Result{}, err
		}
		if err := r.Web.Try(ctx, stage.Path("web-env")); err != nil {
			return Result{}, err
		}
	}

	result := Result{Outcome: secretstatus.OutcomeRendered}
	// Every installed file changes under the lock the launcher copies them
	// with. Taken before anything is touched, so a launcher that holds it
	// longer than the wait leaves this run with nothing half done.
	unlock, err := tree.LockSSH(ctx)
	if err != nil {
		return result, err
	}
	defer unlock()
	// The restart is owed from before the environment is replaced until the
	// container is healthy on it. A run that dies in between leaves the mark,
	// and the next run, finding the file already equal, still restarts.
	_, owed, _ := r.pending(tree)
	if differs || owed {
		if err := r.markPending(tree, out.AppEnv); err != nil {
			return result, err
		}
	}
	if err := r.at("marked"); err != nil {
		return result, err
	}
	if differs {
		if err := tree.WriteAppEnv(out.AppEnv); err != nil {
			return result, err
		}
	}
	result.WebChanged, result.Changed = differs, differs
	if err := r.at("web-env"); err != nil {
		return result, err
	}
	// The application environment is installed; the connections it came with
	// are not. No state is saved, so the next run reads the vault in full again
	// and refuses again until the vault holds connections.
	if out.Withheld != nil {
		return result, out.Withheld
	}

	controllerChanged, err := r.installController(ctx, tree, stage, encoded, out)
	result.Changed = result.Changed || controllerChanged
	if err != nil {
		return result, err
	}
	if err := r.at("controller"); err != nil {
		return result, err
	}

	// Read every installed file back: the state records what is there, not
	// what was meant to be.
	salt := rand.Text()
	next := state{SchemaVersion: stateSchemaVersion, RenderedAt: r.Now().UTC(), Salt: salt, Inputs: r.inputs(salt, registryBytes),
		Counts: secretstatus.Counts{ItemsRead: len(from.items), Connections: len(out.Document.Connections), AppVariables: out.AppVariables,
			Identities: out.Identities, SigningKeys: out.SigningKeys}}
	type target struct {
		dir, name string
		uid       int
		mode      os.FileMode
	}
	targets := []target{{"web", install.AppEnvName, layout.WebUID, 0o400}, {"runtime", install.ConnectionsName, layout.RootUID, 0o400}}
	for _, file := range out.SSH {
		targets = append(targets, target{"runtime", install.SSHDirName + "/" + file.Name, layout.RootUID, file.Mode})
	}
	for _, each := range targets {
		recorded, ok := r.record(tree, salt, each.dir, each.name, each.uid, each.mode)
		if !ok {
			return result, errNotRenderers
		}
		next.Files = append(next.Files, recorded)
	}
	success := &secretstatus.Success{At: next.RenderedAt, RenderedAt: next.RenderedAt, Counts: next.Counts}
	if read := from.vault; read != nil {
		success.ContentVersion, success.AttributeVersion = read.ContentVersion, read.AttributeVersion
	}
	if success.ContentVersion != nil {
		next.VaultID, next.ContentVersion, next.AttributeVersion = *from.vault.Id, *success.ContentVersion, success.AttributeVersion
		if err := r.saveState(tree, next); err != nil {
			return result, err
		}
	}
	if err := r.at("state"); err != nil {
		return result, err
	}
	status.LastSuccess = success
	r.Log.Info("Severino HQ secrets rendered.", slog.String("event", "secrets.render.installed"),
		slog.Bool("changed", result.Changed), slog.Bool("web_changed", result.WebChanged),
		slog.Int("items_read", next.Counts.ItemsRead), slog.Int("connections", next.Counts.Connections),
		slog.Int("app_variables", next.Counts.AppVariables), slog.Int("identities", next.Counts.Identities),
		slog.Int("signing_keys", next.Counts.SigningKeys))
	return result, nil
}

// holdsConnections reports whether the installed connections document holds a
// connection, or cannot be shown not to: one that is there but is not the
// renderer's own, or does not read, counts as holding some. Only a document
// known to be absent or empty lets a read that resolves none replace it.
func holdsConnections(tree *install.Tree, uid int) bool {
	data, ok := install.Read(tree.Runtime(), install.ConnectionsName, uid, 0o400)
	if !ok {
		_, err := tree.Runtime().Lstat(install.ConnectionsName)
		return !errors.Is(err, fs.ErrNotExist)
	}
	document, err := connections.Decode(data)
	return err != nil || len(document.Connections) > 0
}

// stageController encodes the connections document and stages it with the
// identities, beside the runtime directory they are renamed into.
func stageController(stage *install.Stage, out project.Output, layout install.Layout) ([]byte, error) {
	encoded, err := out.Document.Encode()
	if err != nil {
		return nil, err
	}
	if err := stage.Write("connections", encoded, layout.RootUID, layout.RootGID, 0o400); err != nil {
		return nil, err
	}
	if err := stage.Mkdir(install.SSHDirName); err != nil {
		return nil, err
	}
	for _, file := range out.SSH {
		if err := stage.Write(install.SSHDirName+"/"+file.Name, file.Data, layout.RootUID, layout.RootGID, file.Mode); err != nil {
			return nil, err
		}
	}
	return encoded, nil
}

// installController moves the connections document and the identities into
// place as one generation. The caller holds the lock the launcher reads them
// with, so the listener's restart is queued before its document is in place
// and still reads it: no run ends with a changed document the listener was not
// restarted for.
func (r *Runner) installController(ctx context.Context, tree *install.Tree, stage *install.Stage, encoded []byte, out project.Output) (bool, error) {
	current, ok := install.Read(tree.Runtime(), install.ConnectionsName, r.Config.Layout.RootUID, 0o400)
	if (!ok || !bytes.Equal(current, encoded)) && r.Web.Relisten(ctx) != nil {
		return false, errNotQueued
	}
	changed, err := stage.Rename("connections", install.ConnectionsName, encoded, 0o400, nil)
	if err != nil {
		return changed, err
	}
	if err := tree.EnsureSSHDir(); err != nil {
		return changed, err
	}
	wanted := map[string]bool{}
	for _, file := range out.SSH {
		name := install.SSHDirName + "/" + file.Name
		wanted[file.Name] = true
		moved, err := stage.Rename(name, name, file.Data, file.Mode, file.Same)
		changed = changed || moved
		if err != nil {
			return changed, err
		}
	}
	pruned, err := tree.PruneSSH(wanted)
	return changed || pruned, err
}
