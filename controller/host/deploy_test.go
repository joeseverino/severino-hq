package host

import (
	"context"
	"errors"
	"fmt"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"syscall"
	"testing"
	"time"
)

const source Source = "joeseverino/severino-hq"

const next = "ghcr.io/joeseverino/severino-hq/composition@sha256:fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210"

// appEnv is a rendered application environment holding every variable the
// shipped registry requires.
const appEnv = "DJANGO_ALLOWED_HOSTS='hq.example.com'\nDJANGO_SECRET_KEY='example-key'\n"

type handover struct {
	argv0 string
	argv  []string
	env   []string
}

func newDeployer(f *fakeHost) (*Deployer, *handover) {
	handed := &handover{}
	secrets := filepath.Join(f.root, "run", "severino-hq-secrets")
	if err := os.WriteFile(filepath.Join(secrets, "controller-connections.json"), []byte(`{"connections":[]}`), 0o600); err != nil {
		f.t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(secrets, "web"), 0o700); err != nil {
		f.t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(secrets, "web", hostcore.AppEnvName), []byte(appEnv), 0o600); err != nil {
		f.t.Fatal(err)
	}
	f.rehearses(&rehearsal{})
	return &Deployer{
		Machine: f.machine,
		Source:  source,
		Cosign:  "/verifier/cosign",
		Exec: func(argv0 string, argv, env []string) error {
			handed.argv0, handed.argv, handed.env = argv0, argv, env
			return nil
		},
		Drain: 50 * time.Millisecond, Poll: 10 * time.Millisecond,
		FreeBytes: 512 << 20, FreeOn: "/",
		Free: func(string) (uint64, error) { return 1 << 30, nil },
		Rehearsal: Rehearsal{
			SecretDir: secrets, ACME: filepath.Join(f.root, "acme"),
			LookPath: func(string) (string, error) { return "", exec.ErrNotFound },
			Poll:     time.Millisecond, Ready: 50 * time.Millisecond, Migrate: 50 * time.Millisecond,
		},
		Lock: filepath.Join(f.root, "deploy.lock"),
	}, handed
}

func TestOnlyTheCompositionByDigestIsDeployable(t *testing.T) {
	if _, err := source.Deployable(next); err != nil {
		t.Errorf("refused %s: %v", next, err)
	}
	for _, image := range []string{
		"ghcr.io/joeseverino/severino-hq/composition:latest",
		"ghcr.io/joeseverino/severino-hq@" + "sha256:" + strings.Repeat("a", 64),
		"ghcr.io/someone-else/severino-hq/composition@sha256:" + strings.Repeat("a", 64),
		next + "\n--privileged",
	} {
		if _, err := source.Deployable(image); err == nil {
			t.Errorf("accepted %q", image)
		}
	}
}

func TestAForkDeploysItsOwnImagesAndAnUnnamedBuildNone(t *testing.T) {
	fork := Source("Someone-Else/hq-fork")
	own := "ghcr.io/someone-else/hq-fork/composition@sha256:" + strings.Repeat("b", 64)

	if _, err := fork.Deployable(own); err != nil {
		t.Errorf("a fork refused its own image: %v", err)
	}
	if _, err := fork.Deployable(next); err == nil {
		t.Error("a fork accepted this repository's image")
	}
	if fork.Signer() != `^https://github\.com/Someone-Else/hq-fork/\.github/workflows/compose\.yml@refs/heads/main$` {
		t.Errorf("signer %s", fork.Signer())
	}
	for _, unnamed := range []Source{"", "no-slash", "owner/name/extra", "owner/na me"} {
		if _, err := unnamed.Deployable(next); err == nil {
			t.Errorf("a build naming %q deployed", unnamed)
		}
	}
}

