package host

import (
	"context"
	"errors"
	"fmt"
	"io"
	"maps"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/joeseverino/severino-hq/controller/host/hosttest"
	"github.com/joeseverino/severino-hq/controller/internal/flock"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
)

const source Source = "joeseverino/severino-hq"

const next = "ghcr.io/joeseverino/severino-hq/composition@sha256:fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210"

// appEnv is a rendered application environment.
const appEnv = "DJANGO_TIME_ZONE='UTC'\nDJANGO_SECRET_KEY='example-key'\n"

func newDeployer(f *fakeHost) *Deployer {
	secrets := filepath.Join(f.root, "run", "severino-hq-secrets")
	put(f.t, filepath.Join(secrets, "controller-connections.json"), `{"connections":[]}`)
	put(f.t, filepath.Join(secrets, "web", hostcore.AppEnvName), appEnv)
	return &Deployer{
		Machine: f.machine,
		Source:  source,
		Cosign:  "/verifier/cosign",
		Drain:   50 * time.Millisecond, Poll: 10 * time.Millisecond, FreeOn: f.root,
		Rehearsal: Rehearsal{
			SecretDir: secrets, ACME: filepath.Join(f.root, "kept", "acme"),
			LookPath: func(string) (string, error) { return "", exec.ErrNotFound },
			Poll:     time.Millisecond, Ready: RehearsalReady, Migrate: ReleaseBound,
			Lock: filepath.Join(f.root, "rehearsal.lock"),
		},
		Lock: filepath.Join(f.root, "deploy.lock"), WebLock: filepath.Join(f.root, "web.lock"), RestoreLock: filepath.Join(f.root, "restore.lock"),
		Asks: Asks(filepath.Join(f.root, "asks")), GitHub: published(f.t),
	}
}

// What root runs is a digest of the source's own image: a release to
// deploy, a runner for a release to pin. A fork's are its own, and a build
// that names no repository has none.
func TestOnlyTheSourcesOwnImageByDigestIsTaken(t *testing.T) {
	const fork = Source("Someone-Else/hq-fork")
	digest := "@sha256:" + strings.Repeat("a", 64)
	deploys, runs := Source.Deployable, Source.RunnerImage
	for _, c := range []struct {
		source Source
		admits func(Source, string) (string, error)
		image  string
		taken  bool
	}{
		{source, deploys, next, true},
		{source, deploys, "ghcr.io/joeseverino/severino-hq/composition:latest", false},
		{source, deploys, "ghcr.io/joeseverino/severino-hq" + digest, true},
		{source, deploys, "ghcr.io/joeseverino/severino-hq:latest", false},
		{source, deploys, "ghcr.io/joeseverino/severino-hq:latest" + digest, false},
		{source, deploys, runnerImage, false},
		{source, deploys, "ghcr.io/someone-else/severino-hq" + digest, false},
		{source, deploys, "ghcr.io/someone-else/severino-hq/composition" + digest, false},
		{source, deploys, next + "\n--privileged", false},
		{source, runs, runnerImage, true},
		{source, runs, "ghcr.io/joeseverino/severino-hq/runner:latest", false},
		{source, runs, next, false},
		{source, runs, "ghcr.io/someone-else/severino-hq/runner" + digest, false},
		{source, runs, runnerImage + "\n--privileged", false},
		{fork, deploys, "ghcr.io/someone-else/hq-fork/composition" + digest, true},
		{fork, deploys, next, false},
		{"", deploys, "ghcr.io//composition" + digest, false},
		{"no-slash", deploys, "ghcr.io/no-slash/composition" + digest, false},
		{"owner/name/extra", deploys, "ghcr.io/owner/name/extra/composition" + digest, false},
		{"owner/na me", deploys, "ghcr.io/owner/na me/composition" + digest, false},
	} {
		if _, err := c.admits(c.source, c.image); (err == nil) != c.taken {
			t.Errorf("a build of %q asked for %q: %v", c.source, c.image, err)
		}
	}
	if fork.Signer() != `^https://github\.com/Someone-Else/hq-fork/\.github/workflows/compose\.yml@refs/heads/main$` {
		t.Errorf("signer %s", fork.Signer())
	}
}

