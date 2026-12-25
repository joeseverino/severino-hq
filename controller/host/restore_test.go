package host

import (
	"bytes"
	"errors"
	"io"
	"maps"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"testing"

	"filippo.io/age"

	"github.com/joeseverino/severino-hq/controller/host/hosttest"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"github.com/joeseverino/severino-hq/controller/internal/sealing"
)

// sql runs statements on the database at path as HQ would open it, and
// answers what they print.
func sql(t *testing.T, path, statements string) string {
	t.Helper()
	shell := exec.CommandContext(t.Context(), "sqlite3", path)
	shell.Stdin = strings.NewReader(statements + "\n")
	out, err := shell.CombinedOutput()
	if err != nil {
		t.Fatalf("sqlite3 %s: %v %s", path, err, out)
	}
	return strings.TrimSpace(string(out))
}

// records is the statement that writes count records named for when.
func records(when string, count int) string {
	return "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < " + strconv.Itoa(count) + ") " +
		"INSERT INTO record (name) SELECT '" + when + "-' || i FROM n;"
}

// newSeedFile is a sealing seed in dir under its key's name, as prepareSeal
// writes one, and that name.
func newSeedFile(t *testing.T, dir string, fill byte) string {
	t.Helper()
	seed := bytes.Repeat([]byte{fill}, sealing.SeedSize)
	key, err := sealing.NewKey(seed)
	if err != nil {
		t.Fatal(err)
	}
	put(t, filepath.Join(dir, key.ID+".seed"), string(seed))
	return key.ID + ".seed"
}

// used is a host HQ's volumes hold a backup's state and then more: a crash left
// a log nothing has read back, uploads and exports came since, and another
// sealing seed is in place. It answers the backup, decrypted, and the host's
// deployer, whose release phase ends the readied database's queue.
func used(t *testing.T) (f *fakeHost, d *Deployer, archive, seed string) {
	t.Helper()
	f = released(t)
	return usedOn(t, f)
}

