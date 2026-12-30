package host

import (
	"bufio"
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"time"

	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/internal/atomicfile"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"github.com/joeseverino/severino-hq/controller/internal/mask"
	"github.com/joeseverino/severino-hq/controller/runtime"
	"github.com/joeseverino/severino-hq/controller/secrets/connectapi"
	"github.com/joeseverino/severino-hq/controller/secrets/project"
)

// A host whose configuration names no 1Password Connect keeps its connections
// in project.KeptDir, one file each, which `hq-host connect` writes and the
// renderer's unit has systemd decrypt for it. Its security properties:
//   - Who may read a file: root alone, by the directory's mode and the file's.
//     What it holds is encrypted all the same, with a key of this machine, so
//     a copy of the file opens nowhere else.
//   - What a stolen disk opens: on a machine with a TPM, nothing, since
//     systemd's key is made of a file on the disk and of what that TPM alone
//     opens. On one without, everything: the file
//     (/var/lib/systemd/credential.secret) is the whole key and on the same
//     disk, so only the disk's own encryption protects it.
//   - The TPM asks nothing of the boot (an empty --tpm2-pcrs=): one bound to
//     what booted would refuse the files after an update to the firmware or
//     the boot loader, and the disk's encryption is what guards that. So
//     whoever can start another system on this machine, with this disk
//     readable, opens them.
//   - Root on the running host reads every one: it asks systemd as this does.
//   - A web process taken over gains nothing. Its container is lent neither the
//     directory, the key nor the TPM, and no page or API of HQ takes a secret
//     to store: this command is the only way one gets in.
//   - A file names its connection inside its encryption (--name=), so one
//     renamed or copied over another is refused.
//   - A secret is typed with no echo or read from stdin. It is in no
//     argument, variable or log line, and no file but the one in the
//     renderer's memory-backed directory that the provider is asked with. The
//     container that asks is on the host's network, so HQ's port answers it
//     as it does any program here. It is lent no socket or token of HQ's.
//   - systemd starts no renderer when one file does not decrypt, so HQ keeps
//     what it last rendered, and Kept names the file, which systemd does not.
//   - An archive holds what each file does and HQ's signing key, inside its
//     own encryption (Backup): who has an archive and its age identity has
//     every credential HQ does.
//   - Disconnect removes the file. The credential still works at its provider,
//     and is in every archive made while it was kept, until it is revoked
//     there.

// Operator is who runs `hq-host connect`.
type Operator struct {
	// Ask puts a question on the terminal and reads its one-line answer, with
	// no echo where hidden. It is nil where stdin is no terminal, and Piped is
	// then what stdin holds: the secret alone.
	Ask   func(ctx context.Context, question string, hidden bool) (string, error)
	Piped io.Reader
}

// Restores asks whether to go on with a restore, once out says what it means:
// the person types the word, or stdin holds it.
func (o Operator) Restores(ctx context.Context, out io.Writer) func(asked string) bool {
	return func(asked string) bool {
		fmt.Fprintln(out, asked)
		var answer string
		if o.Ask != nil {
			answer, _ = o.Ask(ctx, "Type restore to go on: ", false)
		} else {
			answer, _ = bufio.NewReader(o.Piped).ReadString('\n')
		}
		return strings.TrimSpace(answer) == "restore"
	}
}

// What an operator may say of a connection beside its settings: its name in
// HQ, and whether HQ may change things through it.
const (
	namedRef     = "connection_ref"
	namedManages = "manages"
)

// connectBound is the longest a provider is given to answer.
const connectBound = 2 * time.Minute