// Going back takes a person who named that image, at a terminal or by an
// approval root can prove. Anything unattended only goes forward, from what
// runs as it switches: a newer release that landed while it waited refuses it.
// A build time that does not read is no word that it does.
func TestOnlyAPersonWhoNamedAnOlderImageGoesBackToIt(t *testing.T) {
	const older, newer = "2030-01-02T03:04:05Z", "2030-01-02T03:04:07.5Z"
	unattended, terminal := "example\nexample-token\n", ""
	approved := unattended + statement(t, signing(t), nil) + "\n"
	for name, c := range map[string]struct {
		built, asker, piped string
		goes                bool
	}{
		"older, by a proven approval":      {older, runnerAsks, approved, true},
		"older, with no approval":          {older, runnerAsks, unattended, false},
		"older, by a person at a terminal": {older, "operator", terminal, true},
		"older, by root at a terminal":     {older, "", terminal, true},
		"older, by the runner's terminal":  {older, runnerAsks, terminal, false},
		"older, by a unit":                 {older, "", unattended, false},
		"older, by a person's script":      {older, "operator", unattended, false},
		"newer, by a unit":                 {newer, "", unattended, true},
		"the same again, by a unit":        {builtAt, "", unattended, true},
		"of no known time, by a unit":      {"", "", unattended, false},
	} {
		t.Run(name, func(t *testing.T) {
			f := released(t)
			f.files = map[string]map[string]string{running: {ExtensionLock: lockOf()}, next: {ExtensionLock: lockOf()}}
			f.built = map[string]string{next: c.built}
			var piped io.Reader
			if c.piped != terminal {
				piped = strings.NewReader(c.piped)
			}

			err := newDeployer(f).Deploy(t.Context(), next, c.asker, piped)

			if (err == nil) != c.goes || (f.handed != nil) != c.goes {
				t.Fatalf("ended %v, handed over: %t", err, f.handed != nil)
			}
			if !c.goes {
				if OutcomeOf(err) != DeployNotDeployed {
					t.Errorf("ended %s", OutcomeOf(err).Name)
				}
				return
			}
			os.RemoveAll(filepath.Dir(f.handed.Path))
			landed := next[:len(next)-1] + "1"
			f.images[landed], f.built[landed] = true, "2030-01-02T03:04:08Z"
			if err := f.machine.Record(landed); err != nil {
				t.Fatal(err)
			}
			d := newDeployer(f)
			d.Forward = slices.Contains(f.handed.Args, "--forward")
			err = d.Release(t.Context(), next)
			if refused := strings.Contains(fmt.Sprint(err), "to go back"); refused != (c.piped == unattended) {
				t.Errorf("after a newer release landed, ended %v", err)
			}
		})
	}
}

// release is a host about to deploy next over running: the timers and paths
// its tree ships are up, HQ is too with a unit that goes with it, and next
// migrates the database, retires one of the units and adds others, the one
// that holds HQ's port among them, which the web of running binds itself.
type release struct {
	f *fakeHost
	d *Deployer
	// overlaps is that both images run on one schema, under one definition of
	// the web, so HQ is handed over where it is else restarted.
	overlaps bool
	// unhealthy fails HQ's first restart, on next. at is another program that
	// fails, counted from the deploy's first or from that restart, 0 for none,
	// after doing its work when late; failed is what it ran.
	at              int
	late, unhealthy bool
	failed          string
	restarts        int
	// ships is the units each image starts HQ under.
	ships map[string]map[string]string
}

const (
	migratesFrom, migratesTo = "the previous schema", "the next schema"
	olderRunner              = "ghcr.io/joeseverino/severino-hq/runner@sha256:6789ab0123456789abcdef0123456789abcdef0123456789abcdef0123456789"
	passStarter              = "severino-hq-ring@controller.path"
	heldTimer                = "severino-hq-secrets.timer"
	goesWithHQ               = "severino-hq-example-listener.service"
)

