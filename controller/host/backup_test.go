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
	"slices"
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
	database := filepath.Join(volume("data"), Database)
	sql := "CREATE TABLE proof (value TEXT NOT NULL); INSERT INTO proof VALUES ('restorable');"
	if out, err := exec.CommandContext(t.Context(), "sqlite3", database, sql).CombinedOutput(); err != nil {
		t.Fatalf("sqlite3 is needed for the backup drill: %v %s", err, out)
	}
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

// restore decrypts archive with identity and extracts it the way
// docs/Backup.md does, with tar.
func restore(t *testing.T, archive []byte, identity age.Identity) string {
	t.Helper()
	plain, err := age.Decrypt(bytes.NewReader(archive), identity)
	if err != nil {
		t.Fatalf("the archive does not decrypt: %v", err)
	}
	return extract(t, plain)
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

// The restore drill: what the backup wrote is an age file each recipient the
// unit names reads and no other, extracted at the names the restore runbook
// copies into a database that answers, beside the files. The pass reads the
// archive as the controller's group, given before it appears, so it is never
// in place readable by root alone.
func TestABackupRestoresIntoAFreshDatabase(t *testing.T) {
	f := newFakeHost(t)
	settings, identity := f.volumes(t)
	second := hybridIdentity(t)
	settings["SEVERINO_BACKUP_AGE_RECIPIENTS"] += ", " + second.Recipient().String()
	dir := f.machine.Backups
	var inPlace []int
	f.machine.Lend = func(path string) error {
		if filepath.Dir(path) == dir {
			placed, _ := filepath.Glob(filepath.Join(dir, ArchivePrefix+"*"))
			inPlace = append(inPlace, len(placed))
		}
		return nil
	}

	if err := f.backup(t, settings); err != nil {
		t.Fatal(err)
	}

	found := archives(t, dir)
	if len(found) != 1 || !IsArchive(filepath.Base(found[0])) || !slices.Equal(inPlace, []int{0}) {
		t.Fatalf("wrote %v, lent with %v archives in place, want one lent before it appeared", found, inPlace)
	}
	if info, _ := os.Stat(found[0]); info.Mode().Perm() != 0o640 {
		t.Errorf("the archive is %v, readable beyond root and the controller's group", info.Mode().Perm())
	}
	sealed, _ := os.ReadFile(found[0])
	if _, err := age.Decrypt(bytes.NewReader(sealed), hybridIdentity(t)); err == nil {
		t.Error("an identity the unit does not name read the archive")
	}
	for _, identity := range []age.Identity{identity, second} {
		restored := restore(t, sealed, identity)
		value, err := exec.CommandContext(t.Context(), "sqlite3", filepath.Join(restored, Database), "SELECT value FROM proof;").Output()
		if err != nil || strings.TrimSpace(string(value)) != "restorable" {
			t.Errorf("the restored database answers %q, %v", value, err)
		}
		held := treeText(t, restored)
		delete(held, Database)
		if want := map[string]string{
			"media/receipts/receipt.txt": "receipt-proof\n",
			"media/receipts/latest":      "-> receipt.txt",
			"exports/report.txt":         "export-proof\n",
			"seal/" + sealProof:          "seed-proof",
		}; !maps.Equal(held, want) {
			t.Errorf("beside the database it restored %v", held)
		}
		if info, err := os.Stat(filepath.Join(restored, "seal", sealProof)); err != nil || info.Mode().Perm() != 0o400 {
			t.Errorf("the sealing seed restored as %v, %v", info, err)
		}
	}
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
			if !c.started && (exists(f.machine.Backups) || f.called("sqlite3 ")) {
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

	if err := prune(dir, 30*24*time.Hour, now); err != nil {
		t.Fatal(err)
	}

	for name := range ages {
		_, err := os.Stat(filepath.Join(dir, name))
		if removed := err != nil; removed != strings.HasPrefix(name, "severino-hq-old") {
			t.Errorf("%s removed: %v", name, removed)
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

			if err := building.write(&archive, filepath.Join(tree, Database), map[string]string{"media": filepath.Join(tree, "media"), "exports": filepath.Join(tree, "exports")}); err != nil {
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