// usedOn is used, on the host f.
func usedOn(t *testing.T, f *fakeHost) (_ *fakeHost, d *Deployer, archive, seed string) {
	t.Helper()
	settings, identity := f.volumes(t)
	second := hybridIdentity(t)
	settings["SEVERINO_BACKUP_AGE_RECIPIENTS"] += ", " + second.Recipient().String()
	d = newDeployer(f)
	f.setUp(false)
	f.active = append(f.active, hostcore.WebUnit, WebSocketUnit)
	if err := os.Remove(filepath.Join(f.machine.Seal, sealProof)); err != nil {
		t.Fatal(err)
	}
	seed = newSeedFile(t, f.machine.Seal, 1)
	database := filepath.Join(f.data(), Database)
	sql(t, database, "PRAGMA journal_mode=WAL; CREATE TABLE record (id INTEGER PRIMARY KEY, name TEXT);"+
		"CREATE TABLE control_plane_sealedsecret (sealed TEXT); INSERT INTO control_plane_sealedsecret VALUES ('"+sealing.Prefix+"."+strings.TrimSuffix(seed, ".seed")+".AAAA');"+
		"CREATE TABLE queue (work TEXT); INSERT INTO queue VALUES ('old');"+records("before", 300))
	// The pass reads an archive as the controller's group, so it is never in
	// place without it.
	f.machine.Lend = func(string) error {
		if placed := archives(t, f.machine.Backups); slices.ContainsFunc(placed, func(path string) bool { return IsArchive(filepath.Base(path)) }) {
			t.Errorf("%v is in place before it is lent", placed)
		}
		return nil
	}
	if err := f.backup(t, settings); err != nil {
		t.Fatal(err)
	}
	made := archives(t, f.machine.Backups)
	if info, _ := os.Stat(made[0]); len(made) != 1 || info.Mode().Perm() != 0o640 {
		t.Errorf("wrote %v as %v", made, info.Mode())
	}
	sealed := []byte(text(made[0]))
	if _, err := age.Decrypt(bytes.NewReader(sealed), hybridIdentity(t)); err == nil {
		t.Error("an identity the unit does not name read the archive")
	}
	for _, reader := range []age.Identity{identity, second} {
		plain, err := age.Decrypt(bytes.NewReader(sealed), reader)
		if err != nil {
			t.Fatalf("the archive does not decrypt: %v", err)
		}
		opened, err := io.ReadAll(plain)
		if err != nil {
			t.Fatal(err)
		}
		archive = filepath.Join(t.TempDir(), "restore.tar.gz")
		put(t, archive, string(opened))
	}

	sql(t, database, ".dbconfig no_ckpt_on_close on\nPRAGMA wal_autocheckpoint=0;"+records("after", 700))
	if info, err := os.Stat(database + "-wal"); err != nil || info.Size() == 0 {
		t.Fatalf("the crash left no log: %v", err)
	}
	put(t, f.volume("media", "receipts", "receipt.txt"), "changed since\n")
	put(t, f.volume("media", "receipts", "later.txt"), "uploaded since\n")
	put(t, f.volume("exports", "later.txt"), "exported since\n")
	if err := os.Remove(filepath.Join(f.machine.Seal, seed)); err != nil {
		t.Fatal(err)
	}
	newSeedFile(t, f.machine.Seal, 2)

	answer, readied := f.Answer, filepath.Join(f.root, "volumes", restoreName)
	f.Answer = func(c hosttest.Call) error {
		switch {
		case c.Is("docker volume create " + restoreName):
			return os.MkdirAll(readied, 0o700)
		case c.Is("docker volume rm --force " + restoreName):
			return os.RemoveAll(readied)
		case c.Is("docker run ") && strings.HasSuffix(c.Line, " release --restored"):
			if exists(filepath.Join(readied, "seal")) {
				t.Error("the image that readies the database is lent the sealing seed")
			}
			sql(t, filepath.Join(readied, Database), "DELETE FROM queue;")
			return c.Says("overlap=yes\nrestored=Dec 23, 2026|1 piece of work\n")
		case c.Is("tar "), c.Is("cp -a ") && strings.Contains(c.Line, restoreName):
			return c.Runs()
		}
		return answer(c)
	}
	return f, d, archive, seed
}

func (f *fakeHost) volume(name string, beneath ...string) string {
	return filepath.Join(append([]string{f.root, "volumes", "severino-hq_severino_" + name}, beneath...)...)
}

// holds is what HQ's volumes and seal hold, the database by its records in
// all, those written after the backup, and its queue. Reading it replays a log.
func (f *fakeHost) holds(t *testing.T) map[string]string {
	t.Helper()
	held := map[string]string{"database": sql(t, filepath.Join(f.data(), Database),
		"SELECT count(*), count(CASE WHEN name LIKE 'after-%' THEN 1 END), (SELECT count(*) FROM queue) FROM record;")}
	for name, dir := range map[string]string{"media": f.volume("media"), "exports": f.volume("exports"), "seal": f.machine.Seal} {
		for path, body := range treeText(t, dir) {
			held[name+"/"+path] = body
		}
	}
	return held
}

