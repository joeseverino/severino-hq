package host

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"syscall"

	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/internal/atomicdir"
	"github.com/joeseverino/severino-hq/controller/internal/atomicfile"
	"github.com/joeseverino/severino-hq/controller/internal/flock"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"github.com/joeseverino/severino-hq/controller/internal/sealing"
	"github.com/joeseverino/severino-hq/controller/secrets/project"
)

// restoreName is the docker volume an archive is readied in, which then keeps
// what the restore replaced until HQ serves, and the container that readies it.
const restoreName = "severino-hq-restore"

// notArchived is what an archive leaves out, and why.
const notArchived = "An archive leaves out what is uploaded again (the exports an extension reads, beside the database) and what the host holds or makes itself (host.json, the vault's secrets, certificates, HQ's sign-in keys)."

// staged is where a restore readies what takes the place of live, beside it,
// out of reach of the image that readies the database.
func staged(live string) string { return live + ".restore" }

// restoredSaid is the last line of a release phase that readied an archive's
// database (`manage.py release --restored`): its last act and what it ended.
var restoredSaid = regexp.MustCompile(`(?m)^restored=(.+)\|(.+)$`)

// Restore puts back HQ as the decrypted archive at from, or the directory one
// was extracted to, holds it, or changes nothing and says why. The archive is
// readied while HQ serves: read whole, its database checked, then migrated
// and its old work ended by this release's own release phase, on a volume of
// its own. goOn is asked with what a restore means; then HQ stops, the two
// trade places, and HQ starts. Where it does not serve, they trade back.
//
// The archive's database is opened first by the release's image, which has no
// network there and is lent no sealing key.
//
// What changes places is written down first (trades), so a restore cut off at
// any point is put back by the next one, before it begins its own. Until HQ
// serves what was restored, what it replaced is on the volume and beside the
// sealing seed, and nothing removes it.
func (d *Deployer) Restore(ctx context.Context, from string, goOn func(asked string) bool) (err error) {
	release, err := flock.Lock{Path: d.RestoreLock}.Exclusive(ctx)
	if err != nil {
		return fmt.Errorf("another restore may be under way: %w", err)
	}
	defer release()
	image, err := d.recorded()
	if err != nil {
		return err
	}
	stage, err := d.restoreStage(ctx)
	if err != nil {
		return err
	}
	if err := d.finishCut(ctx, image, stage, goOn); err != nil {
		return err
	}
	// Written before anything is staged, so what an earlier release left, which
	// it wrote down nowhere, is never taken for this one's.
	if err := d.writeTrades(nil); err != nil {
		return err
	}
	if stage, err = d.restoreStage(ctx); err != nil {
		return err
	}
	keep := false
	defer func() {
		if !keep {
			err = errors.Join(err, d.clearRestore(context.WithoutCancel(ctx)))
		}
	}()
	if err := d.unarchive(ctx, from, stage); err != nil {
		return fmt.Errorf("nothing was changed: %w", err)
	}
	fmt.Fprintln(d.Out, "[1/2] Checking the archive and readying its database.")
	acted, ended, err := d.ready(ctx, image, stage)
	if err != nil {
		return fmt.Errorf("nothing was changed: %w", err)
	}
	if !goOn("HQ goes back to its last act of " + acted + ", and then applies what it declared there over anything changed since.") {
		return errors.New("nothing was changed: the restore was not confirmed")
	}
	fmt.Fprintln(d.Out, "[2/2] Putting it in HQ's place.")
	trades, err := d.trades(ctx, stage)
	if err != nil {
		return err
	}
	keep, err = d.quieted(ctx, image, func() (stopped bool, err error) {
		if err := d.writeTrades(trades); err != nil {
			return false, fmt.Errorf("nothing was changed: %w", err)
		}
		err = d.trade(ctx, trades)
		if err == nil {
			err = d.run(ctx, "systemctl", "start", hostcore.WebUnit)
		}
		if err == nil {
			return false, nil
		}
		if failed := d.putBack(context.WithoutCancel(ctx), trades); failed != nil {
			return true, fmt.Errorf("%w; and what it replaced was not put back, so HQ is stopped: restore again, which puts it back first from the docker volume %s and %s: %w", err, restoreName, staged(d.Seal), failed)
		}
		return false, fmt.Errorf("HQ did not serve what was restored, so it is as it was: %w", err)
	})
	if err != nil {
		return err
	}
	err = d.setUp(ctx)
	fmt.Fprintf(d.Out, "HQ serves its database, uploads, exports and secrets as of %s.\nIt ended %s the archive held waiting or under way, paused every agent and signed everyone out.\n%s\n", acted, ended, notArchived)
	if err != nil {
		return fmt.Errorf("HQ serves what was restored, and its setup failed: %w", err)
	}
	return nil
}

