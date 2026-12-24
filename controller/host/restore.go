package host

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"

	"github.com/joeseverino/severino-hq/controller/internal/atomicdir"
	"github.com/joeseverino/severino-hq/controller/internal/flock"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"github.com/joeseverino/severino-hq/controller/internal/sealing"
)

// restoreName is the docker volume an archive is readied in, which then keeps
// what the restore replaced until HQ serves, and the container that readies it.
const restoreName = "severino-hq-restore"

// notArchived is what an archive leaves out, and why.
const notArchived = "An archive leaves out what is uploaded again (the exports an extension reads, beside the database) and what the host holds or makes itself (host.json, the vault's secrets, certificates, HQ's sign-in key)."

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
func (d *Deployer) Restore(ctx context.Context, from string, goOn func(asked string) bool) (err error) {
	image, err := d.recorded()
	if err != nil {
		return err
	}
	if err := d.run(ctx, "docker", "volume", "create", restoreName); err != nil {
		return err
	}
	stage, err := d.inspect(ctx, "volume", "{{.Mountpoint}}", restoreName)
	if err != nil {
		return err
	}
	seal := d.Seal + ".restore"
	if left, _ := os.ReadDir(stage); len(left) > 0 {
		return fmt.Errorf("a restore before this one was cut short, and the docker volume %s and %s hold what it had not put back: remove both to go on without it", restoreName, seal)
	}
	keep := false
	defer func() {
		if !keep {
			err = errors.Join(err, os.RemoveAll(seal), d.run(context.WithoutCancel(ctx), "docker", "volume", "rm", "--force", restoreName))
		}
	}()
	if err := d.unarchive(ctx, from, stage, seal); err != nil {
		return fmt.Errorf("nothing was changed: %w", err)
	}
	fmt.Fprintln(d.Out, "[1/2] Checking the archive and readying its database.")
	acted, ended, err := d.ready(ctx, image, stage, seal)
	if err != nil {
		return fmt.Errorf("nothing was changed: %w", err)
	}
	if !goOn("HQ goes back to its last act of " + acted + ", and then applies what it declared there over anything changed since.") {
		return errors.New("nothing was changed: the restore was not confirmed")
	}
	fmt.Fprintln(d.Out, "[2/2] Putting it in HQ's place.")
	trades, err := d.trades(ctx, stage, seal)
	if err != nil {
		return err
	}
	held, release, err := d.hold(ctx)
	if err != nil {
		d.restart(held)
		return err
	}
	defer release()
	up, err := d.up(ctx)
	if err == nil {
		err = d.idle(ctx, image)
	}
	if err != nil {
		d.restart(held)
		return fmt.Errorf("nothing was changed: %w", err)
	}
	// Once HQ stops, what was up starts again, unless what HQ reads is not whole.
	defer func() {
		if !keep {
			d.restart(append(up, held...))
		}
	}()
	traded, err := d.trade(ctx, trades)
	if err == nil {
		err = d.run(ctx, "systemctl", "start", hostcore.WebUnit)
	}
	if err != nil {
		slices.Reverse(traded)
		if _, failed := d.trade(context.WithoutCancel(ctx), traded); failed != nil {
			keep = true
			return fmt.Errorf("%w; and what it replaced was not put back, so HQ is stopped, and the docker volume %s and %s hold the rest: %w", err, restoreName, seal, failed)
		}
		return fmt.Errorf("HQ did not serve what was restored, so it is as it was: %w", err)
	}
	// It starts every unit the release ships, those a host HQ was down on had not.
	runner, err := pinnedRunner(d.Lib)
	if err == nil {
		err = d.Setup(ctx, runner, d.Lib)
	}
	fmt.Fprintf(d.Out, "HQ serves its database, uploads, exports and sealing seed as of %s.\nIt ended %s the archive held waiting or under way, paused every agent and signed everyone out.\n%s\n", acted, ended, notArchived)
	if err != nil {
		return fmt.Errorf("HQ serves what was restored, and its setup failed: %w", err)
	}
	return nil
}

