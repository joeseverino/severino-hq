package host

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"time"

	"filippo.io/age"

	"github.com/joeseverino/severino-hq/controller/internal/atomicfile"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
)

// BackupDir is where a host keeps its archives.
const BackupDir = "/srv/severino-hq/backups"

// BackupSettingsFile is what the backup unit is told, and the condition it
// runs on, so a host with none backs nothing up and fails nothing.
const BackupSettingsFile = "/etc/severino-hq/backup.env"

// ArchivePrefix and archiveSuffix name every archive.
const (
	ArchivePrefix = "severino-hq-"
	archiveSuffix = ".tar.gz.age"
)

// fileStamp is the moment in the name of a file made then.
const fileStamp = "20060102T150405Z"

// IsArchive is whether name is an archive's: retention removes, and the
// off-site copy carries, nothing else.
func IsArchive(name string) bool {
	return strings.HasPrefix(name, ArchivePrefix) && strings.HasSuffix(name, archiveSuffix)
}

// BackupSettings are what the backup unit decides: who can read an archive,
// and how long it stays on this disk.
type BackupSettings struct {
	// Recipients are post-quantum age recipients, at least one: an archive is
	// only ever written encrypted, and to keys a quantum computer cannot break.
	Recipients []*age.HybridRecipient
	// Retention is how long an archive stays in the backup directory, and a
	// database a deploy set aside (setAside) beside the live one.
	Retention time.Duration
}

// ReadBackupSettings reads the unit's environment. No recipient, one that is
// not post-quantum, or a retention that is not a whole number of days is
// refused before anything is written.
func ReadBackupSettings(getenv func(string) string) (BackupSettings, error) {
	settings := BackupSettings{}
	for recipient := range strings.SplitSeq(getenv("SEVERINO_BACKUP_AGE_RECIPIENTS"), ",") {
		if recipient = strings.TrimSpace(recipient); recipient == "" {
			continue
		}
		parsed, err := parseRecipient(recipient)
		if err != nil {
			return BackupSettings{}, err
		}
		settings.Recipients = append(settings.Recipients, parsed)
	}
	if len(settings.Recipients) == 0 {
		return BackupSettings{}, errors.New("SEVERINO_BACKUP_AGE_RECIPIENTS names no recipient, and a backup is only written encrypted: set an age1pq1 key made with age-keygen -pq")
	}
	days := getenv("SEVERINO_BACKUP_RETENTION_DAYS")
	if days == "" {
		days = "30"
	}
	count, err := strconv.ParseUint(days, 10, 16)
	if err != nil {
		return BackupSettings{}, errors.New("SEVERINO_BACKUP_RETENTION_DAYS must be a non-negative whole number of days")
	}
	settings.Retention = time.Duration(count) * 24 * time.Hour
	return settings, nil
}

// SetUpBackup makes the key HQ's backups are encrypted to, has the unit
// encrypt to it at file, and makes the first backup. The identity that opens
// them is printed once and kept nowhere here: it opens every secret HQ holds.
func (m *Machine) SetUpBackup(ctx context.Context, file string) error {
	if _, err := os.Lstat(file); !errors.Is(err, fs.ErrNotExist) {
		return fmt.Errorf("backups are set up here already, by %s", file)
	}
	identity, err := age.GenerateHybridIdentity()
	if err != nil {
		return err
	}
	fmt.Fprintf(m.Out, "Keep this key somewhere other than this server, as in your password manager. It alone opens HQ's backups, and it is not shown again:\n\n%s\n\n", identity)
	if err := atomicfile.WriteFile(file, fmt.Appendf(nil, "SEVERINO_BACKUP_AGE_RECIPIENTS=%s\n", identity.Recipient()), 0o600); err != nil {
		return err
	}
	if err := m.run(ctx, "systemctl", "start", BackupUnit); err != nil {
		return fmt.Errorf("the key is made, and the first backup failed; 'journalctl -u %s' says why: %w", BackupUnit, err)
	}
	fmt.Fprintf(m.Out, "HQ is backed up in %s, and will be every night.\n", m.Backups)
	return nil
}

// parseRecipient admits only a post-quantum hybrid recipient (ML-KEM-768 with
// X25519), naming any other so the unit's setting can be corrected.
func parseRecipient(recipient string) (*age.HybridRecipient, error) {
	if !strings.HasPrefix(recipient, "age1pq1") {
		return nil, fmt.Errorf("SEVERINO_BACKUP_AGE_RECIPIENTS names %q, which is not a post-quantum age1pq1 recipient: a backup is encrypted only to keys made with age-keygen -pq", recipient)
	}
	parsed, err := age.ParseHybridRecipient(recipient)
	if err != nil {
		return nil, fmt.Errorf("SEVERINO_BACKUP_AGE_RECIPIENTS: %w", err)
	}
	return parsed, nil
}