func newRelease(t *testing.T, overlaps bool) *release {
	t.Helper()
	f := newFakeHost(t)
	r := &release{f: f, overlaps: overlaps}
	nextUnits := map[string]string{
		hostcore.WebUnit: "[Unit]\nRequires=" + WebSocketUnit + "\n\n[Service]\nExecStart=/bin/true next\n",
		WebSocketUnit:    "[Socket]\nListenStream=127.0.0.1:8000\n",
	}
	if overlaps {
		for name, body := range nextUnits {
			f.ship(name, body)
		}
		f.rehearsal.phase = "overlap=yes"
		put(t, Asks(filepath.Join(f.root, "asks")).supervisor(), "1")
		f.active = append(f.active, WebSocketUnit)
	} else {
		f.rehearsal.phase = "overlap=no:column-removed example_table.field"
	}
	f.ship(goesWithHQ, "[Unit]\nPartOf="+hostcore.WebUnit+"\n\n[Service]\nExecStart=/bin/true\n")
	f.ship("severino-hq-retired.timer", "[Timer]\nOnBootSec=30s\n")
	f.setUp(false)
	f.active = append(f.active, hostcore.WebUnit, passStarter)
	f.running = running
	if err := f.machine.Record(running); err != nil {
		t.Fatal(err)
	}
	f.images[olderRunner] = true
	f.files = map[string]map[string]string{running: {ExtensionLock: lockOf()}, next: {ExtensionLock: lockOf()}}
	added := "severino-hq-web.service.d/30-added.conf"
	if !overlaps {
		nextUnits[added] = "[Service]\n"
		put(t, filepath.Join(f.image, "deploy", "systemd", added), nextUnits[added])
	}
	r.ships = map[string]map[string]string{
		running: {hostcore.WebUnit: f.installed(hostcore.WebUnit), added: ""},
		next:    nextUnits,
	}
	for name, body := range map[string]string{
		hostcore.WebUnit:          nextUnits[hostcore.WebUnit],
		WebSocketUnit:             nextUnits[WebSocketUnit],
		goesWithHQ:                "[Unit]\nPartOf=" + hostcore.WebUnit + "\n\n[Service]\nExecStart=/bin/true next\n",
		"severino-hq-added.timer": "[Timer]\nOnBootSec=30s\n",
	} {
		put(t, filepath.Join(f.image, "deploy", "systemd", name), body)
	}
	put(t, filepath.Join(f.data(), Database), migratesFrom)
	// Left by a deploy that was killed: never the database this one finds, and
	// the only copy of that one.
	put(t, filepath.Join(f.data(), SchemaSnapshot), "stale")
	put(t, filepath.Join(f.data(), SchemaSnapshot+"-wal"), "'s log")
	r.d = newDeployer(f)
	answer := f.Answer
	f.Answer = func(c hosttest.Call) error {
		r.watch(c)
		restart := c.Line == "systemctl restart "+hostcore.WebUnit || c.Line == "systemctl reload "+hostcore.WebUnit
		if restart {
			r.restarts++
		}
		fails := r.unhealthy && restart && r.restarts == 1
		if r.at > 0 && !fails && (!r.unhealthy || r.restarts > 0) {
			r.at--
			fails = r.at == 0
		}
		if !fails {
			return r.boots(restart, answer(c))
		}
		if r.failed = c.Line; r.late || r.unhealthy && restart && r.restarts == 1 {
			_ = r.boots(restart, answer(c))
		}
		return c.Fails("example failure")
	}
	return r
}

// watch holds what no step may break, whichever failed before it: the
// registry's token is on no command line, HQ comes up only as the release
// recorded defines it, with its sealing key made, and a controller pass can
// start only once every held unit whose state it reads is up. A web that
// binds the port itself finds it free, and no request the held port queues
// starts HQ while its database is put back.
func (r *release) watch(c hosttest.Call) {
	f := r.f
	if strings.Contains(c.Line, "secret-token") {
		f.t.Errorf("the token reached a command line: %s", c.Line)
	}
	starts, _ := flock.Lock{Path: r.d.WebLock}.Shared(context.Background())
	if starts != nil {
		starts()
	}
	switch c.Line {
	case "systemctl stop " + hostcore.WebUnit:
		if starts != nil {
			f.t.Error("a queued request can start HQ on the database being put back")
		}
	case "systemctl restart " + hostcore.WebUnit, "systemctl reload " + hostcore.WebUnit:
		if starts == nil {
			f.t.Error("HQ is restarted while it may not start")
		}
		unheld := r.unhealthy && strings.HasPrefix(r.failed, asked) || strings.HasPrefix(r.failed, "systemctl stop")
		if !unheld && slices.ContainsFunc(f.active, func(unit string) bool { return filepath.Ext(unit) == ".timer" || filepath.Ext(unit) == ".path" }) {
			f.t.Errorf("HQ restarts with what the hold stops up: %v", f.active)
		}
		release := strings.TrimSpace(text(f.machine.ReleasePath()))
		if !r.overlaps && release == running && slices.Contains(f.active, WebSocketUnit) && r.failed != "systemctl stop "+WebSocketUnit {
			f.t.Error("the previous release restarts with its port held by the failed one's unit")
		}
		for unit, want := range r.ships[release] {
			if have := f.installed(unit); have != want {
				f.t.Errorf("%s restarts under a %s it does not ship: %q", release, unit, have)
			}
		}
		if seeds, _ := filepath.Glob(filepath.Join(f.machine.Seal, "*.seed")); release == next && (len(seeds) != 1 || !exists(f.machine.SealPublic)) {
			f.t.Errorf("HQ restarts with no key to seal to: %v", seeds)
		}
	case "systemctl start " + passStarter:
		if !slices.Contains(f.active, heldTimer) && r.failed != "systemctl start "+heldTimer {
			f.t.Errorf("a controller pass can start before %s is up: %v", heldTimer, f.active)
		}
	}
}