func TestADeployVerifiesPullsAndHandsOverToTheRelease(t *testing.T) {
	f := newFakeHost(t)
	d, handed := newDeployer(f)

	if err := d.Deploy(context.Background(), next, strings.NewReader("deployer\nsecret-token\n")); err != nil {
		t.Fatalf("%v\n%s", err, f.out.String())
	}

	f.before(t, "/verifier/cosign verify --certificate-oidc-issuer https://token.actions.githubusercontent.com --certificate-identity-regexp "+source.Signer()+" "+next, "docker pull "+next)
	f.before(t, "docker pull "+next, "docker create --pull never "+next)
	if filepath.Base(handed.argv0) != "hq-host" || strings.Join(handed.argv[1:], " ") != "release --stage "+filepath.Dir(handed.argv0)+" "+next {
		t.Fatalf("handed over as %s %v", handed.argv0, handed.argv)
	}
	config := ""
	for _, variable := range handed.env {
		if value, ok := strings.CutPrefix(variable, "DOCKER_CONFIG="); ok {
			config = value
		}
	}
	if filepath.Dir(config) != filepath.Dir(handed.argv0) {
		t.Errorf("the credential is not in the stage the release removes: %q", config)
	}
	data, err := os.ReadFile(filepath.Join(config, "config.json"))
	if err != nil || !strings.Contains(string(data), `"ghcr.io"`) {
		t.Errorf("no registry credential: %s %v", data, err)
	}
	for _, call := range f.calls() {
		if strings.Contains(call, "secret-token") {
			t.Errorf("the token reached a command line: %s", call)
		}
	}
	if strings.Contains(f.out.String(), "secret-token") {
		t.Error("the token reached the public log")
	}
}

func TestAnUnsignedImageIsNotPulled(t *testing.T) {
	f := newFakeHost(t)
	f.fail = []string{"/verifier/cosign verify"}
	d, handed := newDeployer(f)

	err := d.Deploy(context.Background(), next, nil)

	if got := OutcomeOf(err); err == nil || got != DeployRefused {
		t.Fatalf("ended %s: %v", got.Name, err)
	}
	if f.called("docker pull") || handed.argv0 != "" {
		t.Error("an unsigned image went further than its check")
	}
	if entries, _ := os.ReadDir(f.machine.Runtime); len(entries) > 2 {
		t.Errorf("the stage was left behind: %v", entries)
	}
}

func TestAFullDiskStopsADeployBeforeThePull(t *testing.T) {
	f := newFakeHost(t)
	d, _ := newDeployer(f)
	d.Free = func(string) (uint64, error) { return 100 << 20, nil }

	if err := d.Deploy(context.Background(), next, nil); err == nil {
		t.Fatal("deployed onto a full disk")
	}
	if f.called("docker pull") {
		t.Error("pulled onto a full disk")
	}
}

const runnerImage = "ghcr.io/joeseverino/severino-hq/runner@sha256:abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789"

// keptRunner is the runner image the host's tree pins before a deploy.
const keptRunner = "ghcr.io/joeseverino/severino-hq/runner@sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

// pinsRunner makes the image being deployed pin ref as its worker.
func (f *fakeHost) pinsRunner(ref string) {
	path := filepath.Join(f.image, AutomationImage)
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		f.t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(ref+"\n"), 0o644); err != nil {
		f.t.Fatal(err)
	}
}

func TestOnlyTheSourcesRunnerByDigestIsAWorker(t *testing.T) {
	if source.Runner() != "ghcr.io/joeseverino/severino-hq/runner" {
		t.Errorf("runner %s", source.Runner())
	}
	if _, err := source.RunnerImage(runnerImage); err != nil {
		t.Errorf("refused %s: %v", runnerImage, err)
	}
	for _, image := range []string{
		"ghcr.io/joeseverino/severino-hq/runner:latest",
		next,
		"ghcr.io/someone-else/severino-hq/runner@sha256:" + strings.Repeat("a", 64),
		runnerImage + "\n--privileged",
	} {
		if _, err := source.RunnerImage(image); err == nil {
			t.Errorf("accepted %q", image)
		}
	}
}

// The release verifies its worker's image against the compose workflow's
// identity, and pulls it only then, before anything live is held, since
// `hq-host automation` never pulls.
func TestAReleaseVerifiesThenPullsItsWorkersImage(t *testing.T) {
	f := newFakeHost(t)
	f.pinsRunner(runnerImage)
	if err := f.machine.Record(running); err != nil {
		t.Fatal(err)
	}
	d, _ := newDeployer(f)

	if err := d.Release(context.Background(), next); err != nil {
		t.Fatalf("%v\n%s", err, f.out.String())
	}

	verify := "/verifier/cosign verify --certificate-oidc-issuer https://token.actions.githubusercontent.com --certificate-identity-regexp " + source.Signer() + " " + runnerImage
	f.before(t, verify, "docker pull "+runnerImage)
	f.before(t, "docker pull "+runnerImage, "docker run")
}

