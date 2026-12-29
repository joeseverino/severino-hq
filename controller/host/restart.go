package host

import (
	"cmp"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"time"

	"github.com/joeseverino/severino-hq/controller/internal/atomicfile"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
)

// restartTriggers is the key a unit names what else it reads at its start
// by: each file, or directory read whole, beside its definition and the
// files systemd hands it. It stands in [Unit], where NixOS writes its own of
// that name: systemd leaves an X- key in a unit's file to its readers
// (systemd.unit(5)), and systemd-run, which a rehearsal hands a [Service] to,
// refuses one (sandboxed).
const restartTriggers = "X-Restart-Triggers"

// startedDir is where each unit the setup keeps running has the digest of
// what it was last started on, beneath State.
const startedDir = "started"

// restartChanged restarts each socket and service of the release's that
// keeps running whose definition, or anything it reads at its start, differs
// from what it was last started on: its installed unit and drop-ins, and for
// a service each file its LoadCredential= and EnvironmentFile= name, and what
// its X-Restart-Triggers names. This is how a release, a rollback or a
// renewal reaches a running process, as NixOS restarts a unit whose triggers
// changed: systemd reads a unit's files on daemon-reload, and its process
// reads its own once, a socket's what it listens on (systemd.socket(5)).
// Sockets go first (restartSocket), so a service they start again starts on
// what it is now and is not restarted twice.
//
// A unit with no digest yet is restarted when it was running before since,
// when this setup began, since what it started on is unknown, and is
// otherwise recorded as it is. A oneshot reads what it needs at each run,
// and every release brings the web and its port onto its own definitions
// (Deployer.restartWeb), so none of them is restarted here.
func (m *Machine) restartChanged(ctx context.Context, since time.Time) error {
	shipped, err := Shipped(m.UnitDir())
	if err != nil {
		return err
	}
	installed, err := Shipped(m.Systemd)
	if err != nil {
		return err
	}
	dir := filepath.Join(m.State, startedDir)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	started := map[string]bool{}
	var errs []error
	for _, kind := range []string{".socket", ".service"} {
		for _, unit := range shipped {
			if !strings.HasSuffix(unit, kind) || strings.Contains(unit, "/") || strings.Contains(unit, "@.") ||
				!slices.Contains(installed, unit) ||
				unit == hostcore.WebUnit || unit == WebSocketUnit {
				continue
			}
			settings, err := unitSettings(m.Systemd, unit, installed)
			if err != nil {
				errs = append(errs, err)
				continue
			}
			if ends(settings, "[Service]", "Type") == "oneshot" {
				continue
			}
			digest, err := m.startDigest(unit, installed, settings)
			if err != nil {
				errs = append(errs, err)
				continue
			}
			stamp := filepath.Join(dir, unit)
			held, err := os.ReadFile(stamp)
			if err != nil && !errors.Is(err, fs.ErrNotExist) {
				errs = append(errs, err)
				continue
			}
			if string(held) == digest {
				continue
			}
			state, err := m.unit(ctx, unit)
			if err != nil {
				errs = append(errs, err)
				continue
			}
			if !started[unit] && state.up() && (len(held) > 0 || state.ActiveEnter.Before(since)) {
				if kind == ".socket" {
					err = m.restartSocket(ctx, unit, settings, started)
				} else {
					err = m.run(ctx, "systemctl", "try-restart", unit)
				}
				if err != nil {
					errs = append(errs, err)
					continue
				}
			}
			errs = append(errs, atomicfile.WriteFile(stamp, []byte(digest), 0o600))
		}
	}
	return errors.Join(errs...)
}

// restartSocket restarts socket, so it binds what its definition lists now,
// the service it starts stopped first and, when it was running, started
// again after, marked in started; one that was starting or waiting to
// restart is left for the socket to start. systemd keeps a running socket's
// file descriptors until it is restarted (systemd.socket(5)), and refuses to
// start one whose service is starting or active (socket.c's socket_start),
// which is why NixOS's switch stops a socket-activated service and its
// socket together.
// An Accept=yes socket's services each hold one connection, never its
// listener, so they are left to finish.
func (m *Machine) restartSocket(ctx context.Context, socket string, settings []setting, started map[string]bool) error {
	service := cmp.Or(ends(settings, "[Socket]", "Service"), strings.TrimSuffix(socket, ".socket")+".service")
	accept := systemdTrue(ends(settings, "[Socket]", "Accept"))
	running := false
	if !accept {
		state, err := m.unit(ctx, service)
		if err != nil {
			return err
		}
		running = state.up()
		if err := m.run(ctx, "systemctl", "stop", service); err != nil {
			return err
		}
	}
	if err := m.run(ctx, "systemctl", "restart", socket); err != nil {
		return err
	}
	if !running {
		return nil
	}
	started[service] = true
	return m.run(ctx, "systemctl", "start", service)
}

// startDigest is a digest of what unit starts on, as installed under the
// machine's unit directory with settings: its files in the order systemd reads
// them, then each path they name that it reads, by name and content, one
// missing told as missing.
func (m *Machine) startDigest(unit string, installed []string, settings []setting) (string, error) {
	digest := sha256.New()
	for _, part := range append([]string{unit}, dropInsOf(unit, installed)...) {
		content, err := os.ReadFile(filepath.Join(m.Systemd, part))
		if err != nil {
			return "", err
		}
		digest.Write([]byte(part + "\x00" + string(content) + "\x00"))
	}
	var read []string
	for _, set := range settings {
		switch set.section + set.key {
		case "[Service]LoadCredential", "[Service]LoadCredentialEncrypted":
			if _, source, ok := strings.Cut(set.value, ":"); ok && filepath.IsAbs(source) {
				read = append(read, source)
			}
		case "[Service]EnvironmentFile":
			read = append(read, strings.TrimPrefix(set.value, "-"))
		case "[Unit]" + restartTriggers:
			read = append(read, strings.Fields(set.value)...)
		}
	}
	slices.Sort(read)
	for _, path := range slices.Compact(read) {
		err := digestPath(digest, path)
		if errors.Is(err, fs.ErrNotExist) {
			digest.Write([]byte(path + "\x00missing\x00"))
		} else if err != nil {
			return "", err
		}
	}
	return hex.EncodeToString(digest.Sum(nil)), nil
}

// digestPath writes path's name and content to digest, or for a directory
// each file beneath it, read within it (os.Root) so a link swapped in while
// it is walked cannot lead outside.
func digestPath(digest io.Writer, path string) error {
	held, err := os.Stat(path)
	if err != nil {
		return err
	}
	if !held.IsDir() {
		file, err := os.Open(path)
		if err != nil {
			return err
		}
		defer file.Close()
		// A program among them is too large to hold whole.
		return digestFile(digest, path, file)
	}
	root, err := os.OpenRoot(path)
	if err != nil {
		return err
	}
	defer root.Close()
	return fs.WalkDir(root.FS(), ".", func(name string, entry fs.DirEntry, err error) error {
		if err != nil || entry.IsDir() {
			return err
		}
		file, err := root.Open(name)
		if err != nil {
			return err
		}
		defer file.Close()
		return digestFile(digest, filepath.Join(path, name), file)
	})
}

func digestFile(digest io.Writer, name string, content io.Reader) error {
	_, err := io.Copy(digest, io.MultiReader(strings.NewReader(name+"\x00"), content, strings.NewReader("\x00")))
	return err
}