// restoreStage makes the volume an archive is readied in, where there is none,
// and answers its directory.
func (d *Deployer) restoreStage(ctx context.Context) (string, error) {
	if err := d.run(ctx, "docker", "volume", "create", restoreName); err != nil {
		return "", err
	}
	return d.inspect(ctx, "volume", "{{.Mountpoint}}", restoreName)
}

// finishCut puts back what a restore cut off before this one had traded, once
// goOn agrees, and clears what it staged.
func (d *Deployer) finishCut(ctx context.Context, image, stage string, goOn func(asked string) bool) error {
	trades, written, err := d.readTrades()
	if err != nil {
		return err
	}
	if !written {
		left, err := os.ReadDir(stage)
		if _, sealErr := os.Lstat(staged(d.Seal)); err == nil && len(left) == 0 && errors.Is(sealErr, fs.ErrNotExist) {
			return nil
		}
		return errors.Join(err, fmt.Errorf("a restore by a release before this one was cut short, and the docker volume %s and %s may hold the only copy of HQ's database or its sealing seed: keep both until HQ is known to open every secret it holds", restoreName, staged(d.Seal)))
	}
	if len(trades) > 0 {
		if !goOn("A restore before this one was cut short. HQ first goes back to what it held before that one, and loses what it wrote since.") {
			return errors.New("nothing was changed: the restore was not confirmed")
		}
		if _, err := d.quieted(ctx, image, func() (stopped bool, err error) {
			if err := d.putBack(ctx, trades); err != nil {
				return true, fmt.Errorf("the restore before this one was not put back, so HQ is stopped, and the docker volume %s and %s hold the rest: %w", restoreName, staged(d.Seal), err)
			}
			return false, d.run(ctx, "systemctl", "start", hostcore.WebUnit)
		}); err != nil {
			return err
		}
		// The cut one had stopped what the setup starts.
		if err := d.setUp(ctx); err != nil {
			return err
		}
		fmt.Fprintln(d.Out, "HQ is as it was before the restore that was cut short.")
	}
	return d.clearRestore(ctx)
}

// clearRestore removes what a restore staged, once nothing of HQ's is there:
// the trades are forgotten first, so a cut among these is only more to clear.
func (d *Deployer) clearRestore(ctx context.Context) error {
	if err := d.writeTrades(nil); err != nil {
		return err
	}
	if err := errors.Join(os.RemoveAll(staged(d.Seal)), os.RemoveAll(staged(d.KeptDir)), os.RemoveAll(staged(d.SecretKey)), d.run(ctx, "docker", "volume", "rm", "--force", restoreName)); err != nil {
		return err
	}
	return os.Remove(d.tradesPath())
}

// quieted runs do with HQ's timers held and none of its runs under way, then
// starts what was up again, unless do says HQ is to stay stopped.
func (d *Deployer) quieted(ctx context.Context, image string, do func() (stopped bool, err error)) (stopped bool, err error) {
	held, release, err := d.hold(ctx)
	if err != nil {
		d.restart(held)
		return false, err
	}
	defer release()
	up, err := d.up(ctx)
	if err == nil {
		err = d.idle(ctx, image)
	}
	if err != nil {
		d.restart(held)
		return false, fmt.Errorf("nothing was changed: %w", err)
	}
	if stopped, err = do(); !stopped {
		d.restart(append(up, held...))
	}
	return stopped, err
}

// setUp sets the host up as its tree does, which starts every unit the release
// ships, those a host HQ was down on had not.
func (d *Deployer) setUp(ctx context.Context) error {
	runner, err := pinnedRunner(d.Lib)
	if err != nil {
		return err
	}
	return d.Setup(ctx, runner, d.Lib, SetupLog)
}