// Connect keeps the connection an operator gives for provider, once the
// provider takes its credential: given is each setting said on the command
// line, as name=value, and operator is asked for the rest. One that is kept
// already keeps every setting that is not said again. A Caddy with no server
// named is this server's own, which is set up for it (ownLogin).
func (c *Controller) Connect(ctx context.Context, operator Operator, provider string, given []string) error {
	registry, err := c.keeps()
	if err != nil {
		return err
	}
	declared, known := registry.Providers[provider]
	if !known {
		return fmt.Errorf("HQ can't connect to %q. Choose one of: %s", provider, strings.Join(slices.Sorted(maps.Keys(registry.Providers)), ", "))
	}
	said, err := saidOf(registry, provider, given)
	if err != nil {
		return err
	}
	kept, _, err := c.kept(ctx)
	if err != nil {
		return err
	}
	own, err := c.ownLogin(ctx, operator, kept, said)
	if err != nil {
		return err
	}
	ref := cmp.Or(said[namedRef], provider)
	undone := func(err error) error { return fmt.Errorf("%w. Nothing was changed", err) }
	if own != nil {
		ref, operator = own.name, Operator{Piped: strings.NewReader(own.key)}
		undone = func(err error) error { return c.withdraw(ctx, own, err) }
	}
	if !connections.ValidRef(ref) {
		return errors.New(namedRef + " can only have letters, digits, dots, dashes and underscores")
	}
	wanted, again := kept[ref]
	if again && wanted.Provider != provider {
		return fmt.Errorf("the name %s is taken by a connection to %s: choose another with %s=NAME", ref, wanted.Provider, namedRef)
	}
	if !again {
		wanted = project.Kept{Provider: provider, Settings: map[string]string{}}
	} else if err := unnamed(registry, wanted, ref, said); err != nil {
		return err
	}
	if manages, ok := said[namedManages]; ok {
		wanted.Manages = manages == "yes"
	}
	if err := operator.fill(ctx, registry, wanted, said); err != nil {
		return err
	}
	kept[ref] = wanted
	alone, err := rendering(registry, map[string]project.Kept{ref: wanted})
	if err != nil {
		return err
	}
	// Beside the others, for what only the whole document says: two logins
	// that reach one machine as one privilege.
	if _, err := rendering(registry, kept); err != nil {
		return err
	}
	if own != nil {
		if err := c.admit(ctx, own); err != nil {
			return undone(err)
		}
	}
	answer, err := c.try(ctx, declared.Label, alone)
	if err != nil {
		return undone(err)
	}
	fmt.Fprintln(c.Out, answer)
	if err := c.keep(ctx, c.KeptDir, ref, wanted); err != nil {
		return undone(err)
	}
	fmt.Fprintf(c.Out, "%s is connected as %s.\n", declared.Label, ref)
	return c.reread(ctx)
}

// Disconnect forgets the connection ref names, one that does not open
// included.
func (c *Controller) Disconnect(ctx context.Context, ref string) error {
	registry, err := c.keeps()
	if err != nil {
		return err
	}
	kept, damaged, err := c.kept(ctx)
	if err != nil {
		return err
	}
	if refs := slices.Concat(slices.Sorted(maps.Keys(kept)), slices.Sorted(maps.Keys(damaged))); !slices.Contains(refs, ref) {
		return fmt.Errorf("there is no connection called %q. Connections here: %s", ref, cmp.Or(strings.Join(refs, ", "), "none"))
	}
	if err := os.Remove(filepath.Join(c.KeptDir, ref)); err != nil {
		return err
	}
	at := cmp.Or(registry.Providers[kept[ref].Provider].Label, "its provider")
	fmt.Fprintf(c.Out, "%s is disconnected. Its credential still works at %s until you revoke it there.\n", ref, at)
	if err := c.reread(ctx); err != nil {
		return err
	}
	fmt.Fprintf(c.Out, "After that, press Stop tracking on %s in Notifications.\n", ref)
	return nil
}

// reread has the renderer read what the host now keeps, and HQ the
// connections, by the way in a script on this host has. HQ reads them on its
// next pass where it does not answer.
func (c *Controller) reread(ctx context.Context) error {
	if err := c.run(ctx, "systemctl", "restart", SecretsUnit); err != nil {
		_, damaged, _ := c.kept(ctx)
		return errors.Join(fmt.Errorf("HQ couldn't load its connections: %w", err), c.unopened(damaged))
	}
	const read = `{"tool":"execute_capability","arguments":{"name":"infrastructure.controller.refresh","payload":{"every_connection":true}}}`
	when := "HQ is reading its connections now."
	if err := c.feed(ctx, []byte(read), "docker", "exec", "--interactive", hostcore.Container, "python", "manage.py", "hq_call"); err != nil {
		when = "HQ will read its connections at its next check."
	}
	fmt.Fprintln(c.Out, when)
	return nil
}

