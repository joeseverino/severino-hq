package host

import (
	"bufio"
	"bytes"
	"context"
	"encoding/base64"
	"errors"
	"fmt"
	"io"
	"maps"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"time"

	"github.com/joeseverino/severino-hq/controller/internal/clock"
	"github.com/joeseverino/severino-hq/controller/internal/flock"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"

	"github.com/joeseverino/severino-hq/controller/internal/atomicdir"
	"github.com/joeseverino/severino-hq/controller/internal/atomicfile"
)

// BuildSource is the repository this program was built from, owner/name,
// set by the image build from the source it labels the image with. What a
// deploy accepts is derived from it, so a fork deploys its own images and a
// build that names no source deploys nothing.
var BuildSource string

var sourceNamed = regexp.MustCompile(`^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$`)

// Source is a repository a deploy accepts images from.
type Source string

// Composition is the source's composed image, which its compose workflow
// signs. A different repository would be someone else's code.
func (s Source) Composition() string { return "ghcr.io/" + strings.ToLower(string(s)) + "/composition" }

// Signer is the certificate identity a deployable image is signed with: the
// source's workflow at the ref deploy/outcomes.json's signer names.
func (s Source) Signer() string {
	return `^https://github\.com/` + regexp.QuoteMeta(string(s)+"/"+signerWorkflow+"@"+signerRef) + `$`
}

// Runner is the source's automation worker image. CI builds it beside the
// host image, and the compose workflow signs it with the composition that
// pins it (AutomationImage).
func (s Source) Runner() string { return "ghcr.io/" + strings.ToLower(string(s)) + "/runner" }

// Deployable returns image when it is a digest-pinned reference to the
// source's composition. The sudoers rule lets the caller choose this
// argument, and it decides what root runs as a container.
func (s Source) Deployable(image string) (string, error) { return s.pinnedTo(s.Composition(), image) }

// RunnerImage returns image when it is a digest-pinned reference to the
// source's runner image: what a release may pin as its worker.
func (s Source) RunnerImage(image string) (string, error) { return s.pinnedTo(s.Runner(), image) }

func (s Source) pinnedTo(name, image string) (string, error) {
	if !sourceNamed.MatchString(string(s)) {
		return "", errors.New("this build names no source repository, so it deploys nothing")
	}
	if !regexp.MustCompile(`^` + regexp.QuoteMeta(name) + `@sha256:[0-9a-f]{64}$`).MatchString(image) {
		return "", fmt.Errorf("refusing %q: not a digest-pinned reference to %s", image, name)
	}
	return image, nil
}

// Deployer holds what a deploy needs beyond the machine.
type Deployer struct {
	*Machine
	// Source is the repository whose signed composition is deployable.
	Source Source
	// Cosign is root's own verifier, outside the tree a deploy replaces.
	Cosign string
	// Drain bounds the wait for a run that started before the deploy.
	Drain, Poll time.Duration
	// FreeBytes is the floor of free space a deploy needs on FreeOn, the
	// filesystem docker keeps images on.
	FreeBytes uint64
	FreeOn    string
	// Rehearsal is where a release rehearses itself before it is installed.
	Rehearsal Rehearsal
	// Lock is the deploy lock (DeployLock on a host), held from the hold to the
	// deploy's end so the unit socket starts nothing the hold stopped, and
	// WebLock (WebLock on a host) while the database is put back.
	Lock, WebLock string
	// Asks is where the web's supervisor takes a handover (WebAsksDir on a
	// host).
	Asks Asks
}