// boots is the release phase of the HQ a restart started: it keeps the
// database it migrates, and no image reads one a later one migrated. Images
// that may run at once keep none, since the web that serves writes to it.
func (r *release) boots(restarted bool, err error) error {
	if !restarted {
		return err
	}
	database, kept := filepath.Join(r.f.data(), Database), filepath.Join(r.f.data(), SchemaSnapshot)
	switch schema := text(database); {
	case r.overlaps && r.f.running == next:
		put(r.f.t, database, migratesTo)
	case r.overlaps:
	case r.f.running == next && schema == migratesFrom:
		put(r.f.t, kept, schema)
		put(r.f.t, database, migratesTo)
		put(r.f.t, database+"-wal", "the next schema's log")
	case r.f.running == running && (schema != migratesFrom || exists(database+"-wal")):
		r.f.t.Errorf("the previous image was left on %q", schema)
	}
	return err
}

// deploy is the whole deploy, both halves, as hq-host runs them.
func (r *release) deploy() error {
	err := r.d.Deploy(context.Background(), next, "", strings.NewReader("deployer\nsecret-token\n"))
	if err != nil {
		return err
	}
	stage := filepath.Dir(r.f.handed.Path)
	defer os.RemoveAll(stage)
	if want := []string{r.f.handed.Path, "release", "--forward", "--stage", stage, next}; !slices.Equal(r.f.handed.Args, want) {
		r.f.t.Errorf("handed over as %q, not %q", r.f.handed.Args, want)
	}
	if config := filepath.Join(stage, "docker"); !slices.Contains(r.f.handed.Env, "DOCKER_CONFIG="+config) || !strings.Contains(text(filepath.Join(config, "config.json")), `"ghcr.io"`) {
		r.f.t.Errorf("the release is not handed the registry credential in the stage it removes: %q", r.f.handed.Env)
	}
	r.d.Forward = true
	return r.d.Release(context.Background(), next)
}

// again is the same host before another deploy, for one whose last left it
// as it was. What its units were last started on goes, as on a new one, so each
// deploy runs the same programs.
func (r *release) again(t *testing.T) *release {
	f := r.f
	f.t, f.handed, f.trusted = t, nil, map[string]bool{}
	f.images[next], f.images[olderRunner] = true, true
	_ = os.RemoveAll(filepath.Join(f.machine.State, startedDir))
	f.Forget()
	f.out.Reset()
	f.machine.Command = f.command
	r.d, r.at, r.late, r.unhealthy, r.failed, r.restarts = newDeployer(f), 0, false, false, "", 0
	put(t, filepath.Join(f.data(), Database), migratesFrom)
	return r
}

// unfinished is where the database a killed deploy kept is, whole.
func (f *fakeHost) unfinished() string {
	copies, _ := filepath.Glob(filepath.Join(f.data(), SchemaSnapshot+"*"))
	for _, path := range copies {
		if text(path)+text(path+"-wal") == "stale's log" {
			return path
		}
	}
	return ""
}

// stands is all of a release that is on the host: what runs, the tree, the
// units, the database, and whatever a deploy made and did not remove.
func (f *fakeHost) stands() map[string]string {
	names := func(dir string) (held []string) {
		entries, _ := os.ReadDir(dir)
		for _, entry := range entries {
			// The private log, and the registry of runs, which newFakeHost reads.
			if entry.Name() != filepath.Base(f.machine.LogDir) && entry.Name() != filepath.Base(f.machine.Runs) && filepath.Ext(entry.Name()) != ".lock" {
				held = append(held, entry.Name())
			}
		}
		return held
	}
	found := map[string]string{
		"recorded": text(f.machine.ReleasePath()), "running": f.running, "up": strings.Join(slices.Sorted(slices.Values(f.active)), " "),
		"enabled":    fmt.Sprint(f.enabled),
		"containers": fmt.Sprint(f.containers), "volumes": fmt.Sprint(f.made),
		"beside the tree": fmt.Sprint(names(f.root)), "staged": fmt.Sprint(names(f.machine.Runtime)),
	}
	for name, dir := range map[string]string{"tree": f.machine.Lib, "units": f.machine.Systemd, "data": f.data()} {
		if err := filepath.WalkDir(dir, func(path string, entry os.DirEntry, err error) error {
			if err == nil && !entry.IsDir() && entry.Name() != ".synced-at" && !strings.HasPrefix(entry.Name(), SchemaSnapshot) {
				found[name+strings.TrimPrefix(path, dir)] = text(path)
			}
			return err
		}); err != nil {
			f.t.Fatal(err)
		}
	}
	return found
}