// ready checks what was unpacked and has image's release phase migrate its
// database and end its old work, and answers when its last act was and how
// much it ended.
func (d *Deployer) ready(ctx context.Context, image, stage string) (acted, ended string, err error) {
	database := filepath.Join(stage, Database)
	if err := d.intact(ctx, database); err != nil {
		return "", "", err
	}
	bell := filepath.Join(stage, "bell")
	if err := errors.Join(os.Mkdir(bell, 0o700), d.ownTree(stage)); err != nil {
		return "", "", err
	}
	run := d.beginRun()
	defer run.end()
	log, err := d.privateLog("restore")
	if err != nil {
		return "", "", err
	}
	defer log.Discard()
	var said bytes.Buffer
	web := d.copied(image, Copy{Name: restoreName, Label: run.label(), Volumes: map[string]string{"/data": restoreName}, RunDir: bell})
	docker := func(ctx context.Context, args ...string) *hostcore.Cmd { return d.Command(ctx, "docker", args...) }
	state, _ := releasePhase(ctx, docker, web, d.Rehearsal.Migrate, d.Rehearsal.Poll, io.MultiWriter(log, &said), "python", "manage.py", "release", "--restored")
	if err := log.Replace(); err != nil {
		return "", "", err
	}
	found := restoredSaid.FindStringSubmatch(said.String())
	if state != "ok" || found == nil {
		return "", "", fmt.Errorf("this release could not take the archive's database (%s); %s says why", state, filepath.Join(d.LogDir, "restore.log"))
	}
	key, held, err := heldSeed(staged(d.Seal))
	if err == nil && !held {
		key, _, err = heldSeed(d.Seal)
	}
	if err != nil {
		return "", "", err
	}
	sealed, err := d.Command(ctx, "sqlite3", database, "SELECT sealed FROM control_plane_sealedsecret UNION ALL SELECT \"grant\" FROM core_linkedaccount;").Said()
	if err != nil {
		return "", "", err
	}
	for value := range strings.FieldsSeq(sealed) {
		if id, _, err := sealing.Header(value); err != nil || id != key.ID {
			return "", "", errors.New("the archive's database holds a secret that neither its sealing seed nor this host's opens")
		}
	}
	return found[1], found[2], nil
}

// trade is one part of HQ's state changing places with the one readied: the
// one at Staged is Inode, which names it wherever it is, so whether the two
// have changed places is read from the disk, whatever cut a restore off.
type trade struct {
	Staged string `json:"staged"`
	Live   string `json:"live"`
	Inode  uint64 `json:"inode"`
}

// made is whether what was readied is in HQ's place.
func (t trade) made() (bool, error) {
	live, err := inode(t.Live)
	if err != nil {
		return false, err
	}
	return live == t.Inode, nil
}

// swap has the two change places. It undoes itself when run again.
func (t trade) swap() error {
	if filepath.Base(t.Live) == Database {
		return tradeDatabase(t.Staged, t.Live)
	}
	return atomicdir.Replace(t.Staged, t.Live)
}

func inode(path string) (uint64, error) {
	info, err := os.Lstat(path)
	if err != nil {
		return 0, err
	}
	stat, ok := info.Sys().(*syscall.Stat_t)
	if !ok {
		return 0, fmt.Errorf("%s has no inode to know it by", path)
	}
	return stat.Ino, nil
}

// trades is each part of HQ's state to change places with the one readied.
func (d *Deployer) trades(ctx context.Context, stage string) ([]trade, error) {
	data, err := d.dataDir(ctx)
	if err != nil {
		return nil, err
	}
	trades := []trade{{Staged: filepath.Join(stage, Database), Live: filepath.Join(data, Database)}}
	for _, name := range []string{"media", "exports"} {
		at, err := d.inspect(ctx, "volume", "{{.Mountpoint}}", volumeAt("/"+name).Name)
		if err != nil {
			return nil, err
		}
		trades = append(trades, trade{Staged: filepath.Join(stage, name), Live: at})
	}
	if _, held, err := heldSeed(staged(d.Seal)); err != nil {
		return nil, err
	} else if held {
		trades = append(trades, trade{Staged: staged(d.Seal), Live: d.Seal})
	}
	for _, live := range []string{d.KeptDir, d.SecretKey} {
		if _, err := os.Lstat(staged(live)); err == nil {
			trades = append(trades, trade{Staged: staged(live), Live: live})
		} else if !errors.Is(err, fs.ErrNotExist) {
			return nil, err
		}
	}
	for i := range trades {
		if trades[i].Inode, err = inode(trades[i].Staged); err != nil {
			return nil, err
		}
	}
	return trades, nil
}

// tradesPath is where a restore's trades are written down before the first is
// made, and forgotten once HQ serves: an empty list is one with nothing of
// HQ's staged.
func (d *Deployer) tradesPath() string { return filepath.Join(d.State, "restore.json") }