// What a deploy runs beside the live app, it runs at the lowest CPU weight
// its cgroup can hold: the rehearsal's containers (a `docker exec` into one,
// the page walk's among them, joins its cgroup), its dry runs, each setup's
// container, and the runner's job, whose unit is given background's lines.
// The live container sets no CPU share, so its cgroup keeps the kernel's
// default weight of 100 against their 1. A weight only splits time two
// cgroups both want: on an idle host a rehearsal takes whole cores, and the
// moment the live app wants them it gets 100 of every 101 slices, so a page
// waits on nothing a deploy does. 1 is the floor of both mechanisms: Docker's
// least share, 2, which runc writes as cpu.weight 1
// (opencontainers/cgroups ConvertCPUSharesToCgroupV2Value), and systemd's
// least CPUWeight. A weight is never a cap, so nothing is slowed for its own
// sake. Where a program reads production's database for its copy, and in
// the units, it also reads in the idle IO class.
var (
	backgroundContainer = []string{"--cpu-shares", "2"}
	background          = []string{"CPUWeight=1", "IOSchedulingClass=idle"}
)

// deployLockWait bounds how long a deploy waits out a unit request that
// holds the deploy lock shared: past the longest one may run
// (severino-hq-unit@'s RuntimeMaxSec), so the lock still held then is held by
// something other than a request.
const deployLockWait = 6 * time.Minute

// verified refuses image unless root's cosign finds it signed by the
// source's compose workflow. image is pinned by digest, so what is verified
// is what is pulled and run. The refusal is the deploy's outcome, so the
// deployment says its signature was refused.
func (d *Deployer) verified(ctx context.Context, image, what string) error {
	if err := d.run(ctx, d.Cosign, "verify",
		"--certificate-oidc-issuer", signerIssuer,
		"--certificate-identity-regexp", d.Source.Signer(), image); err != nil {
		return outcomeError{fmt.Errorf("refusing to deploy %s: %s is not signed by this repository's compose workflow", image, what), DeployRefused}
	}
	return nil
}

// Deploy is the first half, run by the release already on the host: it
// verifies and pulls the image, then hands over to the image's own hq-host,
// so the release being installed is the one that installs it.
// credentials holds "user\ntoken\n", or nothing for a host with its own.
func (d *Deployer) Deploy(ctx context.Context, image string, credentials io.Reader) (err error) {
	image, err = d.Source.Deployable(image)
	if err != nil {
		return err
	}
	// Everything this deploy stages lives here, the registry credential with
	// it, and the release removes it whether it succeeds or not.
	stage, err := os.MkdirTemp(d.Runtime, "severino-hq-release.")
	if err != nil {
		return err
	}
	defer func() {
		if err != nil {
			os.RemoveAll(stage)
		}
	}()
	config, err := d.registryConfig(stage, credentials)
	if err != nil {
		return err
	}
	env := []string{"PATH=" + hostcore.RootPath}
	if config != "" {
		env = append(env, "DOCKER_CONFIG="+config)
		d.Command = withEnv(d.Command, env)
	}
	// The signature is checked here, by root, and nowhere before it: the
	// runner that asked for this deploy is the party the sudoers rule
	// distrusts, and the shape above is exactly what a stolen registry token
	// could also push.
	if err := d.verified(ctx, image, "it"); err != nil {
		return err
	}
	fmt.Fprintln(d.Out, "Signature verified.")
	// Read before the prune below, so a release image it pulls again is one
	// the prune keeps.
	running, err := d.runningExtensions(ctx)
	if err != nil {
		return fmt.Errorf("refusing to deploy %s: %w", image, err)
	}
	d.prune(ctx, d.standing()...)
	if free, _, err := hostcore.Statfs(d.FreeOn); err == nil && free < d.FreeBytes {
		return fmt.Errorf("a deploy needs %d MiB free; %d MiB are", d.FreeBytes>>20, free>>20)
	}
	if err := d.private(ctx, "Image pull", "pull", "docker", "pull", image); err != nil {
		return err
	}
	if err := d.keepsExtensions(ctx, image, running); err != nil {
		return err
	}
	next := filepath.Join(stage, "hq-host")
	// --pull never: what is copied out is the image verified above, or nothing.
	if err := d.copyOut(ctx, image, "/app/deploy/bin/hq-host", next); err != nil {
		return err
	}
	release := d.Command(ctx, next, "release", "--stage", stage, image)
	release.Env = env
	if err := release.Exec(); err != nil {
		return fmt.Errorf("could not hand over to the release's hq-host: %w", err)
	}
	return nil
}