// Kept says each connection this host keeps, and fails naming each file that
// does not open. The renderer's unit runs it when systemd could not start the
// renderer.
func (c *Controller) Kept(ctx context.Context) error {
	registry, err := c.keeps()
	if err != nil {
		return err
	}
	kept, damaged, err := c.kept(ctx)
	if err != nil {
		return err
	}
	if len(kept)+len(damaged) == 0 {
		fmt.Fprintln(c.Out, "There are no connections yet. Add one: sudo hq-host connect PROVIDER, where PROVIDER is one of "+
			strings.Join(slices.Sorted(maps.Keys(registry.Providers)), ", ")+".")
	}
	for _, ref := range slices.Sorted(maps.Keys(kept)) {
		does := "HQ can only read"
		if kept[ref].Manages {
			does = "HQ can read and make changes"
		}
		fmt.Fprintf(c.Out, "%s: %s. %s.\n", ref, cmp.Or(registry.Providers[kept[ref].Provider].Label, kept[ref].Provider), does)
	}
	return c.unopened(damaged)
}

// unopened names each kept file that does not open, why, and what puts it right.
func (m *Machine) unopened(damaged map[string]error) error {
	registry, _ := m.registry()
	var errs []error
	for _, ref := range slices.Sorted(maps.Keys(damaged)) {
		again := "PROVIDER " + namedRef + "=" + ref
		if _, own := registry.Providers[ref]; own {
			again = ref
		}
		errs = append(errs, fmt.Errorf("%s is unreadable on this server (%w). Until you fix or remove it, HQ keeps using the connections it last loaded, even any you disconnected since. Connect it again: sudo hq-host connect %s",
			filepath.Join(m.KeptDir, ref), damaged[ref], again))
	}
	return errors.Join(errs...)
}

// registry is the release's, which says what a connection for each provider is.
func (m *Machine) registry() (project.Registry, error) {
	data, err := os.ReadFile(filepath.Join(m.Lib, project.RegistryFile))
	if err != nil {
		return project.Registry{}, err
	}
	return project.ParseRegistry(data)
}

// keeps is the release's registry, for a host that keeps its connections
// itself. One that reads them from 1Password is refused, so no host has both.
func (c *Controller) keeps() (project.Registry, error) {
	config, err := LoadConfig(c.HostConfig)
	if err != nil {
		return project.Registry{}, err
	}
	if config.Connect != nil {
		return project.Registry{}, fmt.Errorf("this server reads its connections from its 1Password vault (connect in %s): add or remove an item there", c.HostConfig)
	}
	return c.registry()
}

// saidOf is each name=value of given, refusing what the provider does not
// take and any secret, which an argument would show to every process here.
func saidOf(registry project.Registry, provider string, given []string) (map[string]string, error) {
	takes := []string{namedRef, namedManages}
	entries := map[string]project.Entry{}
	for _, setting := range registry.Settings(provider) {
		entries[setting.Name] = setting.Entry
		if !setting.Secret && !setting.Key {
			takes = append(takes, setting.Name)
		}
	}
	said := map[string]string{}
	for _, each := range given {
		name, value, _ := strings.Cut(each, "=")
		_, twice := said[name]
		switch entry := entries[name]; {
		case entry.Secret || entry.Key:
			return nil, fmt.Errorf("%s is a secret, and other programs can see a command line: leave it out and you'll be asked for it", name)
		case !slices.Contains(takes, name):
			return nil, fmt.Errorf("%s has no setting %q. Its settings, each as NAME=VALUE: %s", provider, name, strings.Join(takes, ", "))
		case twice || value == "":
			return nil, fmt.Errorf("%s is empty or given twice", name)
		case name == namedManages && value != "yes" && value != "no":
			return nil, errors.New(namedManages + " must be yes or no")
		}
		said[name] = value
	}
	return said, nil
}