// A worker's image that is not signed, or not the source's, or programs its
// units run that cannot be installed, are refused with the release, which
// leaves production as it was.
func TestAReleaseRefusedBeforeItsHoldLeavesProductionAsItWas(t *testing.T) {
	for name, setup := range map[string]func(f *fakeHost){
		"its programs not installed": func(f *fakeHost) { f.pinsRunner(runnerImage); f.fail = []string{"install-programs"} },
		"unsigned":                   func(f *fakeHost) { f.pinsRunner(runnerImage); f.fail = []string{"/verifier/cosign verify"} },
		"another repository":         func(f *fakeHost) { f.pinsRunner(strings.Replace(runnerImage, "joeseverino", "someone-else", 1)) },
		"by tag":                     func(f *fakeHost) { f.pinsRunner(source.Runner() + ":latest") },
		"none":                       func(f *fakeHost) { _ = os.Remove(filepath.Join(f.image, AutomationImage)) },
	} {
		t.Run(name, func(t *testing.T) {
			f := newFakeHost(t)
			setup(f)
			if err := f.machine.Record(running); err != nil {
				t.Fatal(err)
			}
			d, _ := newDeployer(f)

			err := d.Release(context.Background(), next)
			if err == nil {
				t.Fatal("released what it should have refused")
			}

			// Only a signature refused says so; every refusal leaves the previous image.
			if want := map[bool]DeployOutcome{true: DeployRefused, false: DeployNotDeployed}[name == "unsigned"]; OutcomeOf(err) != want {
				t.Errorf("ended %s, want %s: %v", OutcomeOf(err).Name, want.Name, err)
			}
			if f.called("docker pull") || f.called("systemctl stop") || f.called("docker run") {
				t.Errorf("the release went further than its worker's check: %q", f.calls())
			}
			if data, _ := os.ReadFile(f.machine.ReleasePath()); strings.TrimSpace(string(data)) != running {
				t.Errorf("the recorded release is %q", data)
			}
		})
	}
}

// A deploy that fails after its prune leaves the standing release's images on
// the host, its worker's among them, which no container holds between runs
// and which the worker never pulls; an image no standing release names goes.
func TestADeployThatFailsKeepsTheStandingReleasesImages(t *testing.T) {
	standingRunner := strings.Replace(runnerImage, "abcdef", "012345", 1)
	olderRunner := strings.Replace(runnerImage, "abcdef", "6789ab", 1)
	for name, fail := range map[string]func(f *fakeHost){
		"in the rehearsal": func(f *fakeHost) { f.rehearses(&rehearsal{notReady: true}) },
		"in a rollback": func(f *fakeHost) {
			f.on = map[string]func(){"systemctl restart " + hostcore.WebUnit: func() {
				f.fail = []string{"docker run --rm --pull never --name severino-hq-setup-"}
			}}
		},
	} {
		t.Run(name, func(t *testing.T) {
			f := newFakeHost(t)
			if err := f.machine.Record(running); err != nil {
				t.Fatal(err)
			}
			pin := filepath.Join(f.machine.Lib, AutomationImage)
			if err := os.MkdirAll(filepath.Dir(pin), 0o755); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(pin, []byte(standingRunner+"\n"), 0o644); err != nil {
				t.Fatal(err)
			}
			f.pinsRunner(runnerImage)
			f.images = map[string]bool{running: true, standingRunner: true, olderRunner: true}
			f.containers = map[string]string{}
			f.files = map[string]map[string]string{running: {ExtensionLock: lockOf()}, next: {ExtensionLock: lockOf()}}
			d, _ := newDeployer(f)
			fail(f)

			if err := d.Deploy(context.Background(), next, nil); err != nil {
				t.Fatalf("%v\n%s", err, f.out.String())
			}
			if err := d.Release(context.Background(), next); err == nil {
				t.Fatal("the release did not fail")
			}

			for _, image := range []string{running, standingRunner} {
				if !f.images[image] {
					t.Errorf("the standing release's %s is not on the host", image)
				}
			}
			if f.images[olderRunner] {
				t.Error("an image no standing release names outlived the prune")
			}
			if len(f.containers) != 0 {
				t.Errorf("containers outlived the deploy: %v", f.containers)
			}
		})
	}
}