// Release is the second half, run from the image being deployed. It makes
// the accounts and directories the release's units name (preinstall) and
// rehearses the release on a copy of production's data (Rehearsal), then
// replaces the root-owned tree with the image's and installs the image's web
// unit before HQ serves it, so HQ comes up as the new release defines it;
// once HQ is healthy it installs the rest. If any of it fails, the previous
// image, tree and units are put back, HQ serves them again and the host is set
// up as the previous release sets it up.
func (d *Deployer) Release(ctx context.Context, image string) error {
	image, err := d.Source.Deployable(image)
	if err != nil {
		return err
	}
	if _, err := d.recorded(); err != nil {
		return err
	}
	// Before anything live is held: a release refused here leaves production
	// running as it was, with only what preinstall adds beside it. The
	// programs its units run come first, at this release's pins and the
	// verifier among them, so each setup after, a rollback's included, finds
	// them in place without the network.
	if err := d.Programs(ctx); err != nil {
		return err
	}
	runner, err := d.pullRunner(ctx, image)
	if err != nil {
		return err
	}
	tree, err := d.stageTree(ctx, image)
	if err != nil {
		return err
	}
	defer os.RemoveAll(tree)
	if err := d.preinstall(ctx, tree); err != nil {
		return err
	}
	overlap, err := d.rehearse(ctx, image, tree)
	if err != nil {
		return err
	}
	if err := d.replace(ctx, image, runner, overlap); err != nil {
		return err
	}
	return d.verifyRelease(ctx)
}

// recorded is the image the host's release records.
func (d *Deployer) recorded() (string, error) {
	image, err := os.ReadFile(d.ReleasePath())
	if err != nil {
		return "", fmt.Errorf("no release is recorded to roll back to: %w", err)
	}
	return strings.TrimSpace(string(image)), nil
}

// Replace is a release from its hold on, of an image this host holds, with
// the runner the image's tree pins: what a rehearsal said of its overlap is
// taken as given, and nothing is verified or rehearsed.
func (d *Deployer) Replace(ctx context.Context, image, overlap string) error {
	image, err := Pinned(image)
	if err != nil {
		return err
	}
	pin, err := d.fileOf(ctx, image, "/app/"+AutomationImage)
	if err != nil {
		return err
	}
	runner, err := Pinned(strings.TrimSpace(string(pin)))
	if err != nil {
		return err
	}
	return d.replace(ctx, image, runner, overlap)
}