// unnamed refuses to change a setting of the connection ref names, kept
// already, where the operator did not name it: another server or account of a
// provider's takes the same name when none is given.
func unnamed(registry project.Registry, kept project.Kept, ref string, said map[string]string) error {
	for _, setting := range registry.Settings(kept.Provider) {
		given, held := said[setting.Name], kept.Settings[setting.Variable]
		if said[namedRef] == "" && given != "" && held != "" && given != held {
			return fmt.Errorf("%[1]s is already connected, with a different %[2]s. To add another, use %[3]s=NAME. To change this one, use %[3]s=%[1]s", ref, setting.Name, namedRef)
		}
	}
	return nil
}

// fill gives wanted each setting said, and asks for what it still lacks: each
// one its provider requires, and each secret, which is asked for every time so
// a new one has a way in. No answer keeps the secret it has, and leaves out
// one the provider can do without, which a pipe never carries.
func (o Operator) fill(ctx context.Context, registry project.Registry, wanted project.Kept, said map[string]string) error {
	declared := registry.Providers[wanted.Provider]
	settings := wanted.Settings
	missing := []string{}
	for _, setting := range registry.Settings(wanted.Provider) {
		held := cmp.Or(said[setting.Name], settings[setting.Variable])
		if setting.Variable == "URL" {
			held = cmp.Or(held, declared.Address)
		}
		secret := setting.Secret || setting.Key
		if setting.Optional && (!secret || o.Ask == nil) || held != "" && !secret {
			if held != "" {
				settings[setting.Variable] = held
			}
			continue
		}
		question := fmt.Sprintf("%s %s", declared.Label, setting.Name)
		if held != "" {
			question += " (Enter keeps the current one)"
		} else if setting.Optional {
			question += " (Enter skips it)"
		}
		answer := ""
		var err error
		switch {
		case o.Ask == nil && secret:
			var piped []byte
			piped, err = io.ReadAll(io.LimitReader(o.Piped, 64<<10))
			answer = string(piped)
		case o.Ask != nil && !setting.Key:
			answer, err = o.Ask(ctx, question+": ", secret)
		}
		if err != nil {
			return err
		}
		answer = cmp.Or(strings.TrimSpace(answer), held)
		if secret {
			mask.Learn(answer)
		}
		switch {
		case answer != "":
			settings[setting.Variable] = answer
		case setting.Optional:
		case setting.Key:
			return fmt.Errorf("%s is a private key: run this again with < FILE at the end", setting.Name)
		case secret:
			return fmt.Errorf("%s is empty", setting.Name)
		default:
			missing = append(missing, setting.Name+"=VALUE")
		}
	}
	if len(missing) > 0 {
		return fmt.Errorf("%s also needs %s", wanted.Provider, strings.Join(missing, " "))
	}
	return nil
}

// kept opens each connection this host keeps: those that read, and why each
// of the others does not.
func (m *Machine) kept(ctx context.Context) (kept map[string]project.Kept, damaged map[string]error, err error) {
	entries, err := os.ReadDir(m.KeptDir)
	if errors.Is(err, fs.ErrNotExist) {
		return nil, nil, errors.New("this server isn't set up for connections yet: run sudo hq-host install")
	}
	if err != nil {
		return nil, nil, err
	}
	kept, damaged = map[string]project.Kept{}, map[string]error{}
	for _, entry := range entries {
		ref := entry.Name()
		// As systemd reads the directory: a write cut short left a hidden file.
		if !entry.Type().IsRegular() || strings.HasPrefix(ref, ".") {
			continue
		}
		var found project.Kept
		data, err := m.Command(ctx, "systemd-creds", "decrypt", "--name="+project.KeptName(ref), filepath.Join(m.KeptDir, ref), "-").Said()
		if ctx.Err() != nil {
			return nil, nil, ctx.Err()
		}
		if err == nil {
			found, err = project.ReadKept(ref, []byte(data))
		}
		if err != nil {
			damaged[ref] = err
			continue
		}
		kept[ref] = found
	}
	return kept, damaged, nil
}