func (d *Deployer) writeTrades(trades []trade) error {
	data, err := json.Marshal(trades)
	if err != nil {
		return err
	}
	return atomicfile.WriteFile(d.tradesPath(), data, 0o600)
}

func (d *Deployer) readTrades() (trades []trade, written bool, err error) {
	data, err := os.ReadFile(d.tradesPath())
	if errors.Is(err, fs.ErrNotExist) {
		return nil, false, nil
	} else if err != nil {
		return nil, false, err
	}
	err = json.Unmarshal(data, &trades)
	return trades, true, err
}

// trade makes each of trades with HQ stopped, and publishes the sealing key HQ
// then has.
func (d *Deployer) trade(ctx context.Context, trades []trade) error {
	return d.halted(ctx, func() error {
		for _, each := range trades {
			if err := each.swap(); err != nil {
				return err
			}
		}
		return d.prepareSeal()
	}, WebSocketUnit, hostcore.WebUnit)
}

// putBack undoes those of trades that were made, as the disk says, with HQ
// stopped. Cut off itself, it goes on when run again.
func (d *Deployer) putBack(ctx context.Context, trades []trade) error {
	return d.halted(ctx, func() error {
		for _, each := range slices.Backward(trades) {
			made, err := each.made()
			if err != nil {
				return err
			}
			if filepath.Base(each.Live) == Database {
				if err := settleLogs(each.Staged, each.Live, made); err != nil {
					return err
				}
			}
			if !made {
				continue
			}
			if err := each.swap(); err != nil {
				return err
			}
		}
		return d.prepareSeal()
	}, WebSocketUnit, hostcore.WebUnit)
}

// settleLogs ends a tradeDatabase that was cut off, with the readied database
// at live or not yet: a log still set aside goes to the database it is of,
// unless HQ has served that one since, whose own log is there. The readied
// database has none, since ready closed it last.
func settleLogs(staged, live string, made bool) error {
	of := live
	if made {
		of = staged
	}
	for _, log := range databaseLogs {
		if _, err := os.Lstat(of + log); err == nil {
			continue
		}
		if err := renamed(staged+log+".live", of+log); err != nil {
			return err
		}
	}
	return nil
}

// databaseLogs are what SQLite keeps beside a database in WAL mode.
var databaseLogs = []string{"-wal", "-shm"}

// renamed renames from to to, where there is a from.
func renamed(from, to string) error {
	if err := os.Rename(from, to); !errors.Is(err, fs.ErrNotExist) {
		return err
	}
	return nil
}

// tradeDatabase puts the database at staged in the place of the one at live,
// and that one at staged, on one filesystem, with HQ stopped. A log stays
// beside its own database: SQLite would replay one it finds over whatever
// database has its name, so live's is out of the way before staged takes it.
func tradeDatabase(staged, live string) error {
	for _, log := range databaseLogs {
		if err := renamed(live+log, staged+log+".live"); err != nil {
			return err
		}
	}
	if err := atomicdir.Replace(staged, live); err != nil {
		for _, log := range databaseLogs {
			err = errors.Join(err, renamed(staged+log+".live", live+log))
		}
		return err
	}
	var err error
	for _, log := range databaseLogs {
		err = errors.Join(err, renamed(staged+log, live+log), renamed(staged+log+".live", staged+log))
	}
	return err
}

// idle refuses while a run started before the hold is still going, since
// stopping HQ under one leaves it half done, or where a deploy came first and
// another image than the one that readied the archive would serve it.
func (d *Deployer) idle(ctx context.Context, image string) error {
	if now, err := d.recorded(); err != nil || now != image {
		return errors.Join(err, errors.New("a deploy replaced the release meanwhile: restore again"))
	}
	for _, unit := range []string{AutomationUnit, ControllerUnit, BackupUnit} {
		state, err := d.unit(ctx, unit)
		if err != nil {
			return err
		}
		if state.up() || state.ActiveState == "activating" {
			return fmt.Errorf("%s is running: restore once it ends", unit)
		}
	}
	return nil
}