// The restore drill: an archive restored over a host in use is the archive's
// database, with what it held queued ended, its uploads, exports and seed, and
// nothing written after it, from the file or the directory it was extracted
// to; and HQ and what was up beside it run again. The second host reaches the
// controller's state through a link, which its backup and its restore follow.
func TestARestoreOverAUsedHostIsExactlyTheArchive(t *testing.T) {
	for _, extracted := range []bool{false, true} {
		host := released(t)
		if extracted {
			host.linked()
		}
		f, d, archive, seed := usedOn(t, host)
		if extracted {
			file, err := os.Open(archive)
			if err != nil {
				t.Fatal(err)
			}
			archive = extract(t, file)
			_ = file.Close()
		}
		if err := d.Restore(t.Context(), archive, func(asked string) bool { return strings.Contains(asked, "Dec 23, 2026") }); err != nil {
			t.Fatal(err)
		}
		if held, want := f.holds(t), map[string]string{
			"database": "300|0|0", "media/receipts/receipt.txt": "receipt-proof\n", "media/receipts/latest": "-> receipt.txt",
			"exports/report.txt": "export-proof\n", "seal/" + seed: strings.Repeat("\x01", sealing.SeedSize),
		}; !maps.Equal(held, want) {
			t.Errorf("restored %q, want %q", held, want)
		}
		for _, unit := range []string{hostcore.WebUnit, heldTimer} {
			if !slices.Contains(f.active, unit) {
				t.Errorf("%s does not run after the restore: %v", unit, f.active)
			}
		}
		if exists(f.volume("..", restoreName)) || exists(f.machine.Seal+".restore") {
			t.Error("what the restore replaced outlived it")
		}
	}
}

// A restore that cannot be the whole archive, served, leaves the host as it
// was, its log with it, and says why.
func TestARestoreThatCannotBeWholeChangesNothingAndSaysWhy(t *testing.T) {
	for says, arrange := range map[string]func(f *fakeHost, archive string){
		"decrypted archive": func(_ *fakeHost, archive string) { _ = os.Truncate(archive, 600) },
		"holds a " + Database: func(f *fakeHost, archive string) {
			linked := filepath.Join(filepath.Dir(archive), "linked")
			err := errors.Join(os.Mkdir(linked, 0o700), os.Symlink("/dev/null", filepath.Join(linked, Database)),
				exec.CommandContext(f.t.Context(), "tar", "-czf", archive, "-C", linked, Database).Run())
			if err != nil {
				f.t.Fatal(err)
			}
		},
		"not confirmed": func(*fakeHost, string) {},
		AutomationUnit:  func(f *fakeHost, _ string) { f.active = append(f.active, AutomationUnit) },
		"did not serve": func(f *fakeHost, _ string) { f.fail = []string{"systemctl start " + hostcore.WebUnit} },
	} {
		t.Run(says, func(t *testing.T) {
			f, d, archive, _ := used(t)
			arrange(f, archive)

			err := d.Restore(t.Context(), archive, func(string) bool { return says != "not confirmed" })

			if err == nil || !strings.Contains(err.Error(), says) {
				t.Errorf("ended %v, which does not say %q", err, says)
			}
			f.fail = nil
			held := f.holds(t)
			if held["database"] != "1000|700|1" || held["media/receipts/later.txt"] == "" || held["exports/later.txt"] == "" || len(held) != 7 {
				t.Errorf("the host is left with %q", held)
			}
			if !slices.Contains(f.active, heldTimer) {
				t.Errorf("what was held is not started again: %v", f.active)
			}
		})
	}
}