func TestAHealthyReleaseIsSyncedInstalledAndReleasesTheHold(t *testing.T) {
	f := newFakeHost(t)
	f.active = []string{"severino-hq-secrets.timer", "severino-hq-ring@controller.path"}
	if err := f.machine.Record(running); err != nil {
		t.Fatal(err)
	}
	d, _ := newDeployer(f)

	if err := d.Release(context.Background(), next); err != nil {
		t.Fatalf("%v\n%s", err, f.out.String())
	}

	data, _ := os.ReadFile(f.machine.ReleasePath())
	if strings.TrimSpace(string(data)) != next {
		t.Errorf("the release is %q", data)
	}
	f.before(t, "systemctl stop", "docker create --pull never "+imageID)
	// The new tree and its web unit are in place before HQ restarts, so HQ
	// comes up as the release being deployed defines it.
	f.before(t, "docker create --pull never "+imageID, "systemctl restart "+hostcore.WebUnit)
	if _, err := os.Stat(filepath.Join(f.machine.Lib, "hq", "config", "synced-release")); err != nil {
		t.Error("the tree is not the image's")
	}
	// HQ restarts under the release's web unit and drop-ins, which the setup's
	// web tag installs, and the rest of the setup waits for it to be healthy.
	setups := f.setups()
	if len(setups) != 2 || !strings.HasSuffix(setups[0], "--tags web "+filepath.Join(f.machine.Lib, SetupPlaybook)) || strings.Contains(setups[1], "--tags") {
		t.Fatalf("the release did not set the host up for its restart, then whole:\n%s", strings.Join(setups, "\n"))
	}
	f.before(t, "docker create --pull never "+imageID, setups[0])
	f.before(t, setups[0], "systemctl restart "+hostcore.WebUnit)
	f.before(t, "systemctl restart "+hostcore.WebUnit, setups[1])
	f.before(t, setups[1], "systemctl start severino-hq-ring@controller.path")
	for _, setup := range setups {
		if !strings.Contains(setup, " "+runnerImage+" ") {
			t.Errorf("the setup ran in something other than the verified runner: %s", setup)
		}
	}
	// The release just installed is verified before the deploy ends.
	f.before(t, "systemctl start severino-hq-ring@controller.path", "systemctl start "+DriftUnit)
}

// A controller pass reads the state of every unit HQ ships, so whatever ends
// a deploy's hold, the release standing or its rollback, starts each held
// unit before anything that starts a pass: HQ rings the doorbell while the
// hold lasts, and its path unit starts a pass the moment it is up. The
// setup's playbook starts the held units of a release that stands.
func TestNoControllerPassStartsBeforeTheHeldUnitsItReads(t *testing.T) {
	starter := "systemctl start severino-hq-ring@controller.path"
	startsHeld := func(call string) bool {
		return call == "systemctl start severino-hq-secrets.timer" || isSetup(call) && !strings.Contains(call, " --check ") && !strings.Contains(call, " --tags ")
	}
	for name, fails := range map[string]bool{"stands": false, "rolled back": true} {
		t.Run(name, func(t *testing.T) {
			f := newFakeHost(t)
			f.active = []string{"severino-hq-ring@controller.path", "severino-hq-secrets.timer"}
			if err := f.machine.Record(running); err != nil {
				t.Fatal(err)
			}
			if fails {
				f.failRestartOnce()
			}
			d, _ := newDeployer(f)

			if err := d.Release(context.Background(), next); (err != nil) != fails {
				t.Fatalf("%v\n%s", err, f.out.String())
			}

			calls := f.calls()
			first := f.index(starter)
			if first < 0 || !slices.ContainsFunc(calls[:first], startsHeld) || slices.ContainsFunc(calls[first:], startsHeld) {
				t.Errorf("a pass could start before the held units were:\n%s", strings.Join(calls, "\n"))
			}
		})
	}
}