// same fails with each part of what stands that is not as wanted, but for
// those excused.
func same(t *testing.T, want, have map[string]string, excused ...string) {
	t.Helper()
	parts := maps.Clone(want)
	maps.Copy(parts, have)
	for _, part := range slices.Sorted(maps.Keys(parts)) {
		if want[part] != have[part] && !slices.Contains(excused, part) {
			t.Errorf("%s is %q, not %q", part, have[part], want[part])
		}
	}
}

// left is what the failure of call leaves, which nothing can undo: the one
// thing it was to remove.
func left(call string) []string {
	for _, removes := range []string{"docker rm --force", "docker volume rm --force", "docker create "} {
		if strings.HasPrefix(call, removes) {
			return []string{"containers", "volumes"}
		}
	}
	return nil
}

// ways is how call can fail, late or not: what only asks has nothing to have
// done before it fails.
func ways(call string) []bool {
	for _, asks := range []string{"/verifier/cosign ", "docker inspect ", "docker image inspect ", "docker image ls ", "docker volume inspect ",
		"docker exec ", "docker logs ", asked, "journalctl "} {
		if strings.HasPrefix(call, asks) || strings.Contains(call, handover) {
			return []bool{false}
		}
	}
	return []bool{false, true}
}

// A deploy that fails at any step leaves one whole release standing, and says
// which: the previous one as it was, or the new one as a deploy that passes
// leaves it. One whose release does not come up, and whose rollback then fails
// too, says production's state is unknown and why it was rolled back, and
// starts what it held. Each program a deploy runs fails in turn, having done
// nothing and having done its work. What no step may break is watched
// throughout. A release that may run beside the one before it is handed HQ,
// which nothing then stops or restarts, but where a handover fails twice; its
// schema stays, which the one before runs on too.
func TestADeployThatFailsAtAnyStepLeavesOneWholeRelease(t *testing.T) {
	for name, overlaps := range map[string]bool{"restarted": false, "handed over": true} {
		t.Run(name, func(t *testing.T) { testEveryStep(t, overlaps) })
	}
}

func testEveryStep(t *testing.T, overlaps bool) {
	how := "restart"
	var schema []string
	if overlaps {
		how, schema = "reload", []string{"data/" + Database}
	}
	host := newRelease(t, overlaps)
	before := host.f.stands()
	host.unhealthy = true
	if err := host.deploy(); OutcomeOf(err) != DeployNotDeployed {
		t.Fatalf("a release rolled back ended %s: %v", OutcomeOf(err).Name, err)
	}
	same(t, before, host.f.stands(), schema...)
	if !host.f.called("journalctl --unit " + hostcore.WebUnit) {
		t.Error("no diagnostics were kept")
	}
	rollback := host.f.Lines()[host.f.index("systemctl "+how+" "+hostcore.WebUnit)+1:]
	if overlaps && (!slices.Contains(rollback, "systemctl reload "+hostcore.WebUnit) || slices.Contains(rollback, "systemctl restart "+hostcore.WebUnit) ||
		slices.Contains(rollback, "systemctl stop "+hostcore.WebUnit)) {
		t.Errorf("HQ was not handed back alone:\n%s", strings.Join(rollback, "\n"))
	}
	if err := host.again(t).deploy(); err != nil {
		t.Fatalf("%v\n%s", err, host.f.out.String())
	}
	after := host.f.stands()
	if after["recorded"] != next+"\n" || after["running"] != next || after["tree/hq/config/synced-release"] != "next's" ||
		after["data/"+Database] != migratesTo || exists(filepath.Join(host.f.data(), SchemaSnapshot)) || host.f.images[olderRunner] {
		t.Errorf("a deploy that passed leaves %q and %v", after, host.f.images)
	}
	if left := host.f.unfinished(); left == "" || !strings.Contains(host.f.out.String(), left) {
		t.Errorf("the database a killed deploy kept is at %q, and the deploy said:\n%s", left, host.f.out.String())
	}
	if overlaps && (host.f.called("systemctl restart "+hostcore.WebUnit) || host.f.called("systemctl stop "+hostcore.WebUnit) ||
		exists(filepath.Join(host.f.machine.State, filepath.Base(OverlapFile)))) {
		t.Errorf("HQ was not handed over alone:\n%s", strings.Join(host.f.Lines(), "\n"))
	}
	ended := map[DeployOutcome]int{}
	whole := t
	walk := func(calls []string, unhealthy bool) {
		var host *release
		for at, call := range calls {
			for _, late := range ways(call) {
				t.Run(fmt.Sprintf("unhealthy=%v %d late=%v", unhealthy, at+1, late), func(t *testing.T) {
					// Each host is deployed to until a deploy leaves it another.
					if host == nil {
						host = newRelease(whole, overlaps)
					}
					r := host.again(t)
					host = nil
					r.at, r.late, r.unhealthy = at+1, late, unhealthy

					err := r.deploy()

					outcome := OutcomeOf(err)
					defer func() {
						if t.Failed() {
							t.Logf("%s failed, and the deploy ended %s: %v", r.failed, outcome.Name, err)
						}
					}()
					ended[outcome]++
					if unhealthy && (err == nil || !strings.Contains(err.Error(), "did not become healthy")) {
						t.Errorf("the deploy's own failure was lost: %v", err)
					}
					if strings.Contains(r.f.out.String(), "secret-token") {
						t.Error("the token reached the public log")
					}
					if said := text(filepath.Join(r.f.machine.LogDir, SetupLog+".log")); !unhealthy && strings.HasPrefix(r.failed, setupCall) && said != "example failure" {
						t.Errorf("the log of the setup that failed says %q", said)
					}
					stands, image, runner := before, running, keptRunner
					switch outcome.Production {
					case "release":
						stands, image, runner = after, next, runnerImage
					case "unknown":
						if !unhealthy || outcome != DeployRollbackFailed {
							t.Errorf("ended %s", outcome.Name)
						}
						for _, unit := range []string{heldTimer, passStarter} {
							if !slices.Contains(r.f.active, unit) && r.failed != "systemctl start "+unit {
								t.Errorf("%s was held and is not started again: %v", unit, r.f.active)
							}
						}
						return
					}
					stood := r.f.stands()
					same(t, stands, stood, append(left(r.failed), schema...)...)
					if !r.f.images[image] || !r.f.images[runner] {
						t.Errorf("an image of the release that stands is gone: %v", r.f.images)
					}
					if kept := text(filepath.Join(r.f.data(), SchemaSnapshot)); kept != "" && kept != "stale" {
						t.Error("the database kept before migrating outlived the deploy")
					}
					if r.f.unfinished() == "" {
						t.Error("the database a killed deploy kept is gone")
					}
					delete(stood, "data/"+Database)
					if maps.Equal(stood, without(before, "data/"+Database)) {
						host = r
					}
				})
			}
		}
	}
	walk(host.f.Lines(), false)
	// A signature refused says so, for HQ's image and its runner's.
	if ended[DeployRefused] != 2 || ended[DeployLiveCheckFailed] != 2 {
		t.Errorf("ended %v", ended)
	}
	walk(rollback, true)
	if ended[DeployRollbackFailed] == 0 {
		t.Error("no rollback failed")
	}
}