// replace puts the release image is in the place of the one recorded, or
// leaves that one: overlap is what the rehearsal said of the two running at
// once ("yes", or why not).
func (d *Deployer) replace(ctx context.Context, image, runner, overlap string) (err error) {
	previous, err := d.recorded()
	if err != nil {
		return err
	}
	held, release, err := d.hold(ctx)
	if err != nil {
		d.restart(held)
		return err
	}
	// Deferred first, so it is released after a rollback restarts what was held.
	defer release()
	kept, err := d.keep(ctx, previous)
	if err != nil {
		d.restart(held)
		return err
	}
	defer os.RemoveAll(kept.tree)
	kept.overlaps = overlap == "yes"
	defer func() {
		if err == nil {
			return
		}
		// A rollback that fails leaves neither release known to be running.
		if failed := d.rollBack(kept, held); failed != nil {
			err = outcomeError{fmt.Errorf("%w; and the rollback failed, so production's state is unknown: %w", err, failed), DeployRollbackFailed}
		}
	}()

	if err := d.Sync(ctx, image); err != nil {
		return err
	}
	fmt.Fprintln(d.Out, "Tree synced from the image.")
	// The web unit and every drop-in, so HQ comes up as this release defines it.
	if err := d.Setup(ctx, runner, d.Lib, "web"); err != nil {
		return err
	}
	if err := d.Record(image); err != nil {
		return err
	}
	// HQ reads the public sealing key as it starts, so a host that has none
	// yet gets it now rather than at the next start.
	if err := d.prepareSeal(); err != nil {
		return err
	}
	// Where the two may run at once, the new image's release phase migrates and
	// its web starts while the one before serves (WebRunner.handOver). Where
	// they may not, that one stops first, and systemd holds HQ's port
	// meanwhile, so a request that comes waits. Either returns once HQ answers
	// its health check on the new image, or fails, a migration that failed or
	// ran out of time among the ways.
	why := ""
	switch {
	case !kept.overlaps:
		why = "the two may not run on one schema (" + overlap + ")"
	case !d.handsOver(kept.units):
		why = "its unit, or the program that runs it, is not this release's"
	}
	if kept.overlaps = why == ""; kept.overlaps {
		fmt.Fprintln(d.Out, "HQ is handed over to the new image while the previous one serves.")
		err = d.handOver(ctx, image)
	} else {
		fmt.Fprintln(d.Out, "HQ restarts on the new image: "+why+".")
		err = d.restartWeb(ctx, kept.units)
	}
	if err != nil {
		_ = d.private(context.WithoutCancel(ctx), "Application failure diagnostics", "application-failure",
			"journalctl", "--unit", hostcore.WebUnit, "--lines", "80", "--no-pager")
		return fmt.Errorf("the new image did not become healthy: %w", err)
	}
	fmt.Fprintln(d.Out, "HQ is healthy on the new image.")
	// The whole setup starts every unit the release ships, what was held
	// among them, and what starts a controller pass last.
	if err := d.Setup(ctx, runner, d.Lib); err != nil {
		return err
	}
	// The release stands, so the copy is not needed; the backups hold that state.
	if err := removeIn(kept.data, SchemaSnapshot); err != nil {
		fmt.Fprintf(d.Out, "The database kept before migrating is still in %s: %v\n", kept.data, err)
	}
	fmt.Fprintf(d.Out, "Deployed %s.\n", image)
	return nil
}

// prune frees the disk a pull needs: it removes every image no container
// uses, except keep. Each kept image is held by a container that never
// starts, made and removed by open, since docker's prune spares exactly the
// images a container uses and none of its filters names a digest.
func (d *Deployer) prune(ctx context.Context, keep ...string) {
	if len(keep) == 0 {
		_ = d.run(ctx, "docker", "image", "prune", "--all", "--force")
		return
	}
	held := false
	_ = d.open(ctx, keep[0], func(string) error {
		held = true
		d.prune(ctx, keep[1:]...)
		return nil
	})
	if !held {
		// Not on this host, so there is nothing of it to keep.
		d.prune(ctx, keep[1:]...)
	}
}

// standing is what the release on the host runs: its recorded image and the
// worker image its tree pins. The prune keeps both, so a deploy that fails at
// any later step (the rehearsal, the hold, the sync, HQ's health, the install,
// the rollback) leaves that release runnable, and an image no standing
// release names, an older worker's among them, goes. Only images a deploy
// verified run: the worker runs its pin with --pull never, so its image is
// kept here rather than fetched again in its place. A record or pin of the
// wrong shape names nothing to keep.
func (d *Deployer) standing() []string {
	var refs []string
	keep := func(path, name string) {
		data, _ := os.ReadFile(path)
		if ref, err := d.Source.pinnedTo(name, strings.TrimSpace(string(data))); err == nil {
			refs = append(refs, ref)
		}
	}
	keep(d.ReleasePath(), d.Source.Composition())
	keep(filepath.Join(d.Lib, AutomationImage), d.Source.Runner())
	return refs
}