// ready checks what was unpacked and has image's release phase migrate its
// database and end its old work, and answers when its last act was and how
// much it ended.
func (d *Deployer) ready(ctx context.Context, image, stage, seal string) (acted, ended string, err error) {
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
	web := Web{Image: image, Copy: &Copy{
		Name: restoreName, Label: run.label(), Volumes: map[string]string{"/data": restoreName},
		RunDir: bell, AppEnv: filepath.Join(d.Rehearsal.SecretDir, "web", hostcore.AppEnvName),
	}}
	docker := func(ctx context.Context, args ...string) *hostcore.Cmd { return d.Command(ctx, "docker", args...) }
	state, _ := releasePhase(ctx, docker, web, d.Rehearsal.Migrate, d.Rehearsal.Poll, io.MultiWriter(log, &said), "python", "manage.py", "release", "--restored")
	if err := log.Replace(); err != nil {
		return "", "", err
	}
	found := restoredSaid.FindStringSubmatch(said.String())
	if state != "ok" || found == nil {
		return "", "", fmt.Errorf("this release could not take the archive's database (%s); %s says why", state, filepath.Join(d.LogDir, "restore.log"))
	}
	key, held, err := heldSeed(seal)
	if err == nil && !held {
		key, _, err = heldSeed(d.Seal)
	}
	if err != nil {
		return "", "", err
	}
	sealed, err := d.Command(ctx, "sqlite3", database, "SELECT sealed FROM control_plane_sealedsecret;").Said()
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

// trades is each part of HQ's state changing places with the one readied.
// Each undoes itself when run again.
func (d *Deployer) trades(ctx context.Context, stage, seal string) ([]func() error, error) {
	data, err := d.dataDir(ctx)
	if err != nil {
		return nil, err
	}
	trades := []func() error{func() error { return tradeDatabase(filepath.Join(stage, Database), filepath.Join(data, Database)) }}
	for _, name := range []string{"media", "exports"} {
		at, err := d.inspect(ctx, "volume", "{{.Mountpoint}}", volumeAt("/"+name).Name)
		if err != nil {
			return nil, err
		}
		trades = append(trades, func() error { return atomicdir.Replace(filepath.Join(stage, name), at) })
	}
	if _, held, _ := heldSeed(seal); held {
		trades = append(trades, func() error { return atomicdir.Replace(seal, d.Seal) })
	}
	return trades, nil
}

// trade makes each of trades with HQ stopped, publishes the sealing key HQ then
// has, and answers those it made.
func (d *Deployer) trade(ctx context.Context, trades []func() error) (made []func() error, err error) {
	err = d.halted(ctx, func() error {
		for _, trade := range trades {
			if err := trade(); err != nil {
				return err
			}
			made = append(made, trade)
		}
		return d.prepareSeal()
	}, WebSocketUnit, hostcore.WebUnit)
	return made, err
}

// tradeDatabase puts the database at staged in the place of the one at live,
// and that one at staged, on one filesystem, with HQ stopped. A log stays
// beside its own database: SQLite would replay one it finds over whatever
// database has its name, so live's is out of the way before staged takes it.
func tradeDatabase(staged, live string) error {
	move := func(from, to string) error {
		if err := os.Rename(from, to); !errors.Is(err, fs.ErrNotExist) {
			return err
		}
		return nil
	}
	logs := []string{"-wal", "-shm"}
	for _, log := range logs {
		if err := move(live+log, staged+log+".live"); err != nil {
			return err
		}
	}
	if err := atomicdir.Replace(staged, live); err != nil {
		for _, log := range logs {
			err = errors.Join(err, move(staged+log+".live", live+log))
		}
		return err
	}
	var err error
	for _, log := range logs {
		err = errors.Join(err, move(staged+log, live+log), move(staged+log+".live", staged+log))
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
// extracted to, to stage, and its sealing seed to seal, out of reach of the
// image that readies the rest.
func (d *Deployer) unarchive(ctx context.Context, from, stage, seal string) error {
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
	parts, sealed := 0, false
	for _, entry := range holds {
		name := entry.Name()
		// The database is opened as root, so a link to another is none.
		if ours := name == Database && entry.Type().IsRegular() || slices.Contains(archived, name) && entry.IsDir(); !ours {
			return fmt.Errorf("it holds a %s no backup of HQ's does", name)
		}
		if name == "seal" {
			sealed = true
		} else {
			parts++
		}
	}
	if parts != 3 {
		return fmt.Errorf("it lacks %s, media or exports, which every backup of HQ's holds", Database)
	}
	if !sealed {
		return nil
	}
	return errors.Join(d.run(ctx, "cp", "-a", filepath.Join(stage, "seal"), seal), os.RemoveAll(filepath.Join(stage, "seal")))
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