func without(held map[string]string, name string) map[string]string {
	held = maps.Clone(held)
	delete(held, name)
	return held
}

// HQ is handed over only by a supervisor that takes asks, and only while
// nothing it was started under changes, which a reload would not bring it onto.
func TestHQIsRestartedWhereAReloadWouldLeaveItOnAnEarlierDefinition(t *testing.T) {
	// Each beside what the deploy's log says of it, so one cause is never read as another.
	for name, change := range map[string]struct {
		says string
		make func(r *release)
	}{
		"its migrations may not overlap": {"(no:data-rewritten)", func(r *release) { r.f.rehearsal.phase = "overlap=no:data-rewritten" }},
		"another release was recorded since it was rehearsed": {"(no:another-release)", func(r *release) {
			answer := r.f.Answer
			r.f.Answer = func(c hosttest.Call) error {
				if strings.HasSuffix(c.Line, " release") {
					_ = r.f.machine.Record(next)
				}
				return answer(c)
			}
		}},
		"its supervisor takes no asks": {"its supervisor takes no asks", func(r *release) { os.Remove(r.d.Asks.supervisor()) }},
		"its unit changed": {"another " + hostcore.WebUnit + ".", func(r *release) {
			put(r.f.t, filepath.Join(r.f.image, "deploy", "systemd", hostcore.WebUnit), "[Service]\n")
		}},
		// The setup puts the release's own back.
		"its unit was edited on the host": {"another " + hostcore.WebUnit + ".", func(r *release) {
			unit := filepath.Join(r.f.machine.Systemd, hostcore.WebUnit)
			put(r.f.t, unit, r.f.installed(hostcore.WebUnit)+"# edited\n")
		}},
		"a drop-in it reads is new": {"another severino-hq-.service.d/20-example.conf.", func(r *release) {
			put(r.f.t, filepath.Join(r.f.image, "deploy", "systemd", "severino-hq-.service.d", "20-example.conf"), "[Service]\n")
		}},
	} {
		t.Run(name, func(t *testing.T) {
			r := newRelease(t, true)
			r.ships = nil
			change.make(r)
			if err := r.deploy(); err != nil {
				t.Fatalf("%v\n%s", err, r.f.out.String())
			}
			if !strings.Contains(r.f.out.String(), change.says) {
				t.Errorf("the log does not say %q: %s", change.says, r.f.out.String())
			}
			if r.f.called("systemctl reload "+hostcore.WebUnit) || r.f.running != next {
				t.Errorf("HQ was handed over, or does not run the release: %s", r.f.running)
			}
		})
	}
}