// Backup archives HQ's volumes, where docker says they are, so a host
// arranges no path for it to find them, with the controller's sealing seed and
// certificates, the connections the host keeps itself and HQ's signing key, decrypted, inside the archive's encryption. What
// of those it cannot read leaves them out and never the archive: it is
// written first, and then the run fails naming each.
func (m *Machine) Backup(ctx context.Context, getenv func(string) string) error {
	settings, err := ReadBackupSettings(getenv)
	if err != nil {
		return err
	}
	at := map[string]string{}
	for _, volume := range Volumes {
		mountpoint, err := m.inspect(ctx, "volume", "{{.Mountpoint}}", volume.Name)
		if err != nil {
			return err
		}
		at[volume.Target] = mountpoint
	}
	database := filepath.Join(at["/data"], Database)
	if _, err := os.Stat(database); err != nil {
		return fmt.Errorf("there is no database at %s to back up", database)
	}
	held, unread := m.carried(ctx)
	if err := m.backup(ctx, settings, database, map[string]string{"media": at["/media"], "exports": at["/exports"], "seal": m.Seal, "acme": m.ACME}, held, time.Now()); err != nil {
		return errors.Join(err, unread)
	}
	if unread != nil {
		return fmt.Errorf("the archive is written, and does not hold everything:\n%w", unread)
	}
	return nil
}

// What an archive holds beside HQ's volumes: archivedKey is HQ's signing key,
// and archivedKept one file for each connection the host keeps, as Kept
// reads it.
const (
	archivedKey  = "django.key"
	archivedKept = "connections"
)

// carried is what of the host's own an archive holds, by its name there, and
// why any of it could not be read. Connections the host's vault gives HQ come
// back with the vault, so they are left there.
func (m *Machine) carried(ctx context.Context) (map[string][]byte, error) {
	held := map[string][]byte{}
	key, err := os.ReadFile(m.SecretKey)
	if errors.Is(err, fs.ErrNotExist) {
		err = nil
	}
	if len(key) > 0 {
		held[archivedKey] = key
	}
	config, configErr := LoadConfig(m.HostConfig)
	if err = errors.Join(err, configErr); configErr != nil || config.Connect != nil {
		return held, err
	}
	kept, damaged, keptErr := m.kept(ctx)
	if keptErr != nil {
		return held, errors.Join(err, keptErr)
	}
	// The directory too, so a host that keeps none is told from one that says
	// nothing of them.
	held[archivedKept+"/"] = nil
	for ref, each := range kept {
		data, jsonErr := json.Marshal(each)
		held[archivedKept+"/"+ref], err = data, errors.Join(err, jsonErr)
	}
	return held, errors.Join(err, m.unopened(damaged))
}

// backup copies database, archives the copy with each directory under its name and
// what is held, and writes the archive into m.Backups whole or not at all.
func (m *Machine) backup(ctx context.Context, settings BackupSettings, database string, dirs map[string]string, held map[string][]byte, now time.Time) error {
	// A backup that was killed left its copy, older than any one under way.
	left := func(name string) bool { return strings.HasPrefix(name, backupCopy) }
	if err := errors.Join(prune(filepath.Dir(database), left, time.Hour, now), roomFor(database)); err != nil {
		return err
	}
	if err := os.MkdirAll(m.Backups, 0o700); err != nil {
		return err
	}
	fmt.Fprintln(m.Out, "[1/2] Copying the database and checking the copy.")
	snapshot := filepath.Join(filepath.Dir(database), backupCopy+rand.Text())
	defer os.Remove(snapshot)
	if err := m.snapshot(ctx, filepath.Base(snapshot)); err != nil {
		return err
	}

	name := ArchivePrefix + now.UTC().Format(fileStamp) + archiveSuffix
	target := filepath.Join(m.Backups, name)
	file, err := atomicfile.Create(target, 0o640)
	if err != nil {
		return err
	}
	defer file.Discard()
	err = m.writeArchive(file, settings.Recipients, snapshot, dirs, held)
	if err == nil {
		err = m.Lend(file.Temporary())
	}
	if err == nil {
		err = file.Replace()
	}
	if err != nil {
		return err
	}
	fmt.Fprintln(m.Out, "Wrote", target)
	setAside := func(name string) bool { return strings.HasPrefix(name, SchemaSnapshot+".") }
	return errors.Join(prune(m.Backups, IsArchive, settings.Retention, now), prune(filepath.Dir(database), setAside, settings.Retention, now))
}

