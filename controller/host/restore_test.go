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
	"github.com/joeseverino/severino-hq/controller/secrets/project"
)

// sqlScript runs statements on a database as HQ would open it and prints what
// they answer, leaving its log as a crash does where told to.
const sqlScript = `import sqlite3, sys
path, statements, crash = sys.argv[1:]
db = sqlite3.connect(path, isolation_level=None)
if crash:
    db.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
    db.execute("PRAGMA wal_autocheckpoint=0")
for statement in filter(str.strip, statements.split(";")):
    for row in db.execute(statement):
        print(*row, sep="|")
db.close()`

// sql runs statements on the database at path and answers what they print.
func sql(t *testing.T, path, statements string) string { return queried(t, path, statements, "") }

// crashed is sql, by a program that ends with its log unread.
func crashed(t *testing.T, path, statements string) { queried(t, path, statements, "crash") }

func queried(t *testing.T, args ...string) string {
	t.Helper()
	out, err := exec.CommandContext(t.Context(), "python3", append([]string{"-c", sqlScript}, args...)...).CombinedOutput()
	if err != nil {
		t.Fatalf("python3 %v: %v %s", args, err, out)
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

// connected has the host keep a connection under ref with that token.
func (f *fakeHost) connected(t *testing.T, ref, token string) {
	t.Helper()
	if err := f.machine.keep(t.Context(), f.machine.KeptDir, ref, project.Kept{Provider: "portainer", Settings: map[string]string{"API_TOKEN": token}}); err != nil {
		t.Fatal(err)
	}
}

// usedOn is used, on the host f, which keeps its own connections, one of them
// damaged, and which is by then another machine.
func usedOn(t *testing.T, f *fakeHost) (_ *fakeHost, d *Deployer, archive, seed string) {
	t.Helper()
	f.keeps("one")
	f.connected(t, "portainer", "token-one")
	put(t, filepath.Join(f.machine.KeptDir, "damaged"), "cut sho")
	put(t, f.machine.SecretKey, "key-one")
	privkey := filepath.Join(f.machine.ACME, "certificate", "example", "privkey.pem")
	put(t, privkey, "certificate-one")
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
		"CREATE TABLE queue (work TEXT); INSERT INTO queue VALUES ('old');"+records("before", 300))
	// The pass reads an archive as the controller's group, so it is never in
	// place without it.
	f.machine.Lend = func(string) error {
		if placed := archives(t, f.machine.Backups); slices.ContainsFunc(placed, func(path string) bool { return IsArchive(filepath.Base(path)) }) {
			t.Errorf("%v is in place before it is lent", placed)
		}
		return nil
	}
	// The damaged one fails the run, which wrote the archive all the same.
	if err := f.backup(t, settings); err == nil || !strings.Contains(err.Error(), "/damaged is unreadable on this server") || strings.Contains(err.Error(), "/portainer") {
		t.Fatalf("a connection that does not open ended the backup with %v", err)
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

	crashed(t, database, records("after", 700))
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
	if err := errors.Join(os.RemoveAll(f.machine.KeptDir), os.Remove(f.machine.SecretKey)); err != nil {
		t.Fatal(err)
	}
	f.keeps("another")
	f.connected(t, "later", "token-later")
	put(t, f.machine.SecretKey, "key-later")
	put(t, privkey, "certificate-later")

	f.readies(t, strings.TrimSuffix(seed, ".seed"))
	return f, d, archive, seed
}

// readies has the host hold a restore's volume, and its image's release phase
// ready a database there whose secrets open with the key sealedTo names.
func (f *fakeHost) readies(t *testing.T, sealedTo string) {
	readied := filepath.Join(f.root, "volumes", restoreName)
	f.Over(func(c hosttest.Call) (bool, error) {
		switch {
		case c.Is("docker volume create " + restoreName):
			return true, os.MkdirAll(readied, 0o700)
		case c.Is("docker volume rm --force " + restoreName):
			return true, os.RemoveAll(readied)
		case c.Is("docker run ") && strings.HasSuffix(c.Line, " release --restored"):
			for _, secret := range []string{"seal", "acme", archivedKey, archivedKept} {
				if exists(filepath.Join(readied, secret)) {
					t.Errorf("the image that readies the database is lent the archive's %s", secret)
				}
			}
			sql(t, filepath.Join(readied, Database), "DELETE FROM queue;")
			return true, c.Says("restored=Dec 23, 2026|1 piece of work|" + sealedTo + "\n")
		case c.Is("tar "), c.Is("cp -a ") && strings.Contains(c.Line, restoreName):
			return true, c.Runs()
		}
		return false, nil
	})
}

func (f *fakeHost) volume(name string, beneath ...string) string {
	return filepath.Join(append([]string{f.root, "volumes", "severino-hq_severino_" + name}, beneath...)...)
}

// holds is what HQ's volumes and seal hold, its signing key and each
// connection the host keeps that opens, by its token, the database by its
// records in all, those written after the backup, and its queue. Reading it
// replays a log.
func (f *fakeHost) holds(t *testing.T) map[string]string {
	t.Helper()
	held := map[string]string{"database": sql(t, filepath.Join(f.data(), Database),
		"SELECT count(*), count(CASE WHEN name LIKE 'after-%' THEN 1 END), (SELECT count(*) FROM queue) FROM record;")}
	for name, dir := range map[string]string{"media": f.volume("media"), "exports": f.volume("exports"), "seal": f.machine.Seal, "acme": f.machine.ACME} {
		for path, body := range treeText(t, dir) {
			held[name+"/"+path] = body
		}
	}
	held["key"] = text(f.machine.SecretKey)
	kept, _, err := f.machine.kept(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	for ref, each := range kept {
		held["connections/"+ref] = each.Settings["API_TOKEN"]
	}
	return held
}

// The restore drill: an archive restored over a host in use is the archive's
// database, with what it held queued ended, its uploads, exports, seed, signing
// key and connections, which this machine opens, and nothing written after it,
// from the file or the directory it was extracted to; and HQ and what was up
// beside it run again. The second host reaches the controller's state through
// a link, which its backup and its restore follow, and reads its connections
// from 1Password, so it takes none.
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
			put(t, f.machine.HostConfig, hostJSON)
		}
		// A cut from here on leaves HQ serving what was restored, and taking writes.
		f.Over(func(c hosttest.Call) (bool, error) {
			if trades, err := d.readTrades(); isSetup(c.Line) && (err != nil || len(trades) != 0) {
				t.Errorf("the next restore would take this one back: %v, %v", trades, err)
			}
			return false, nil
		})
		if err := d.Restore(t.Context(), archive, func(asked string) bool { return strings.Contains(asked, "Dec 23, 2026") }); err != nil {
			t.Fatal(err)
		}
		connection, token := "connections/portainer", "token-one"
		if extracted {
			connection, token = "connections/later", "token-later"
		}
		if left := strings.Contains(f.out.String(), "The archive's connections (1) are skipped"); left != extracted {
			t.Errorf("the connections left out are said: %v", left)
		}
		if held, want := f.holds(t), map[string]string{
			"key": "key-one", connection: token,
			"database": "300|0|0", "media/receipts/receipt.txt": "receipt-proof\n", "media/receipts/latest": "-> receipt.txt",
			"acme/certificate/example/privkey.pem": "certificate-one",
			"exports/report.txt":                   "export-proof\n", "seal/" + seed: strings.Repeat("\x01", sealing.SeedSize),
		}; !maps.Equal(held, want) {
			t.Errorf("restored %q, want %q", held, want)
		}
		for _, unit := range []string{hostcore.WebUnit, heldTimer} {
			if !slices.Contains(f.active, unit) {
				t.Errorf("%s does not run after the restore: %v", unit, f.active)
			}
		}
		if exists(f.volume("..", restoreName)) || exists(staged(d.Seal)) || exists(staged(d.ACME)) || exists(staged(d.KeptDir)) || exists(staged(d.SecretKey)) {
			t.Error("what the restore replaced outlived it")
		}
	}
}

