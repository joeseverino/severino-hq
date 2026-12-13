package host

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/joeseverino/severino-hq/controller/internal/atomicfile"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
)

// restartTriggers is the key a unit names what else it reads at its start
// by: each file, or directory read whole, beside its definition and the
// files systemd hands it. systemd leaves an X- key to its readers
// (systemd.unit(5)), as NixOS's switch reads its own.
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
// and the web is restarted by every release (Deployer.Release), so neither
// is restarted here.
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
				kind == ".service" && (unit == hostcore.WebUnit || oneshot(m.UnitDir(), unit, shipped)) {
				continue
			}
			digest, err := m.startDigest(unit, installed)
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
			if !started[unit] && m.active(ctx, unit) && (len(held) > 0 || m.startedBefore(ctx, unit, since)) {
				if kind == ".socket" {
					err = m.restartSocket(ctx, unit, installed, started)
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
func (m *Machine) restartSocket(ctx context.Context, socket string, installed []string, started map[string]bool) error {
	service, accept := strings.TrimSuffix(socket, ".socket")+".service", false
	for _, part := range append([]string{socket}, dropInsOf(socket, installed)...) {
		assignments, err := sectionAssignments(filepath.Join(m.Systemd, part), "[Socket]")
		if err != nil {
			return err
		}
		for _, assignment := range assignments {
			key, value, _ := strings.Cut(assignment, "=")
			switch key {
			case "Service":
				service = value
			case "Accept":
				accept = systemdTrue(value)
			}
		}
	}
	running := !accept && m.active(ctx, service)
	if !accept {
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

// oneshot is whether unit's definition under dir makes it a oneshot, which
// reads what it needs each time it runs.
func oneshot(dir, unit string, shipped []string) bool {
	kind := ""
	for _, part := range append([]string{unit}, dropInsOf(unit, shipped)...) {
		assignments, _ := sectionAssignments(filepath.Join(dir, part), "[Service]")
		for _, assignment := range assignments {
			if value, ok := strings.CutPrefix(assignment, "Type="); ok {
				kind = value
			}
		}
	}
	return kind == "oneshot"
}

// startedBefore is whether unit became active before since, or when that
// cannot be read.
func (m *Machine) startedBefore(ctx context.Context, unit string, since time.Time) bool {
	out, err := m.Command(ctx, "systemctl", "show", "--timestamp=unix", "--property=ActiveEnterTimestamp", "--value", unit).Output()
	seconds, parsed := strconv.ParseInt(strings.TrimPrefix(strings.TrimSpace(string(out)), "@"), 10, 64)
	return err != nil || parsed != nil || time.Unix(seconds, 0).Before(since)
}

// startDigest is a digest of what unit starts on, as installed under the
// machine's unit directory: its files in the order systemd reads them, then
// each path they name that it reads, by name and content, one missing told
// as missing.
func (m *Machine) startDigest(unit string, installed []string) (string, error) {
	digest := sha256.New()
	var read []string
	for _, part := range append([]string{unit}, dropInsOf(unit, installed)...) {
		file := filepath.Join(m.Systemd, part)
		content, err := os.ReadFile(file)
		if err != nil {
			return "", err
		}
		digest.Write([]byte(part + "\x00" + string(content) + "\x00"))
		assignments, err := sectionAssignments(file, "[Service]")
		if err != nil {
			return "", err
		}
		for _, assignment := range assignments {
			key, value, _ := strings.Cut(assignment, "=")
			switch key {
			case "LoadCredential", "LoadCredentialEncrypted":
				if _, source, ok := strings.Cut(value, ":"); ok && filepath.IsAbs(source) {
					read = append(read, source)
				}
			case "EnvironmentFile":
				read = append(read, strings.TrimPrefix(value, "-"))
			case restartTriggers:
				read = append(read, strings.Fields(value)...)
			}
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
		content, err := os.ReadFile(path)
		if err != nil {
			return err
		}
		_, err = digest.Write([]byte(path + "\x00" + string(content) + "\x00"))
		return err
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
		content, err := root.ReadFile(name)
		if err != nil {
			return err
		}
		_, err = digest.Write([]byte(filepath.Join(path, name) + "\x00" + string(content) + "\x00"))
		return err
	})
}