// roomFor refuses a copy of database its disk cannot hold beside it, where
// HQ's own writes would fail with it.
func roomFor(database string) error {
	var takes uint64
	for _, path := range []string{database, database + "-wal"} {
		if info, err := os.Stat(path); err == nil {
			takes += uint64(info.Size()) //nolint:gosec // G115: a file's size is never negative
		} else if !errors.Is(err, fs.ErrNotExist) {
			return err
		}
	}
	free, _, err := hostcore.Statfs(filepath.Dir(database))
	if err != nil {
		return err
	}
	if free <= takes {
		return fmt.Errorf("no backup was made: a copy of the database takes %d MiB, and its disk has %d MiB free", takes>>20, free>>20)
	}
	return nil
}

// backupCopy starts the name of the copy a backup archives, beside the database
// until the archive is written.
const backupCopy = "backup-copy-"

// copyScript copies one SQLite database to another file and fails unless the
// copy is whole. The copy is one moment's, whoever writes the first meanwhile.
const copyScript = `import sqlite3, sys
live = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
copy = sqlite3.connect(sys.argv[2])
live.backup(copy)
found = copy.execute("PRAGMA integrity_check").fetchone()[0]
copy.close()
live.close()
sys.exit(None if found == "ok" else f"the copy is damaged: {found}")`

// copies has c copy the database at from to to by copyScript, in the idle IO
// class, so it reads production's after the live app does (background).
func (c container) copies(from, to string) container {
	c.limits, c.background = stepLimits, true
	c.program, c.args = "ionice", []string{"-c", "3", "python", "-c", copyScript, from, to}
	return c
}

// snapshot has the release this host runs copy HQ's database to name beside
// it: the image has SQLite, so the host needs none.
func (m *Machine) snapshot(ctx context.Context, name string) error {
	image, err := m.recorded()
	if err != nil {
		return err
	}
	run := m.beginRun()
	defer run.end()
	step := container{name: fresh("backup"), image: image, label: run.label()}
	step.lend(volume(volumeAt("/data").Name, "/data"))
	var said bytes.Buffer
	if err := m.launch(ctx, step.copies("/data/"+Database, "/data/"+name), &said, &said); err != nil {
		return fmt.Errorf("the database could not be copied: %w: %s", err, bytes.TrimSpace(said.Bytes()))
	}
	return nil
}

// writeArchive encrypts the tarball to recipients as it is assembled, so no
// plaintext archive touches the disk.
func (m *Machine) writeArchive(file io.Writer, recipients []*age.HybridRecipient, snapshot string, dirs map[string]string, held map[string][]byte) error {
	fmt.Fprintf(m.Out, "[2/2] Assembling the archive, encrypted with age to %d post-quantum recipients.\n", len(recipients))
	to := make([]age.Recipient, len(recipients))
	for i, recipient := range recipients {
		to[i] = recipient
	}
	encrypted, err := age.Encrypt(file, to...)
	if err != nil {
		return fmt.Errorf("the archive could not be encrypted: %w", err)
	}
	err = assemble(encrypted, m.Out, snapshot, dirs, held)
	if closeErr := encrypted.Close(); err == nil {
		err = closeErr
	}
	return err
}

// archived is each directory an archive holds beside the database.
var archived = []string{"media", "exports", "seal", "acme"}

// assemble writes a gzipped tar of the snapshot at its top level, what is held,
// and each directory that exists under its name, warning on warn about a file
// that changed while it was read.
func assemble(w, warn io.Writer, snapshot string, dirs map[string]string, held map[string][]byte) error {
	return (&assembly{warn: warn}).write(w, snapshot, dirs, held)
}

type assembly struct {
	archive *tar.Writer
	warn    io.Writer
	// opened runs between a file's stat and its copy: a test changes the file
	// there, as HQ writing to it during a backup would.
	opened func(path string)
}

func (a *assembly) write(w io.Writer, snapshot string, dirs map[string]string, held map[string][]byte) error {
	compressed := gzip.NewWriter(w)
	a.archive = tar.NewWriter(compressed)
	err := a.addFile(snapshot, Database)
	for _, name := range slices.Sorted(maps.Keys(held)) {
		if err == nil {
			err = a.addHeld(name, held[name])
		}
	}
	for _, name := range archived {
		if dir := dirs[name]; err == nil && dir != "" {
			err = a.addTree(dir, name)
		}
	}
	if closeErr := a.archive.Close(); err == nil {
		err = closeErr
	}
	if closeErr := compressed.Close(); err == nil {
		err = closeErr
	}
	return err
}