// pullRunner verifies and pulls the runner image the release pins
// (AutomationImage), and returns it: it runs the host's setup and the
// automation worker, and `hq-host automation` runs that digest from the host,
// never pulling it. It runs in the release's own hq-host, so the release that
// first pins an image is the one that pulls it.
func (d *Deployer) pullRunner(ctx context.Context, image string) (string, error) {
	data, err := d.fileOf(ctx, image, "/app/"+AutomationImage)
	if err != nil {
		return "", fmt.Errorf("refusing to deploy %s: %w", image, err)
	}
	runner := strings.TrimSpace(string(data))
	if err := d.pullVerified(ctx, runner); err != nil {
		return "", fmt.Errorf("refusing to deploy %s: %w", image, err)
	}
	return runner, nil
}

// pullVerified pulls runner once it is the source's runner image by digest
// and its signature is the compose workflow's.
func (d *Deployer) pullVerified(ctx context.Context, runner string) error {
	if _, err := d.Source.RunnerImage(runner); err != nil {
		return fmt.Errorf("its runner image: %w", err)
	}
	if err := d.verified(ctx, runner, "its runner image "+runner); err != nil {
		return err
	}
	return d.private(ctx, "Runner image pull", "pull-runner", "docker", "pull", runner)
}

// verifyRelease runs the drift unit on the release just installed, so a check
// of the host has its verdict at once rather than at the next timer. Drift
// fails the deploy as live without rolling it back: HQ is healthy on the release, and
// what verify finds (a planted file, a sudo rule) is the host's, which the
// previous release would stand on too. Verify's findings go to the journal,
// never the public log.
func (d *Deployer) verifyRelease(ctx context.Context) error {
	if err := d.Command(ctx, "systemctl", "start", DriftUnit).Run(); err != nil {
		fmt.Fprintf(d.Out, "The host is not its release; 'journalctl -u %s' there says why.\n", DriftUnit)
		return outcomeError{fmt.Errorf("the release is live, and %s failed after the deploy: %w", DriftUnit, err), DeployLiveCheckFailed}
	}
	fmt.Fprintln(d.Out, "The host is its release.")
	return nil
}

// undo is everything a rollback puts back, kept together before a release
// changes anything, as Kamal and Heroku keep a release's state together: the
// image the web ran, a copy of the tree, every unit file, and where the
// release phase keeps the database before it migrates it (SchemaSnapshot, in
// data). A rollback reads nothing else.
type undo struct {
	image, tree, data string
	units             unitFiles
	// overlaps is that the failed release kept no database, since both may run
	// on the one it leaves.
	overlaps bool
}

// keep records the host as it is, image the release its web runs. The
// caller removes the tree's copy.
func (d *Deployer) keep(ctx context.Context, image string) (*undo, error) {
	units, err := d.installedUnits()
	if err != nil {
		return nil, err
	}
	data, err := d.dataDir(ctx)
	if err != nil {
		return nil, err
	}
	// One left by an earlier release is not the database this one finds.
	if err := removeIn(data, SchemaSnapshot); err != nil {
		return nil, err
	}
	tree, err := os.MkdirTemp(d.Runtime, "severino-hq-tree.")
	if err != nil {
		return nil, err
	}
	if err := d.run(ctx, "cp", "-a", d.Lib+"/.", tree+"/"); err != nil {
		os.RemoveAll(tree)
		return nil, err
	}
	return &undo{image: image, tree: tree, data: data, units: units}, nil
}