// keep writes the connection's file in dir, encrypted for this machine, over
// the one it had.
func (m *Machine) keep(ctx context.Context, dir, ref string, kept project.Kept) error {
	data, err := json.Marshal(kept)
	if err != nil {
		return err
	}
	command := m.Command(ctx, "systemd-creds", "encrypt", "--name="+project.KeptName(ref), "--tpm2-pcrs=", "-", "-")
	hostcore.Feed(command.Cmd, data)
	sealed, err := command.Said()
	if err != nil {
		return fmt.Errorf("couldn't encrypt %s: %w", ref, err)
	}
	return atomicfile.WriteFile(filepath.Join(dir, ref), []byte(sealed), 0o600)
}

// rendering is what the renderer would make of the connections kept.
func rendering(registry project.Registry, kept map[string]project.Kept) (project.Output, error) {
	var all []connectapi.FullItem
	for ref, each := range kept {
		items, err := each.Items(registry, ref)
		if err != nil {
			return project.Output{}, err
		}
		all = append(all, items...)
	}
	return project.Project(project.Input{Registry: registry, Items: all})
}

// try asks the provider label names whether it takes the one connection of
// rendered, in a container of the release's controller that is given nothing
// else, HQ's bridge included, and answers what it said.
func (c *Controller) try(ctx context.Context, label string, rendered project.Output) (string, error) {
	if err := c.Mounted(c.SecretDir); err != nil {
		return "", err
	}
	run, err := os.MkdirTemp(c.SecretDir, "run.")
	if err != nil {
		return "", err
	}
	defer os.RemoveAll(run)
	document, err := rendered.Document.Encode()
	if err != nil {
		return "", err
	}
	if err := errors.Join(os.Mkdir(filepath.Join(run, "ssh"), 0o700), os.WriteFile(filepath.Join(run, "connections.json"), document, 0o400)); err != nil {
		return "", err
	}
	for _, file := range rendered.SSH {
		if err := os.WriteFile(filepath.Join(run, "ssh", file.Name), file.Data, file.Mode); err != nil {
			return "", err
		}
	}
	if err := c.ownTree(run); err != nil {
		return "", err
	}
	released, err := os.ReadFile(c.ReleasePath())
	if err != nil {
		return "", err
	}
	image, err := Pinned(strings.TrimSpace(string(released)))
	if err != nil {
		return "", err
	}
	own := c.beginRun()
	defer own.end()
	box := c.passContainer(fresh("connect"), image, run)
	box.role, box.label = "controller", own.label()
	box.args = []string{"try"}
	box.lendOp(c.LookPath)
	ctx, cancel := context.WithTimeout(ctx, connectBound)
	defer cancel()
	// It exits failing where the provider refused, having said why.
	said, ended := c.docker(ctx, box).Said()
	var answer struct {
		runtime.ProbePassOutput
		// Message is why it asked nothing.
		Message string `json:"message"`
	}
	if err := json.Unmarshal([]byte(said), &answer); err != nil || len(answer.Connections) != 1 {
		if answer.Message != "" {
			ended = errors.New(answer.Message)
		}
		return "", fmt.Errorf("couldn't test %s: %w", label, cmp.Or(ended, errors.New("the controller did not answer")))
	}
	found := answer.Connections[0]
	switch {
	case !found.OK:
		return "", fmt.Errorf("couldn't connect to %s: %s", label, strings.TrimRight(strings.TrimSpace(found.Detail+" "+found.Cause), "."))
	case !found.Probed:
		return "HQ can't test " + label + " yet. Connections will show if it works.", nil
	case found.Detail == "":
		return label + " works.", nil
	}
	return label + " works: " + strings.TrimRight(found.Detail, ".") + ".", nil
}