// Drift found after a healthy release fails the deploy and leaves the release
// standing: rolling back would not mend the host.
// A deploy waits out a glance pass as it does a controller pass: each is a
// container of the running image that the new one would fail under.
func TestTheHoldWaitsOutEveryPassUnderWay(t *testing.T) {
	for _, unit := range []string{ControllerUnit, GlanceUnit, SecretsUnit} {
		t.Run(unit, func(t *testing.T) {
			f := newFakeHost(t)
			f.active = []string{unit}
			d, _ := newDeployer(f)

			_, release, err := d.hold(context.Background())
			if err != nil {
				t.Fatal(err)
			}
			release()

			if !strings.Contains(f.out.String(), "still going") {
				t.Errorf("the hold did not wait for %s", unit)
			}
		})
	}
}

// The hold keeps the deploy lock until its release, so the unit socket,
// which takes it shared and never waits, refuses while it stands.
func TestTheHoldKeepsTheDeployLock(t *testing.T) {
	d, _ := newDeployer(newFakeHost(t))
	_, release, err := d.hold(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	shared := func() error {
		file, err := os.Open(d.Lock)
		if err != nil {
			t.Fatal(err)
		}
		defer file.Close()
		return syscall.Flock(int(file.Fd()), syscall.LOCK_SH|syscall.LOCK_NB)
	}
	if shared() == nil {
		t.Error("a shared hold was granted while the deploy held the lock")
	}
	release()
	if err := shared(); err != nil {
		t.Errorf("the lock stayed held after its release: %v", err)
	}
}

// failRestartOnce fails the first restart of HQ alone, as a release that
// does not come up does before the previous one comes up again.
func (f *fakeHost) failRestartOnce() {
	call := "systemctl restart " + hostcore.WebUnit
	program, failed := f.machine.Command, false
	f.machine.Command = func(ctx context.Context, name string, args ...string) *exec.Cmd {
		if !failed && strings.Join(append([]string{name}, args...), " ") == call {
			failed = true
			_ = f.program(ctx, name, args...)
			return exec.CommandContext(ctx, "/bin/sh", "-c", "exit 1")
		}
		return program(ctx, name, args...)
	}
}

func TestDriftAfterTheReleaseFailsTheDeployAndKeepsTheRelease(t *testing.T) {
	f := newFakeHost(t)
	if err := f.machine.Record(running); err != nil {
		t.Fatal(err)
	}
	f.fail = []string{"systemctl start " + DriftUnit}
	d, _ := newDeployer(f)

	err := d.Release(context.Background(), next)
	if err == nil {
		t.Fatal("a deploy that left the host off its release passed")
	}
	if got := OutcomeOf(err); got != DeployLiveCheckFailed {
		t.Errorf("a release that stands and failed a check ended %s: %v", got.Name, err)
	}

	data, _ := os.ReadFile(f.machine.ReleasePath())
	if strings.TrimSpace(string(data)) != next {
		t.Errorf("the release was rolled back to %q", data)
	}
	if !strings.Contains(f.out.String(), "journalctl -u "+DriftUnit) {
		t.Errorf("the deploy does not say where verify's findings are:\n%s", f.out.String())
	}
}

func TestAnUnhealthyReleaseIsRolledBack(t *testing.T) {
	f := newFakeHost(t)
	f.active = []string{"severino-hq-secrets.timer"}
	if err := f.machine.Record(running); err != nil {
		t.Fatal(err)
	}
	marker := filepath.Join(f.machine.Lib, "previous-release")
	if err := os.WriteFile(marker, []byte("kept"), 0o644); err != nil {
		t.Fatal(err)
	}
	previousUnit := filepath.Join(f.machine.Systemd, "severino-hq-controller.service")
	if err := os.WriteFile(previousUnit, []byte("previous\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	f.failRestartOnce()
	d, _ := newDeployer(f)

	err := d.Release(context.Background(), next)

	if err == nil {
		t.Fatal("an unhealthy release deployed")
	}
	if got := OutcomeOf(err); got != DeployNotDeployed {
		t.Errorf("a release rolled back ended %s: %v", got.Name, err)
	}
	data, _ := os.ReadFile(f.machine.ReleasePath())
	if strings.TrimSpace(string(data)) != running {
		t.Errorf("the release was not put back: %q", data)
	}
	if _, err := os.Stat(marker); err != nil {
		t.Error("the previous tree was not restored")
	}
	if _, err := os.Stat(filepath.Join(f.machine.Lib, "hq", "config", "synced-release")); err == nil {
		t.Error("the unhealthy release's tree was left in place")
	}
	if _, err := os.Stat(filepath.Join(f.machine.Systemd, hostcore.WebUnit)); err == nil {
		t.Error("the unhealthy release's web unit was left installed")
	}
	if data, _ := os.ReadFile(previousUnit); string(data) != "previous\n" {
		t.Errorf("a unit the release replaced was not put back: %q", data)
	}
	// The kept release's whole setup, in the runner its tree pins, enables and
	// starts what it ships once HQ is back on it: the held timer, and each
	// unit PartOf HQ, which HQ's restart stopped.
	f.keptSetUpAfterRestoring(t)
	if !f.called("journalctl --unit " + hostcore.WebUnit) {
		t.Error("no diagnostics were kept")
	}
}

// keptSetUpAfterRestoring holds that a rollback ended with the kept release's
// whole setup, in the runner its tree pins, after HQ's last restart.
func (f *fakeHost) keptSetUpAfterRestoring(t *testing.T) {
	t.Helper()
	calls := f.calls()
	setups := f.setups()
	if len(setups) == 0 {
		t.Fatalf("the kept release did not set the host up:\n%s", strings.Join(calls, "\n"))
	}
	last := setups[len(setups)-1]
	after := calls[:0]
	for i, call := range calls {
		if call == "systemctl restart "+hostcore.WebUnit {
			after = calls[i+1:]
		}
	}
	if strings.Contains(last, " --tags ") || !strings.Contains(last, " "+keptRunner+" ") || !slices.Contains(after, last) {
		t.Errorf("the kept release did not set the host up after HQ came back on it:\n%s", strings.Join(calls, "\n"))
	}
}

func TestAFailedSetupRollsBackAndRetiresWhatItAdded(t *testing.T) {
	f := newFakeHost(t)
	if err := f.machine.Record(running); err != nil {
		t.Fatal(err)
	}
	// The whole setup installs a unit and a drop-in of the release's, then
	// fails, once HQ is healthy on it; the kept release's setup passes.
	setup := "docker run --rm --pull never --name severino-hq-setup-"
	added, addedDropin := filepath.Join(f.machine.Systemd, "severino-hq-added.service"), filepath.Join(f.machine.Systemd, "severino-hq-web.service.d", "added.conf")
	restarts, retirable := 0, false
	f.on = map[string]func(){
		"systemctl restart " + hostcore.WebUnit: func() {
			restarts++
			f.fail = nil
			if restarts == 1 {
				f.fail = []string{setup}
			}
		},
		setup: func() {
			switch restarts {
			case 1:
				for _, path := range []string{added, addedDropin} {
					if os.MkdirAll(filepath.Dir(path), 0o755) != nil || os.WriteFile(path, []byte("[Service]\n"), 0o644) != nil {
						t.Error("could not install the release's unit")
					}
				}
			case 2:
				_, unit := os.Stat(added)
				_, dropin := os.Stat(addedDropin)
				retirable = unit == nil && errors.Is(dropin, os.ErrNotExist)
			}
		},
	}
	d, _ := newDeployer(f)

	err := d.Release(context.Background(), next)
	if got := OutcomeOf(err); err == nil || got != DeployNotDeployed {
		t.Fatalf("a failed setup rolled back ended %s: %v\n%s", got.Name, err, f.out.String())
	}
	f.keptSetUpAfterRestoring(t)
	// The kept setup retires the unit the release added, which it finds by its
	// file; no setup removes a drop-in, so the rollback has.
	if !retirable {
		t.Error("the kept setup did not find the release's unit to retire, or found its drop-in")
	}
	data, _ := os.ReadFile(f.machine.ReleasePath())
	if strings.TrimSpace(string(data)) != running {
		t.Errorf("the release was not put back: %q", data)
	}
}

// A release that does not come up, then a previous one that does not either:
// neither runs, so the deploy says production's state is unknown rather than
// that the previous image still runs.
func TestARollbackThatFailsEndsWithProductionUnknown(t *testing.T) {
	f := newFakeHost(t)
	if err := f.machine.Record(running); err != nil {
		t.Fatal(err)
	}
	f.fail = []string{"systemctl restart " + hostcore.WebUnit}
	d, _ := newDeployer(f)

	err := d.Release(context.Background(), next)

	if got := OutcomeOf(err); got != DeployRollbackFailed {
		t.Errorf("a deploy whose rollback failed ended %s: %v", got.Name, err)
	}
	if DeployRollbackFailed.Production != "unknown" {
		t.Errorf("a failed rollback says production runs the %s", DeployRollbackFailed.Production)
	}
	if !strings.Contains(err.Error(), "did not become healthy") {
		t.Errorf("the deploy's own failure was lost: %v", err)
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

func TestNoRecordedReleaseNoDeploy(t *testing.T) {
	f := newFakeHost(t)
	d, _ := newDeployer(f)

	if err := d.Release(context.Background(), next); err == nil {
		t.Fatal("deployed with nothing to roll back to")
	}
	if f.called("systemctl") {
		t.Error("touched the host with nothing to roll back to")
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

func TestAReleaseThatMigratedAndFailedPutsTheDatabaseBack(t *testing.T) {
	f := newFakeHost(t)
	if err := f.machine.Record(running); err != nil {
		t.Fatal(err)
	}
	database := filepath.Join(f.data(), Database)
	if err := os.WriteFile(database, []byte("previous schema"), 0o600); err != nil {
		t.Fatal(err)
	}
	// The new image's boot keeps the database, migrates it, then never
	// becomes healthy. The previous image's boot finds nothing to migrate.
	booted := false
	f.boot = func() {
		if booted {
			return
		}
		booted = true
		data, _ := os.ReadFile(database)
		if err := os.WriteFile(filepath.Join(f.data(), SchemaSnapshot), data, 0o600); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(database, []byte("migrated schema"), 0o600); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(database+"-wal", []byte("migrated log"), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	f.failRestartOnce()
	d, _ := newDeployer(f)

	if err := d.Release(context.Background(), next); err == nil {
		t.Fatal("an unhealthy release deployed")
	}

	if data, _ := os.ReadFile(database); string(data) != "previous schema" {
		t.Errorf("the previous image was left on %q", data)
	}
	for _, gone := range []string{database + "-wal", filepath.Join(f.data(), SchemaSnapshot)} {
		if _, err := os.Stat(gone); err == nil {
			t.Errorf("%s was left behind", filepath.Base(gone))
		}
	}
	// Stopped before the database moved, started again only after.
	calls := strings.Join(f.calls(), "\n")
	stop := strings.LastIndex(calls, "systemctl stop "+hostcore.WebUnit)
	restart := strings.LastIndex(calls, "systemctl restart "+hostcore.WebUnit)
	if stop < 0 || restart < stop {
		t.Errorf("HQ was not stopped while its database was restored:\n%s", calls)
	}
}

func TestAReleaseThatFailedWithoutMigratingLeavesTheDatabase(t *testing.T) {
	f := newFakeHost(t)
	if err := f.machine.Record(running); err != nil {
		t.Fatal(err)
	}
	database := filepath.Join(f.data(), Database)
	if err := os.WriteFile(database, []byte("current"), 0o600); err != nil {
		t.Fatal(err)
	}
	// Kept by an earlier release: not the database this one found.
	if err := os.WriteFile(filepath.Join(f.data(), SchemaSnapshot), []byte("stale"), 0o600); err != nil {
		t.Fatal(err)
	}
	f.failRestartOnce()
	d, _ := newDeployer(f)

	if err := d.Release(context.Background(), next); err == nil {
		t.Fatal("an unhealthy release deployed")
	}

	if data, _ := os.ReadFile(database); string(data) != "current" {
		t.Errorf("the database became %q", data)
	}
	if f.called("systemctl stop " + hostcore.WebUnit) {
		t.Error("HQ was stopped with no database to restore")
	}
}

func TestAReleaseThatStandsDropsTheDatabaseItKept(t *testing.T) {
	f := newFakeHost(t)
	if err := f.machine.Record(running); err != nil {
		t.Fatal(err)
	}
	kept := filepath.Join(f.data(), SchemaSnapshot)
	f.boot = func() {
		if err := os.WriteFile(kept, []byte("before"), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	d, _ := newDeployer(f)

	if err := d.Release(context.Background(), next); err != nil {
		t.Fatalf("%v\n%s", err, f.out.String())
	}

	if _, err := os.Stat(kept); err == nil {
		t.Error("the database kept before migrating outlived the release")
	}
}