// rollBack puts the host back as kept recorded it, has HQ serve it, then
// sets the host up as the kept release does: the failed release's setup may
// have stopped and disabled units the kept one ships, and HQ's restart stops
// each unit PartOf it, which nothing else starts again. Where both releases
// may run at once, the kept one takes over from whichever serves, and under
// its own supervisor; HQ is restarted where that fails too.
func (d *Deployer) rollBack(kept *undo, held []string) error {
	ctx := context.Background()
	fmt.Fprintf(d.Out, "Restoring %s.\n", kept.image)
	// The failed release's setup may have started its units, some of which the
	// kept one has not; a tree that cannot be read has the rest put back.
	_, _ = d.still(ctx)
	failed, err := d.installedUnits()
	restored := unitsToRestore(kept.units, failed)
	errs := []error{err, d.Record(kept.image), d.restoreTree(kept.tree), d.putUnits(restored), d.run(ctx, "systemctl", "daemon-reload")}
	if kept.units[WebSocketUnit] == nil && failed[WebSocketUnit] != nil {
		// The kept release binds the port itself. This goes once every release
		// a host would roll back to ships WebSocketUnit.
		errs = append(errs, d.run(ctx, "systemctl", "stop", WebSocketUnit))
	}
	// The previous image knows only the schema it was built with, so the
	// database goes back first; an error here leaves HQ and its port stopped,
	// not running on a schema it cannot read.
	if err := d.restoreSchema(ctx, kept.data); err != nil {
		errs = append(errs, err)
	} else if !kept.overlaps || !d.handsOver(failed) || d.handOver(ctx, kept.image) != nil {
		errs = append(errs, d.restartWeb(ctx, failed))
	}
	if err := errors.Join(errs...); err != nil {
		d.restart(held)
		return err
	}
	// The kept setup starts the held units with the rest.
	runner, err := pinnedRunner(d.Lib)
	if err == nil {
		err = d.Setup(ctx, runner, d.Lib)
	}
	if err != nil {
		d.restart(held)
		return fmt.Errorf("HQ runs the previous release, and its setup failed: %w", err)
	}
	return nil
}

// handsOver is whether a reload hands HQ over: its supervisor takes asks,
// which one of an earlier release does not, and nothing systemd started it
// under has changed from what it was among before, which only a restart
// brings a unit onto.
func (d *Deployer) handsOver(before unitFiles) bool {
	installed, err := d.installedUnits()
	if err != nil || !d.Asks.open() {
		return false
	}
	startedUnder := func(units unitFiles) string {
		var under strings.Builder
		for _, name := range append([]string{WebSocketUnit, hostcore.WebUnit}, dropInsOf(hostcore.WebUnit, slices.Collect(maps.Keys(units)))...) {
			fmt.Fprintf(&under, "%s\x00%s\x00", name, units[name])
		}
		return under.String()
	}
	return startedUnder(before) == startedUnder(installed)
}

// handOver has HQ serve image, which is recorded, in the place of the web that
// serves, which goes on until then, and stays where image cannot serve. A
// restart would take each unit PartOf HQ with it, and these run the release's
// programs too.
func (d *Deployer) handOver(ctx context.Context, image string) error {
	overlaps := filepath.Join(d.State, filepath.Base(OverlapFile))
	if err := atomicfile.WriteFile(overlaps, []byte(image+"\n"), 0o600); err != nil {
		return err
	}
	defer os.Remove(overlaps)
	if err := d.run(ctx, "systemctl", "reload", hostcore.WebUnit); err != nil {
		return err
	}
	installed, err := Shipped(d.Systemd)
	if err != nil {
		return err
	}
	var errs []error
	for _, unit := range installed {
		if strings.Contains(unit, "/") {
			continue
		}
		settings, err := unitSettings(d.Systemd, unit, installed)
		if errs = append(errs, err); err == nil && ends(settings, "[Unit]", "PartOf") == hostcore.WebUnit {
			errs = append(errs, d.run(ctx, "systemctl", "try-restart", unit))
		}
	}
	return errors.Join(errs...)
}