func TestARollbackStopsAStartUnderWayBeforeItLooksForItsCopy(t *testing.T) {
	r := newRelease(t, false)
	r.ships = nil
	r.unhealthy = true
	answer := r.f.Answer
	underWay := false
	r.f.Answer = func(c hosttest.Call) error {
		switch c.Line {
		case "systemctl restart " + hostcore.WebUnit, "systemctl stop " + hostcore.WebUnit:
			if r.restarts == 0 {
				r.restarts++
				underWay = true
				return c.Fails("canceled")
			}
			if underWay {
				underWay = false
				r.f.running = next
				_ = r.boots(true, nil)
			}
		}
		return answer(c)
	}

	if err := r.deploy(); OutcomeOf(err) != DeployNotDeployed {
		t.Fatalf("ended %v", err)
	}

	if schema := text(filepath.Join(r.f.data(), Database)); r.f.running != running || schema != migratesFrom {
		t.Errorf("%s runs on %q", r.f.running, schema)
	}
}

// Only a restart binds the address a socket lists anew, and one refuses what
// comes meanwhile, so HQ's port is restarted with HQ only where it changed.
func TestHQsPortIsBoundAgainOnlyWhereItChanged(t *testing.T) {
	f := newFakeHost(t)
	put(t, filepath.Join(f.machine.Systemd, WebSocketUnit), "[Socket]\nListenStream=127.0.0.1:8000\n")
	d := newDeployer(f)
	held := unitFiles{WebSocketUnit: []byte(f.installed(WebSocketUnit))}
	moved := unitFiles{WebSocketUnit: []byte("[Socket]\nListenStream=127.0.0.1:8001\n")}
	if err := errors.Join(d.restartWeb(t.Context(), held), d.restartWeb(t.Context(), moved)); err != nil {
		t.Fatal(err)
	}
	if want := []string{"systemctl restart " + hostcore.WebUnit, "systemctl restart " + WebSocketUnit + " " + hostcore.WebUnit}; !slices.Equal(f.Lines(), want) {
		t.Errorf("ran %q, not %q", f.Lines(), want)
	}
}

// A deploy frees the disk of HQ's own old images and of nothing else: not
// another app's, nor what the release on the host or the one coming runs. One
// a container still holds stays, and keeps no other from going.
func TestADeployRemovesOnlyHQsOldImages(t *testing.T) {
	f := released(t)
	put(t, filepath.Join(f.machine.Lib, AutomationImage), keptRunner+"\n")
	put(t, filepath.Join(f.machine.Lib, RenovateImage), exampleImage+"\n")
	at := func(image, digit string) string {
		name, _, _ := strings.Cut(image, "@")
		return name + "@sha256:" + strings.Repeat(digit, 64)
	}
	held := at(next, "a")
	f.containers["stopped"] = held
	kept := []string{running, keptRunner, exampleImage, next, held, at("ghcr.io/example/app", "a"), at("ghcr.io/example/app", "b"),
		"ghcr.io/example/app@" + strings.SplitN(olderRunner, "@", 2)[1]}
	f.images = map[string]bool{at(next, "b"): true, at(next, "c"): true, olderRunner: true, at(exampleImage, "d"): true}
	for _, image := range kept {
		f.images[image] = true
	}

	newDeployer(f).prune(t.Context(), next)

	if left := slices.Sorted(maps.Keys(f.images)); !slices.Equal(left, slices.Sorted(slices.Values(kept))) {
		t.Errorf("left %q, not %q", left, kept)
	}
}

const runnerImage = "ghcr.io/joeseverino/severino-hq/runner@sha256:abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789"

// keptRunner is the runner image the host's tree pins before a deploy.
const keptRunner = "ghcr.io/joeseverino/severino-hq/runner@sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