// unarchive extracts the archive at from, or copies the directory one was
// extracted to, to stage, and its secrets beside the ones they replace, out of
// reach of the image that readies the rest.
func (d *Deployer) unarchive(ctx context.Context, from, stage string) error {
	info, err := os.Stat(from)
	if err != nil {
		return err
	}
	if info.IsDir() {
		err = d.run(ctx, "cp", "-a", from+"/.", stage)
	} else if err = d.run(ctx, "tar", "--no-same-owner", "-xzf", from, "-C", stage); err != nil {
		err = fmt.Errorf("%w: it is not a whole, decrypted archive (age -d -i KEY -o restore.tar.gz ARCHIVE decrypts one, where its key is)", err)
	}
	if err != nil {
		return err
	}
	holds, err := os.ReadDir(stage)
	if err != nil {
		return err
	}
	parts := 0
	for _, entry := range holds {
		name := entry.Name()
		// The database is opened as root, so a link to another is none.
		if ours := (name == Database || name == archivedKey) && entry.Type().IsRegular() || (slices.Contains(archived, name) || name == archivedKept) && entry.IsDir(); !ours {
			return fmt.Errorf("it holds a %s no backup of HQ's does", name)
		}
		if slices.Contains([]string{Database, "media", "exports"}, name) {
			parts++
		}
	}
	if parts != 3 {
		return fmt.Errorf("it lacks %s, media or exports, which every backup of HQ's holds", Database)
	}
	if seal := filepath.Join(stage, "seal"); slices.ContainsFunc(holds, func(entry fs.DirEntry) bool { return entry.Name() == "seal" }) {
		if err := errors.Join(d.run(ctx, "cp", "-a", seal, staged(d.Seal)), os.RemoveAll(seal)); err != nil {
			return err
		}
	}
	return errors.Join(d.unarchiveKey(filepath.Join(stage, archivedKey)), d.unarchiveKept(ctx, filepath.Join(stage, archivedKept)))
}

// unarchiveKey stages the signing key at from, where the archive holds one, as
// prepareSecretKey keeps it.
func (d *Deployer) unarchiveKey(from string) error {
	key, err := os.ReadFile(from)
	if errors.Is(err, fs.ErrNotExist) {
		return nil
	}
	// The one it trades places with, which a host never set up has not.
	if err := errors.Join(err, d.prepareSecretKey(), atomicfile.WriteFile(staged(d.SecretKey), key, 0o400), os.Remove(from)); err != nil {
		return err
	}
	root, err := os.OpenRoot(filepath.Dir(d.SecretKey))
	if err != nil {
		return err
	}
	defer root.Close()
	return d.Owner(root, filepath.Base(staged(d.SecretKey)))
}

// unarchiveKept stages the connections in from, where the archive holds the
// host's, each encrypted for this machine. A host that reads its own from
// 1Password takes none.
func (d *Deployer) unarchiveKept(ctx context.Context, from string) error {
	entries, err := os.ReadDir(from)
	if errors.Is(err, fs.ErrNotExist) {
		return nil
	}
	config, configErr := LoadConfig(d.HostConfig)
	if err := errors.Join(err, configErr); err != nil {
		return err
	}
	if config.Connect != nil {
		if len(entries) > 0 {
			fmt.Fprintf(d.Out, "The archive's connections (%d) are left out: this host reads its own from its 1Password vault.\n", len(entries))
		}
		return os.RemoveAll(from)
	}
	if err := errors.Join(os.MkdirAll(d.KeptDir, 0o700), os.Mkdir(staged(d.KeptDir), 0o700)); err != nil {
		return err
	}
	for _, entry := range entries {
		ref := entry.Name()
		if !entry.Type().IsRegular() || !connections.ValidRef(ref) {
			return errors.New("it holds a connection no backup of HQ's does")
		}
		data, err := os.ReadFile(filepath.Join(from, ref))
		if err != nil {
			return err
		}
		kept, err := project.ReadKept(ref, data)
		if err != nil {
			return err
		}
		if err := d.Machine.keep(ctx, staged(d.KeptDir), ref, kept); err != nil {
			return err
		}
	}
	return os.RemoveAll(from)
}

// halted runs do with HQ stopped and unable to start, stopping units. Where it
// fails, HQ's port is stopped too, so a request that comes starts nothing.
func (d *Deployer) halted(ctx context.Context, do func() error, units ...string) (err error) {
	// A request the held port queues starts HQ, which waits for this first.
	release, err := flock.Lock{Path: d.WebLock, Wait: StopBound}.Exclusive(ctx)
	if err != nil {
		return err
	}
	defer func() {
		if err != nil {
			err = errors.Join(err, d.run(ctx, "systemctl", "stop", WebSocketUnit))
		}
		release()
	}()
	if err := d.run(ctx, "systemctl", append([]string{"stop"}, units...)...); err != nil {
		return fmt.Errorf("could not stop HQ to replace its database: %w", err)
	}
	return do()
}