// A restore that cannot be the whole archive, served, leaves the host as it
// was, its log with it, and says why.
func TestARestoreThatCannotBeWholeChangesNothingAndSaysWhy(t *testing.T) {
	for says, arrange := range map[string]func(f *fakeHost, archive string){
		"complete and decrypted": func(_ *fakeHost, archive string) { _ = os.Truncate(archive, 600) },
		"has a " + Database: func(f *fakeHost, archive string) {
			linked := filepath.Join(filepath.Dir(archive), "linked")
			err := errors.Join(os.Mkdir(linked, 0o700), os.Symlink("/dev/null", filepath.Join(linked, Database)),
				exec.CommandContext(f.t.Context(), "tar", "-czf", archive, "-C", linked, Database).Run())
			if err != nil {
				f.t.Fatal(err)
			}
		},
		"not confirmed":                     func(*fakeHost, string) {},
		"neither its own key nor":           func(f *fakeHost, _ string) { f.readies(f.t, "0a1b2c3d") },
		AutomationUnit:                      func(f *fakeHost, _ string) { f.active = append(f.active, AutomationUnit) },
		"couldn't run on the restored data": func(f *fakeHost, _ string) { f.fail = []string{"systemctl start " + hostcore.WebUnit} },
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
			if held["database"] != "1000|700|1" || held["media/receipts/later.txt"] == "" || held["exports/later.txt"] == "" || held["key"] != "key-later" || held["connections/later"] == "" || held["acme/certificate/example/privkey.pem"] != "certificate-later" || len(held) != 10 {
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
	const pastEach = 7 // the database, media, exports, the seed, the certificates, the connections and the signing key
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
					crashed(t, of, records("logged", 1))
					if err := os.Rename(of+"-wal", trades[0].Staged+"-wal.live"); err != nil {
						t.Fatal(err)
					}
					_ = os.Remove(of + "-shm")
				case "with HQ up since":
					sql(t, database, records("mixed", 1))
				}
				seeds := func(dir string) bool { return exists(filepath.Join(dir, seed)) }
				if !seeds(d.Seal) && !seeds(staged(d.Seal)) {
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
				if exists(d.tradesPath()) || exists(staged(d.Seal)) {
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
	staged := []string{filepath.Join(f.root, "volumes", restoreName), staged(d.Seal), staged(d.ACME), staged(d.KeptDir), staged(d.SecretKey), d.tradesPath()}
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
	trades, err := d.readTrades()
	if err != nil {
		t.Fatal(err)
	}
	return trades
}

// A restore cut off before its trades had staged copies alone, which the next
// one clears unasked and takes nothing of.
func TestWhatARestoreCutBeforeItsTradesStagedIsCleared(t *testing.T) {
	f, d, archive, seed := used(t)
	put(t, filepath.Join(f.root, "volumes", restoreName, "media", "cut.txt"), "staged")
	put(t, filepath.Join(staged(d.Seal), "cut.seed"), "staged")

	asked := 0
	if err := d.Restore(t.Context(), archive, func(string) bool { asked++; return true }); err != nil || asked != 1 {
		t.Fatalf("asked %d times, ended %v", asked, err)
	}

	if held := f.holds(t); held["media/cut.txt"] != "" || held["seal/cut.seed"] != "" || held["seal/"+seed] == "" {
		t.Errorf("it restored what the cut one staged: %q", held)
	}
}
