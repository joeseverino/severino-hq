package host

import (
	"bytes"
	"context"
	"errors"
	"io"
	"io/fs"
	"maps"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"

	"filippo.io/age"
)

// sealProof is the sealing seed the fake host's controller holds.
const sealProof = "0a1b2c3d.seed"

// volumes gives the fake host HQ's volumes with a database holding a proof,
// an upload and an export, and its controller a sealing seed, and returns
// settings that name one freshly generated post-quantum recipient, with the
// identity that reads what is encrypted to it.
func (f *fakeHost) volumes(t *testing.T) (map[string]string, *age.HybridIdentity) {
	t.Helper()
	volume := func(name string) string { return filepath.Join(f.root, "volumes", "severino-hq_severino_"+name) }
	for _, name := range []string{"data", "media/receipts", "exports"} {
		if err := os.MkdirAll(volume(name), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	put(t, f.machine.ReleasePath(), running+"\n")
	sql(t, filepath.Join(volume("data"), Database), "CREATE TABLE proof (value TEXT NOT NULL); INSERT INTO proof VALUES ('restorable');")
	put(t, filepath.Join(volume("media"), "receipts", "receipt.txt"), "receipt-proof\n")
	if err := os.Symlink("receipt.txt", filepath.Join(volume("media"), "receipts", "latest")); err != nil {
		t.Fatal(err)
	}
	put(t, filepath.Join(volume("exports"), "report.txt"), "export-proof\n")
	put(t, filepath.Join(f.machine.Seal, sealProof), "seed-proof")
	if err := os.Chmod(filepath.Join(f.machine.Seal, sealProof), 0o400); err != nil {
		t.Fatal(err)
	}
	identity := hybridIdentity(t)
	return map[string]string{
		"SEVERINO_BACKUP_AGE_RECIPIENTS": identity.Recipient().String(),
	}, identity
}

// The one identity printed opens what the unit is told to encrypt to, and a
// key that is there is never replaced, since the archives it opens remain.
func TestSettingBackupsUpPrintsTheKeyThatOpensThem(t *testing.T) {
	f := newFakeHost(t)
	file := filepath.Join(t.TempDir(), "backup.env")
	if err := f.machine.SetUpBackup(t.Context(), file); err != nil {
		t.Fatal(err)
	}
	said := f.out.String()
	start := strings.Index(said, "AGE-SECRET-KEY-PQ-1")
	if start < 0 {
		t.Fatalf("no identity is printed:\n%s", said)
	}
	identity, err := age.ParseHybridIdentity(strings.Fields(said[start:])[0])
	if err != nil {
		t.Fatal(err)
	}
	held := text(file)
	if held != "SEVERINO_BACKUP_AGE_RECIPIENTS="+identity.Recipient().String()+"\n" || !f.called("systemctl start "+BackupUnit) {
		t.Errorf("the unit is told %q", held)
	}
	if err := f.machine.SetUpBackup(t.Context(), file); err == nil || text(file) != held {
		t.Error("the key was replaced")
	}
}

func hybridIdentity(t *testing.T) *age.HybridIdentity {
	t.Helper()
	identity, err := age.GenerateHybridIdentity()
	if err != nil {
		t.Fatal(err)
	}
	return identity
}

func (f *fakeHost) backup(t *testing.T, settings map[string]string) error {
	t.Helper()
	return f.machine.Backup(context.Background(), func(name string) string { return settings[name] })
}

func archives(t *testing.T, dir string) []string {
	t.Helper()
	found, _ := filepath.Glob(filepath.Join(dir, "*"))
	return found
}

func extract(t *testing.T, archive io.Reader) string {
	t.Helper()
	into := t.TempDir()
	tar := exec.CommandContext(t.Context(), "tar", "-xzf", "-", "-C", into)
	tar.Stdin = archive
	if out, err := tar.CombinedOutput(); err != nil {
		t.Fatalf("the archive does not extract: %v %s", err, out)
	}
	return into
}

// treeText is each file under dir by its path there, with its text, or where
// a link leads.
func treeText(t *testing.T, dir string) map[string]string {
	t.Helper()
	held := map[string]string{}
	if err := filepath.WalkDir(dir, func(path string, entry fs.DirEntry, err error) error {
		if err != nil || entry.IsDir() {
			return err
		}
		name, _ := filepath.Rel(dir, path)
		held[name] = text(path)
		if to, err := os.Readlink(path); err == nil {
			held[name] = "-> " + to
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	return held
}

// A backup that cannot be what the unit asks says what is wrong and leaves no
// archive. One a setting refuses is refused before the database is touched or
// a directory made.
func TestABackupThatCannotBeWhatTheUnitAsksLeavesNoArchive(t *testing.T) {
	const classic = "age1cy0su9fwf3gf9mw868g5yut09p6nytfmmnktexz2ya5uqg9vl9sss4euqm" // an X25519 recipient from age's examples
	recipients := func(value string) func(*fakeHost, map[string]string) {
		return func(_ *fakeHost, settings map[string]string) {
			settings["SEVERINO_BACKUP_AGE_RECIPIENTS"] = strings.Replace(value, "<pq>", settings["SEVERINO_BACKUP_AGE_RECIPIENTS"], 1)
		}
	}
	for name, c := range map[string]struct {
		change  func(*fakeHost, map[string]string)
		says    string
		started bool
	}{
		"no recipient":            {recipients(" , "), "SEVERINO_BACKUP_AGE_RECIPIENTS", false},
		"a classic recipient":     {recipients(classic), classic, false},
		"a classic beside one pq": {recipients("<pq>," + classic), classic, false},
		"not a recipient":         {recipients("ssh-ed25519 AAAAexample"), "ssh-ed25519 AAAAexample", false},
		"retention not days":      {func(_ *fakeHost, s map[string]string) { s["SEVERINO_BACKUP_RETENTION_DAYS"] = "-1" }, "SEVERINO_BACKUP_RETENTION_DAYS", false},
		"no database":             {func(f *fakeHost, _ map[string]string) { os.Remove(filepath.Join(f.data(), Database)) }, "no database", false},
		"a disk too full for a copy": {func(f *fakeHost, _ map[string]string) {
			killed, old := filepath.Join(f.data(), backupCopy+"EXAMPLE"), time.Now().Add(-2*time.Hour)
			put(t, killed, "")
			put(t, filepath.Join(f.data(), Database+"-wal"), "")
			// Its size alone, which takes nothing of the disk.
			if err := errors.Join(os.Chtimes(killed, old, old), os.Truncate(filepath.Join(f.data(), Database+"-wal"), 1<<43)); err != nil {
				t.Fatal(err)
			}
		}, "MiB free", false},
		"no release": {func(f *fakeHost, _ map[string]string) { os.Remove(f.machine.ReleasePath()) }, "HQ isn't installed here", true},
		"a damaged database": {func(f *fakeHost, _ map[string]string) {
			sql(t, filepath.Join(f.data(), Database), "CREATE TABLE odd (n INTEGER CHECK (n > 0)); PRAGMA ignore_check_constraints=1; INSERT INTO odd VALUES (0);")
		}, "the copy is damaged: CHECK constraint failed in odd", true},
		"a file it cannot read": {func(f *fakeHost, _ map[string]string) {
			if os.Geteuid() == 0 {
				t.Skip("run as root, every file is readable")
			}
			_ = os.Chmod(filepath.Join(f.root, "volumes", "severino-hq_severino_exports", "report.txt"), 0)
		}, "report.txt", true},
	} {
		t.Run(name, func(t *testing.T) {
			f := newFakeHost(t)
			settings, _ := f.volumes(t)
			c.change(f, settings)

			err := f.backup(t, settings)

			if err == nil || !strings.Contains(err.Error(), c.says) {
				t.Fatalf("ended %v, which does not name %s", err, c.says)
			}
			if found := archives(t, f.machine.Backups); len(found) != 0 {
				t.Errorf("left %v", found)
			}
			if copies, _ := filepath.Glob(filepath.Join(f.data(), backupCopy+"*")); len(copies) != 0 {
				t.Errorf("left the copy %v", copies)
			}
			if !c.started && (exists(f.machine.Backups) || f.called("docker run ")) {
				t.Errorf("began before the refusal:\n%s", strings.Join(f.Lines(), "\n"))
			}
		})
	}
}

func TestRetentionRemovesOldArchivesAndNothingElse(t *testing.T) {
	dir := t.TempDir()
	now := time.Now()
	ages := map[string]time.Duration{
		"severino-hq-old.tar.gz.age":      31 * 24 * time.Hour,
		"severino-hq-new.tar.gz.age":      29 * 24 * time.Hour,
		"someone-elses.tar.gz.age":        90 * 24 * time.Hour,
		"severino-hq-notes.txt":           90 * 24 * time.Hour,
		".severino-hq-x.tar.gz.age.12345": 90 * 24 * time.Hour,
	}
	for name, age := range ages {
		path := filepath.Join(dir, name)
		put(t, path, "")
		if err := os.Chtimes(path, now.Add(-age), now.Add(-age)); err != nil {
			t.Fatal(err)
		}
	}

	if err := prune(dir, IsArchive, 30*24*time.Hour, now); err != nil {
		t.Fatal(err)
	}

	for name := range ages {
		_, err := os.Stat(filepath.Join(dir, name))
		if removed := err != nil; removed != strings.HasPrefix(name, "severino-hq-old") {
			t.Errorf("%s removed: %v", name, removed)
		}
	}
}

// What unfinished deploys set aside ends with the archives of its age, a killed
// backup's copy with the next backup, and the live database and a copy a deploy
// may still put back never do.
func TestABackupRemovesWhatDeploysSetAsideLongAgo(t *testing.T) {
	f := newFakeHost(t)
	settings, _ := f.volumes(t)
	old := time.Now().Add(-31 * 24 * time.Hour)
	aside := SchemaSnapshot + ".20200101T000000Z"
	put(t, filepath.Join(f.data(), SchemaSnapshot), "")
	put(t, filepath.Join(f.data(), aside), "")
	killed := backupCopy + "EXAMPLE"
	put(t, filepath.Join(f.data(), killed), "")
	for _, name := range []string{Database, SchemaSnapshot, aside, killed} {
		if err := os.Chtimes(filepath.Join(f.data(), name), old, old); err != nil {
			t.Fatal(err)
		}
	}
	if err := f.backup(t, settings); err != nil {
		t.Fatal(err)
	}
	for name, stays := range map[string]bool{Database: true, SchemaSnapshot: true, aside: false, killed: false} {
		if exists(filepath.Join(f.data(), name)) != stays {
			t.Errorf("%s is there: %v", name, !stays)
		}
	}
}

func TestAHostWithNoSealingKeyStillBacksUp(t *testing.T) {
	f := newFakeHost(t)
	settings, _ := f.volumes(t)
	if err := os.RemoveAll(f.machine.Seal); err != nil {
		t.Fatal(err)
	}
	if err := f.backup(t, settings); err != nil || len(archives(t, f.machine.Backups)) != 1 {
		t.Fatalf("a host with no sealing key yet fails its backup: %v", err)
	}
}

// A Connect host's connections are its vault's, so its archive holds the
// signing key alone beside HQ's volumes.
func TestAnArchiveOfAConnectHostHoldsItsSigningKeyAlone(t *testing.T) {
	f := newFakeHost(t)
	put(t, f.machine.SecretKey, "made here")
	if held, err := f.machine.carried(t.Context()); err != nil || !reflect.DeepEqual(held, map[string][]byte{archivedKey: []byte("made here")}) {
		t.Errorf("an archive holds %q, %v", held, err)
	}
}

// A file that changes once the backup has opened it keeps the place and size
// it had at open, so what follows it reads, and is named in a warning; an
// unchanged tree warns of nothing.
func TestAFileThatChangesDuringTheBackupKeepsItsPlaceAndIsNamed(t *testing.T) {
	for name, c := range map[string]struct {
		change func(path string) error
		holds  string
	}{
		"untouched": {func(string) error { return nil }, "0123456789"},
		"grows": {func(path string) error {
			grown, err := os.OpenFile(path, os.O_APPEND|os.O_WRONLY, 0)
			if err == nil {
				_, err = grown.WriteString("appended")
			}
			return errors.Join(err, grown.Close())
		}, "0123456789"},
		"shrinks": {func(path string) error { return os.Truncate(path, 4) }, "0123\x00\x00\x00\x00\x00\x00"},
	} {
		t.Run(name, func(t *testing.T) {
			tree := t.TempDir()
			upload := filepath.Join(tree, "media", "upload.bin")
			put(t, filepath.Join(tree, Database), "database")
			put(t, upload, "0123456789")
			put(t, filepath.Join(tree, "exports", "report.txt"), "export-proof\n")
			var archive, warnings bytes.Buffer
			building := &assembly{warn: &warnings, opened: func(path string) {
				if path == upload {
					if err := c.change(path); err != nil {
						t.Error(err)
					}
				}
			}}

			if err := building.write(&archive, filepath.Join(tree, Database), map[string]string{"media": filepath.Join(tree, "media"), "exports": filepath.Join(tree, "exports")}, nil); err != nil {
				t.Fatalf("the backup failed because a file changed under it: %v", err)
			}

			held := treeText(t, extract(t, &archive))
			if want := map[string]string{Database: "database", "media/upload.bin": c.holds, "exports/report.txt": "export-proof\n"}; !maps.Equal(held, want) {
				t.Errorf("restored %q", held)
			}
			if named := strings.Contains(warnings.String(), "media/upload.bin"); named != (name != "untouched") || (!named && warnings.Len() > 0) {
				t.Errorf("warned %q", warnings.String())
			}
		})
	}
}