// A restore killed at any point is put back whole by the next one, before that
// one begins its own: the database with what its log held, and the seed that
// opens it. No cut leaves the seed of either database nowhere.
func TestARestoreCutOffAtAnyPointIsPutBackByTheNext(t *testing.T) {
	const pastEach = 4 // the database, media, exports and the seed
	for made := 0; made <= pastEach; made++ {
		for _, cut := range []string{"between trades", "with the log set aside", "with HQ up since"} {
			t.Run(strconv.Itoa(made)+" traded, "+cut, func(t *testing.T) {
				f, d, archive, seed := used(t)
				before := f.holds(t)
				trades := f.killed(t, d, archive)
				if len(trades) != pastEach {
					t.Fatalf("the restore wrote down %d trades", len(trades))
				}
				for _, each := range trades[:made] {
					if err := each.swap(); err != nil {
						t.Fatal(err)
					}
				}
				database := filepath.Join(f.data(), Database)
				switch cut {
				case "with the log set aside":
					// The database of before, wherever it is, with its log still
					// under the name a trade gives it.
					of := database
					if made > 0 {
						of = trades[0].Staged
					}
					sql(t, of, ".dbconfig no_ckpt_on_close on\nPRAGMA wal_autocheckpoint=0;"+records("logged", 1))
					if err := os.Rename(of+"-wal", trades[0].Staged+"-wal.live"); err != nil {
						t.Fatal(err)
					}
					_ = os.Remove(of + "-shm")
				case "with HQ up since":
					sql(t, database, records("mixed", 1))
				}
				seeds := func(dir string) bool { return exists(filepath.Join(dir, seed)) }
				if !seeds(d.Seal) && !seeds(d.Seal+".restore") {
					t.Error("the cut left the archive's seed nowhere")
				}

				// Put back, and then not confirmed: the host is as it was.
				asked := 0
				err := d.Restore(t.Context(), archive, func(string) bool { asked++; return asked == 1 })
				if err == nil || asked != 2 || !strings.Contains(err.Error(), "not confirmed") {
					t.Fatalf("asked %d times, ended %v", asked, err)
				}
				held := f.holds(t)
				if want := map[string]string{"with the log set aside": "1001|700|1"}[cut]; want != "" {
					before["database"] = want
				} else if cut == "with HQ up since" && made == 0 {
					before["database"] = "1001|700|1"
				}
				if !maps.Equal(held, before) {
					t.Errorf("put back %q, want %q", held, before)
				}
				if !slices.Contains(f.active, hostcore.WebUnit) || !slices.Contains(f.active, heldTimer) {
					t.Errorf("HQ and its timers do not run: %v", f.active)
				}
				if exists(d.tradesPath()) || exists(d.Seal+".restore") {
					t.Error("what the cut restore staged outlived it")
				}
				if err := d.Restore(t.Context(), archive, func(string) bool { return true }); err != nil {
					t.Fatal(err)
				}
				if f.holds(t)["database"] != "300|0|0" || !seeds(d.Seal) {
					t.Errorf("the restore run again left %q", f.holds(t))
				}
			})
		}
	}
}

// killed runs a restore up to where it stops HQ and leaves the disk as a kill
// there does, none of its trades made: the trades it wrote down.
func (f *fakeHost) killed(t *testing.T, d *Deployer, archive string) []trade {
	t.Helper()
	staged := []string{filepath.Join(f.root, "volumes", restoreName), d.Seal + ".restore", d.tradesPath()}
	answer, stopped := f.Answer, false
	f.Answer = func(c hosttest.Call) error {
		if !stopped && c.Is("systemctl stop "+WebSocketUnit) {
			stopped = true
			for _, path := range staged {
				if err := os.Rename(path, path+".at-the-kill"); err != nil {
					t.Error(err)
				}
			}
			return c.Fails("killed")
		}
		return answer(c)
	}
	if err := d.Restore(t.Context(), archive, func(string) bool { return true }); err == nil || !stopped {
		t.Fatalf("the restore was not cut off: %v", err)
	}
	f.Answer = answer
	for _, path := range staged {
		if err := errors.Join(os.RemoveAll(path), os.Rename(path+".at-the-kill", path)); err != nil {
			t.Fatal(err)
		}
	}
	// A kill leaves HQ and its timers stopped.
	f.stop(func(string) bool { return true })
	trades, _, err := d.readTrades()
	if err != nil {
		t.Fatal(err)
	}
	return trades
}

// What a release before this one's restore left is not known to be needless,
// so it stands, and the restore says it may be all there is.
func TestWhatAnEarlierReleasesRestoreLeftIsKept(t *testing.T) {
	f, d, archive, seed := used(t)
	left := filepath.Join(f.root, "volumes", restoreName, Database)
	put(t, left, "the database it replaced")
	put(t, filepath.Join(d.Seal+".restore", seed), "the archive's seed")

	err := d.Restore(t.Context(), archive, func(string) bool { return true })

	if err == nil || !strings.Contains(err.Error(), "only copy") || !exists(left) || !exists(filepath.Join(d.Seal+".restore", seed)) {
		t.Errorf("what it left is gone, or was not said to be needed: %v", err)
	}
}