// restartWeb restarts HQ, which returns once it serves, or fails. Its port's
// unit goes with it only where that is not what it was among before, since
// only a restart binds what a socket lists anew (systemd.socket(5)) and it
// refuses what comes meanwhile. systemd stops HQ first and starts it last,
// the socket between.
func (d *Deployer) restartWeb(ctx context.Context, before unitFiles) error {
	units := []string{hostcore.WebUnit}
	if held, shipped := before[WebSocketUnit]; shipped {
		if now, err := os.ReadFile(filepath.Join(d.Systemd, WebSocketUnit)); err != nil {
			return err
		} else if !bytes.Equal(now, held) {
			units = append([]string{WebSocketUnit}, units...)
		}
	}
	return d.run(ctx, "systemctl", append([]string{"restart"}, units...)...)
}

// unitsToRestore is kept with each unit the failed release added, as failed
// holds it: the kept release's setup stops, disables and removes it as a unit it
// does not ship, which removing its file alone would leave running. A drop-in
// the failed release added goes, since a setup takes one beside a unit for
// the host's own.
func unitsToRestore(kept, failed unitFiles) unitFiles {
	restored := maps.Clone(kept)
	for name, data := range failed {
		if _, ok := restored[name]; !ok && !strings.Contains(name, "/") {
			restored[name] = data
		}
	}
	return restored
}

// restoreSchema puts back the database the failed release's release phase
// kept before migrating it. What that release wrote since is discarded: it
// never became healthy.
func (d *Deployer) restoreSchema(ctx context.Context, data string) (err error) {
	dir, err := os.OpenRoot(data)
	if errors.Is(err, os.ErrNotExist) {
		return nil
	} else if err != nil {
		return err
	}
	defer dir.Close()
	if _, err := dir.Stat(SchemaSnapshot); errors.Is(err, os.ErrNotExist) {
		return nil
	}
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
	if err := d.run(ctx, "systemctl", "stop", hostcore.WebUnit); err != nil {
		return fmt.Errorf("could not stop HQ to restore its database: %w", err)
	}
	if err := dir.Rename(SchemaSnapshot, Database); err != nil {
		return err
	}
	// The log of the migrated database is not this one's.
	for _, log := range []string{Database + "-wal", Database + "-shm"} {
		if err := removeIn(data, log); err != nil {
			return err
		}
	}
	fmt.Fprintln(d.Out, "Restored the database as it was before the release migrated it.")
	return nil
}

// still stops every timer and path unit the tree ships that is active, so
// nothing starts against a half-replaced release, and returns them.
func (d *Deployer) still(ctx context.Context) ([]string, error) {
	shipped, err := Shipped(d.UnitDir())
	if err == nil {
		shipped, err = Reported(d.UnitDir(), shipped)
	}
	var held []string
	for _, name := range shipped {
		if !strings.HasSuffix(name, ".timer") && !strings.HasSuffix(name, ".path") {
			continue
		}
		state, unread := d.unit(ctx, name)
		if err = errors.Join(err, unread); state.up() {
			held = append(held, name)
		}
	}
	if len(held) > 0 {
		_ = d.run(ctx, "systemctl", append([]string{"stop"}, held...)...)
	}
	return held, err
}

// hold stills the host and waits for the runs under way. It takes the deploy
// lock first and returns what it stopped, whether or not it fails, with the
// lock's release.
func (d *Deployer) hold(ctx context.Context) ([]string, func(), error) {
	release, err := flock.Lock{Path: d.Lock, Wait: deployLockWait}.Exclusive(ctx)
	if err != nil {
		return nil, nil, err
	}
	held, err := d.still(ctx)
	if err != nil {
		release()
		return held, nil, err
	}
	deadline := time.Now().Add(d.Drain)
	for time.Now().Before(deadline) {
		under := false
		for _, unit := range []string{ControllerUnit, GlanceUnit, SecretsUnit} {
			// Each is a oneshot, activating for as long as it runs (systemd.service(5)).
			state, err := d.unit(ctx, unit)
			if err != nil {
				release()
				return held, nil, err
			}
			under = under || state.up() || state.ActiveState == "activating"
		}
		if !under {
			return held, release, nil
		}
		if err := clock.Sleep(ctx, d.Poll); err != nil {
			release()
			return held, nil, err
		}
	}
	fmt.Fprintln(d.Out, "A run started before the deploy is still going; it fails against the new image and the next one retries.")
	return held, release, nil
}