// A deploy with nothing to roll back to, no room, or a worker of another
// repository's is refused before an image is asked for or anything live is held.
func TestADeployRefusedBeforeItsHoldLeavesProductionAsItWas(t *testing.T) {
	releases := func(d *Deployer) error { return d.Release(t.Context(), next) }
	for name, c := range map[string]struct {
		host   func(*testing.T) *fakeHost
		change func(*fakeHost, *Deployer)
		run    func(*Deployer) error
	}{
		"nothing to roll back to": {newFakeHost, func(*fakeHost, *Deployer) {}, releases},
		"a full disk": {newFakeHost, func(_ *fakeHost, d *Deployer) { d.FreeBytes = 1 << 62 },
			func(d *Deployer) error { return d.Deploy(t.Context(), next, "", nil) }},
		"another repository's worker": {released, func(f *fakeHost, _ *Deployer) {
			put(t, filepath.Join(f.image, AutomationImage), strings.Replace(runnerImage, "joeseverino", "someone-else", 1)+"\n")
		}, releases},
	} {
		f := c.host(t)
		d := newDeployer(f)
		c.change(f, d)
		if err := c.run(d); err == nil || OutcomeOf(err) != DeployNotDeployed {
			t.Errorf("%s: ended %s: %v", name, OutcomeOf(err).Name, err)
		}
		if f.called("docker pull") || f.called("systemctl stop") || f.called("docker run") {
			t.Errorf("%s: the deploy went on: %q", name, f.Lines())
		}
	}
}

// A deploy waits out a glance pass as it does a controller pass: each is a
// container of the running image that the new one would fail under. It keeps
// the deploy lock until its release, so the unit socket, which takes it shared
// and never waits, refuses while it stands.
func TestTheHoldWaitsOutEveryPassAndKeepsTheDeployLock(t *testing.T) {
	for _, unit := range []string{ControllerUnit, GlanceUnit, SecretsUnit} {
		t.Run(unit, func(t *testing.T) {
			f := newFakeHost(t)
			f.active = []string{unit}
			put(t, filepath.Join(f.machine.Systemd, unit), "[Service]\nType=oneshot\n")
			d := newDeployer(f)
			shared := func() error {
				file, err := os.Open(d.Lock)
				if err != nil {
					t.Fatal(err)
				}
				defer file.Close()
				return syscall.Flock(int(file.Fd()), syscall.LOCK_SH|syscall.LOCK_NB)
			}

			_, release, err := d.hold(t.Context())
			if err != nil {
				t.Fatal(err)
			}
			held := shared()
			release()

			if !strings.Contains(f.out.String(), "still going") {
				t.Errorf("the hold did not wait for %s", unit)
			}
			if after := shared(); held == nil || after != nil {
				t.Errorf("a shared hold was granted during the deploy (%v), or refused after it (%v)", held, after)
			}
		})
	}
}

// A failure from an install that rolled back cleanly carries no outcome of its
// own, however it is wrapped, and the outcomes told apart by their status are
// distinct and none is a usage error's 2.
func TestEachOutcomeExitsWithAStatusOfItsOwn(t *testing.T) {
	if got := OutcomeOf(fmt.Errorf("deploy: %w", errors.New("no space left"))); got != DeployNotDeployed {
		t.Errorf("a plain failure ended %s", got.Name)
	}
	if got := OutcomeOf(nil); got != DeployLive {
		t.Errorf("a deploy with no error ended %s", got.Name)
	}
	seen := map[int]string{}
	for _, outcome := range DeployOutcomes {
		if outcome.Exit == NeverExited {
			// A deploy hq-host never answered cannot say the release is live.
			if outcome.State == "success" || outcome.Production == "release" {
				t.Errorf("%s never exited, and says production runs the release", outcome.Name)
			}
			continue
		}
		if outcome.Exit == 2 || (outcome.Exit == 0) != (outcome == DeployLive) {
			t.Errorf("%s exits %d", outcome.Name, outcome.Exit)
		}
		if other, ok := seen[outcome.Exit]; ok {
			t.Errorf("%s and %s both exit %d", other, outcome.Name, outcome.Exit)
		}
		seen[outcome.Exit] = outcome.Name
	}
}

// data is the fake data volume, where the database and its kept copy live.
func (f *fakeHost) data() string {
	dir := filepath.Join(f.root, "volumes", "severino-hq_severino_data")
	if err := os.MkdirAll(dir, 0o755); err != nil {
		f.t.Fatal(err)
	}
	return dir
}

// A release refuses a host whose host.json names no address, which HQ would
// serve with every browser refused, before anything there changes.
func TestAReleaseRefusesAHostThatNamesNoAddress(t *testing.T) {
	f := released(t)
	const at = `"origin": "https://hq.example.com", `
	put(t, f.machine.HostConfig, strings.Replace(hostJSON, at, "", 1))

	err := newDeployer(f).Release(t.Context(), next)

	if err == nil || !strings.Contains(err.Error(), `add "address": "https://hq.example.com"`) || !strings.Contains(err.Error(), "docs/Install.md") {
		t.Errorf("it ended %v", err)
	}
	if len(f.Lines()) != 0 {
		t.Errorf("it went on:\n%s", strings.Join(f.Lines(), "\n"))
	}
}