// addHeld adds what is in memory alone, or a directory where name ends in a
// slash.
func (a *assembly) addHeld(name string, data []byte) error {
	header := &tar.Header{Name: name, Typeflag: tar.TypeReg, Mode: 0o600, Size: int64(len(data)), ModTime: time.Now()}
	if strings.HasSuffix(name, "/") {
		header.Typeflag, header.Mode = tar.TypeDir, 0o700
	}
	if err := a.archive.WriteHeader(header); err != nil {
		return err
	}
	_, err := a.archive.Write(data)
	return err
}

func (a *assembly) addFile(path, name string) error {
	info, err := os.Lstat(path)
	if err != nil {
		return err
	}
	return a.addEntry(path, name, info)
}

// addTree adds dir as name, keeping links as links; a directory that is not
// there is left out, as a host with no uploads has none.
func (a *assembly) addTree(dir, name string) error {
	if info, err := os.Stat(dir); err != nil || !info.IsDir() {
		return nil
	}
	return filepath.WalkDir(dir, func(path string, entry fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		info, err := entry.Info()
		if err != nil {
			return err
		}
		relative, err := filepath.Rel(dir, path)
		if err != nil {
			return err
		}
		return a.addEntry(path, filepath.ToSlash(filepath.Join(name, relative)), info)
	})
}

func (a *assembly) addEntry(path, name string, info fs.FileInfo) error {
	if info.Mode().IsRegular() {
		return a.addRegular(path, name)
	}
	link := ""
	if info.Mode()&fs.ModeSymlink != 0 {
		var err error
		if link, err = os.Readlink(path); err != nil {
			return err
		}
	}
	header, err := tar.FileInfoHeader(info, link)
	if err != nil {
		return err
	}
	header.Name = name
	if info.IsDir() {
		header.Name += "/"
	}
	return a.archive.WriteHeader(header)
}

// addRegular archives a file as it stood when it was opened, since HQ may be
// writing it: the header takes the open file's size and exactly that many
// bytes follow it. Bytes a file gained are left out, bytes it lost are zeros,
// and either way the file is named on warn, as GNU tar does.
func (a *assembly) addRegular(path, name string) error {
	file, err := os.Open(path)
	if err != nil {
		return err
	}
	defer file.Close()
	info, err := file.Stat()
	if err != nil {
		return err
	}
	if !info.Mode().IsRegular() {
		fmt.Fprintf(a.warn, "%s: no longer a regular file; left out\n", name)
		return nil
	}
	header, err := tar.FileInfoHeader(info, "")
	if err != nil {
		return err
	}
	header.Name = name
	if a.opened != nil {
		a.opened(path)
	}
	if err := a.archive.WriteHeader(header); err != nil {
		return err
	}
	copied, err := io.CopyN(a.archive, file, header.Size)
	if errors.Is(err, io.EOF) {
		fmt.Fprintf(a.warn, "%s: file shrank by %d bytes; padding with zeros\n", name, header.Size-copied)
		_, err = io.CopyN(a.archive, zeros{}, header.Size-copied)
		return err
	}
	if err != nil {
		return err
	}
	if after, err := file.Stat(); err == nil && (after.Size() != info.Size() || !after.ModTime().Equal(info.ModTime())) {
		fmt.Fprintf(a.warn, "%s: file changed as we read it\n", name)
	}
	return nil
}

// zeros pads an entry whose file shrank to the size its header promised.
type zeros struct{}

func (zeros) Read(p []byte) (int, error) {
	clear(p)
	return len(p), nil
}

// prune removes what is ours and older than retention from dir, and nothing
// else: off-host retention is the bucket's lock and lifecycle.
func prune(dir string, ours func(name string) bool, retention time.Duration, now time.Time) error {
	entries, err := os.ReadDir(dir)
	if err != nil {
		return err
	}
	for _, entry := range entries {
		name := entry.Name()
		if !entry.Type().IsRegular() || !ours(name) {
			continue
		}
		info, err := entry.Info()
		if err != nil {
			return err
		}
		if now.Sub(info.ModTime()) > retention {
			if err := os.Remove(filepath.Join(dir, name)); err != nil {
				return err
			}
		}
	}
	return nil
}

// dataDir is where the data volume is on this host, where the release phase
// keeps the database before migrating it (SchemaSnapshot).
func (m *Machine) dataDir(ctx context.Context) (string, error) {
	return m.inspect(ctx, "volume", "{{.Mountpoint}}", volumeAt("/data").Name)
}