// restart releases the hold of a deploy that ends before its whole setup,
// which would have. The deploy's own error is the one it returns.
func (d *Deployer) restart(held []string) {
	_ = d.start(context.Background(), d.UnitDir(), held)
}

func (d *Deployer) restoreTree(backup string) error {
	ctx := context.Background()
	staged := d.Lib + ".restore"
	os.RemoveAll(staged)
	defer os.RemoveAll(staged)
	if err := d.run(ctx, "cp", "-a", backup, staged); err != nil {
		return err
	}
	return atomicdir.Replace(staged, d.Lib)
}

// copyOut copies one file out of image without pulling it again.
func (d *Deployer) copyOut(ctx context.Context, image, from, to string) error {
	return d.open(ctx, image, func(container string) error {
		if err := d.run(ctx, "docker", "cp", container+":"+from, to); err != nil {
			return fmt.Errorf("the image ships no %s: %w", from, err)
		}
		return os.Chmod(to, 0o700)
	})
}

// fileOf is what the file at from in image holds.
func (d *Deployer) fileOf(ctx context.Context, image, from string) ([]byte, error) {
	dir, err := os.MkdirTemp(d.Runtime, "severino-hq-file.")
	if err != nil {
		return nil, err
	}
	defer os.RemoveAll(dir)
	to := filepath.Join(dir, "file")
	if err := d.copyOut(ctx, image, from, to); err != nil {
		return nil, err
	}
	return os.ReadFile(to)
}

// registryConfig writes the registry credential, if one was given, to a
// private directory for this deploy alone. It arrives on stdin, never as an
// argument or variable, which the process table and sudo would expose.
func (d *Deployer) registryConfig(stage string, credentials io.Reader) (string, error) {
	if credentials == nil {
		return "", nil
	}
	lines := bufio.NewScanner(io.LimitReader(credentials, 8<<10))
	var user, token string
	if lines.Scan() {
		user = strings.TrimSpace(lines.Text())
	}
	if lines.Scan() {
		token = strings.TrimSpace(lines.Text())
	}
	if token == "" {
		return "", nil
	}
	if user == "" {
		user = "x-access-token"
	}
	dir := filepath.Join(stage, "docker")
	if err := os.Mkdir(dir, 0o700); err != nil {
		return "", err
	}
	auth := base64.StdEncoding.EncodeToString([]byte(user + ":" + token))
	config := `{"auths":{"ghcr.io":{"auth":"` + auth + `"}}}` + "\n"
	if err := os.WriteFile(filepath.Join(dir, "config.json"), []byte(config), 0o600); err != nil {
		return "", err
	}
	return dir, nil
}

// removeIn removes name from dir, if it is there.
func removeIn(dir, name string) error {
	root, err := os.OpenRoot(dir)
	if errors.Is(err, os.ErrNotExist) {
		return nil
	} else if err != nil {
		return err
	}
	defer root.Close()
	return root.RemoveAll(name)
}

func withEnv(build func(context.Context, string, ...string) *hostcore.Cmd, env []string) func(context.Context, string, ...string) *hostcore.Cmd {
	return func(ctx context.Context, name string, args ...string) *hostcore.Cmd {
		command := build(ctx, name, args...)
		command.Env = append(command.Env, env...)
		return command
	}
}

func copyFile(from, to string, mode os.FileMode) error {
	data, err := os.ReadFile(from)
	if err != nil {
		return err
	}
	return atomicfile.WriteFile(to, data, mode)
}
