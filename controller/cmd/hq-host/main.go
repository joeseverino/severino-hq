// Command hq-host is the host's side of HQ: what systemd and the deploy run
// to keep HQ running on this machine.
//
//	hq-host run-web          the web container (severino-hq-web.service)
//	hq-host controller       one controller pass, planning; --apply to apply,
//	                         --glance to read only the dashboard panels HQ waits on,
//	                         --events to hold the inbound-events socket until stopped
//	hq-host events           tell HQ of each change to a container and each failed job here, until stopped
//	hq-host renovate         run the dependency handoff a pass spooled
//	hq-host automation       run the automation worker until no run is queued
//	hq-host install          set the host up for the release in the root-owned tree;
//	                         --config FILE to make FILE host.json first, once this release reads it;
//	                         --check to print what that would change, changing nothing
//	hq-host setup RUNNER     install the programs the units run, then apply the tree's setup
//	                         in RUNNER, a digest this host holds, verified by nothing here:
//	                         install's second half;
//	                         --vars to print the variables it applies the playbook with
//	hq-host deploy IMAGE     verify and pull IMAGE, then hand over to its hq-host
//	hq-host release IMAGE    switch HQ to IMAGE, install it, or roll back
//	hq-host sync IMAGE       replace the root-owned tree with IMAGE's
//	hq-host verify           report where the host differs from its release
//	hq-host backup           back up HQ's volumes: database, uploads and exports
//	hq-host unit --serve     stop, start or restart the unit a container names (package unit)
//	hq-host sign             HQ's client keys for Pocket ID in this host's TPM: --provision, --renew, --serve (package sign)
//	hq-host check            the deploy host's half of a preflight, as any account
//	hq-host edge-receiver    the tree's edge receiver, for an edge, as any account
//	hq-host dry-run          read what a unit's run reads of the host, and nothing else
//	hq-host verified DIR     the units in DIR install verifies, one per line, as any account
//	hq-host drill ... web|release IMAGE [COMMAND...]
//	                         the docker arguments of IMAGE's web or release phase on a copy, one per line, as any account
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"github.com/joeseverino/severino-hq/controller/internal/born"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"io"
	"log/slog"
	"net/http"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"strings"
	"syscall"
	"time"

	"github.com/google/go-tpm/tpm2/transport"
	"github.com/google/go-tpm/tpm2/transport/linuxtpm"

	"github.com/joeseverino/severino-hq/controller/host"
	"github.com/joeseverino/severino-hq/controller/host/hostevents"
	"github.com/joeseverino/severino-hq/controller/host/sign"
	"github.com/joeseverino/severino-hq/controller/host/unit"
	"github.com/joeseverino/severino-hq/controller/internal/mask"
	"github.com/joeseverino/severino-hq/controller/secrets/install"
)

const usage = "usage: hq-host run-web | controller [--apply | --glance | --events] | events | renovate | automation | install [--config FILE | --check] | setup RUNNER | setup --vars | setup --tls | deploy IMAGE | release [--stage DIR] IMAGE | rehearse-units IMAGE | sync IMAGE | verify | mint-keys DIR LIST | backup | unit --serve | sign --provision|--renew|--serve CLIENT | sign --probe | check | edge-receiver | dry-run | verified DIR | drill --name NAME --data VOLUME --run-dir DIR --app-env FILE web|release IMAGE [COMMAND...]"

// passes are the controller passes `hq-host controller` launches, by flag.
var passes = map[string]host.Pass{"": host.Plan, "--apply": host.Apply, "--glance": host.Glance, "--events": host.Listen}

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	code := run(ctx, os.Args[1:], os.Getenv, os.Geteuid(), os.Stdin, os.Stdout, os.Stderr)
	stop()
	os.Exit(code)
}

func run(ctx context.Context, args []string, getenv func(string) string, euid int, stdin io.Reader, stdout, stderr io.Writer) int {
	// An error is printed as well as logged, so the stream is struck of
	// every learned secret, not the log alone.
	stderr = mask.Writer(stderr)
	log := mask.Logger(stderr)
	if len(args) == 0 {
		fmt.Fprintln(stderr, usage)
		return 2
	}
	// A unit answers in JSON whatever happens, a refusal to run as anyone but
	// root included.
	if args[0] == "unit" {
		return unit.Main(ctx, args[1:], euid, stdin, stdout)
	}
	if args[0] == "sign" {
		return signer(args[1:], getenv, stdin, stdout, stderr)
	}
	// A preflight runs its check as the operator's own account.
	if args[0] == "check" {
		return check(ctx, args[1:], stdout, stderr)
	}
	if args[0] == "edge-receiver" {
		return edgeReceiver(ctx, args[1:], stdout, stderr)
	}
	// CI's lint:units verifies the set install verifies, from this list.
	if args[0] == "verified" {
		return verified(args[1:], stdout, stderr)
	}
	// CI runs an image as a host does from this, in the image itself.
	if args[0] == "drill" {
		return drill(args[1:], stdout, stderr)
	}
	// A unit's dry run reads the host as the unit's own account, which may be
	// none of root's (a signer's).
	if euid != 0 && args[0] != hostcore.DryRun {
		fmt.Fprintln(stderr, "hq-host must run as root.")
		return 1
	}
	var err error
	switch args[0] {
	case hostcore.DryRun:
		if len(args) != 1 {
			fmt.Fprintln(stderr, usage)
			return 2
		}
		err = dryRun()
	case "run-web":
		err = runWeb(ctx, args[1:], getenv, stdout, stderr, log)
	case "controller":
		pass, known := passes[strings.Join(args[1:], " ")]
		if !known {
			fmt.Fprintln(stderr, usage)
			return 2
		}
		err = controller(stdout, stderr, log).Run(ctx, pass)
	case "events":
		if len(args) != 1 {
			fmt.Fprintln(stderr, usage)
			return 2
		}
		hostevents.New(hostevents.TellHQ, log, hostevents.Docker(hostevents.DockerSocket, log), hostevents.Systemd()).Run(ctx)
	case "renovate":
		if len(args) != 1 {
			fmt.Fprintln(stderr, usage)
			return 2
		}
		err = renovator(stdout).Run(ctx)
	case "automation":
		if len(args) != 1 {
			fmt.Fprintln(stderr, usage)
			return 2
		}
		err = automation(stdout, stderr).Run(ctx)
	case "install":
		switch strings.Join(args[1:], " ") {
		case "":
			err = deployer(stdout).Install(ctx)
		case "--config " + args[len(args)-1]:
			err = deployer(stdout).Configure(ctx, args[len(args)-1])
		case "--check":
			var drift []string
			if drift, err = machine(stdout).SetupDrift(ctx, host.Lib); err == nil {
				return drifted(drift, stdout, stderr, "An install would change nothing.")
			}
		default:
			fmt.Fprintln(stderr, usage)
			return 2
		}
	case "setup":
		if len(args) != 2 {
			fmt.Fprintln(stderr, usage)
			return 2
		}
		if args[1] == "--vars" {
			var vars []byte
			if vars, err = machine(stdout).SetupVariables(host.Lib); err == nil {
				_, err = fmt.Fprintln(stdout, string(vars))
			}
			break
		}
		if args[1] == "--tls" {
			// severino-hq-workerd-tls.service, each day: the events Worker's certificate for its senders.
			err = machine(stdout).RenewTLS(ctx, host.Lib)
			break
		}
		var runner string
		if runner, err = host.Pinned(args[1]); err == nil {
			err = machine(stdout).Setup(ctx, runner, host.Lib)
		}
	case "deploy":
		if len(args) != 2 {
			fmt.Fprintln(stderr, usage)
			return 2
		}
		err = deployer(stdout).Deploy(ctx, args[1], piped(stdin))
	case "release":
		err = release(ctx, args[1:], stdout)
	case "rehearse-units":
		if len(args) != 2 {
			fmt.Fprintln(stderr, usage)
			return 2
		}
		err = deployer(stdout).RehearseUnits(ctx, args[1])
	case "sync":
		if len(args) != 2 {
			fmt.Fprintln(stderr, usage)
			return 2
		}
		err = machine(stdout).Sync(ctx, args[1])
	case "verify":
		var drift []string
		if drift, err = machine(stdout).Verify(ctx); err == nil {
			return drifted(drift, stdout, stderr, "The host is its release: the tree, its setup, the runner's sudo rules and nothing else.")
		}
	case "mint-keys":
		// The events Worker's unit, before it starts: each secret it reads.
		if len(args) != 3 {
			fmt.Fprintln(stderr, usage)
			return 2
		}
		err = host.MintKeys(args[1], args[2])
	case "backup":
		err = machine(stdout).Backup(ctx, getenv)
	default:
		fmt.Fprintln(stderr, usage)
		return 2
	}
	if err != nil {
		fmt.Fprintln(stderr, err)
		// systemd keeps what a unit last said of itself until it next starts,
		// so the unit's reading carries why this run failed (host.unit's status).
		failure, _, _ := strings.Cut(mask.Text(err.Error()), "\n")
		_ = host.Notify(getenv("NOTIFY_SOCKET"), "STATUS="+failure)
		return exitStatus(err)
	}
	return 0
}

// signer runs `hq-host sign` on the host's configuration, which must read:
// a signer that took an unreadable file for none would refuse every request
// with the wrong reason. Its units run it as a signer's account, which may
// not open the file, and hand it a copy as a credential; run by hand, it is
// root, and reads the file before it gives root up.
func signer(args []string, getenv func(string) string, stdin io.Reader, stdout, stderr io.Writer) int {
	path := host.ConfigFile
	if dir := getenv("CREDENTIALS_DIRECTORY"); dir != "" {
		path = filepath.Join(dir, host.ConfigCredential)
	}
	config, err := host.LoadConfig(path)
	if err != nil {
		fmt.Fprintf(stderr, "hq-host sign: %v\n", err)
		return 1
	}
	carrier, _ := stdin.(*os.File)
	return sign.Main(args, carrier, stdout, stderr, &sign.Signer{
		Config: config.Signer,
		Keys:   host.SignKeyDir,
		Device: host.TPMDevice,
		Open:   func() (transport.TPMCloser, error) { return linuxtpm.Open(host.TPMDevice) },
		Notify: func(state string) error { return host.Notify(getenv("NOTIFY_SOCKET"), state) },
		Now:    time.Now,
		Log:    mask.Logger(stderr),
		Caller: hostcore.WebUID,
		Become: sign.Become,
		Former: func(client sign.Client) ([]string, error) {
			return machine(stderr).FormerKeys(context.Background(), string(client), host.ACMEDir)
		},
	})
}

// drifted reports a check of the host: each line of drift, failing, or clean
// when there is none.
func drifted(drift []string, stdout, stderr io.Writer, clean string) int {
	for _, line := range drift {
		fmt.Fprintln(stderr, "drift:", line)
	}
	if len(drift) > 0 {
		return 1
	}
	fmt.Fprintln(stdout, clean)
	return 0
}

// exitStatus is the status deploy/outcomes.json declares for the outcome a
// deploy's error reports, which the Deploy workflow reads to say what
// production runs. A failure that carries no outcome exits as not-deployed
// does, 1.
func exitStatus(err error) int {
	return host.OutcomeOf(err).Exit
}

func runWeb(ctx context.Context, args []string, getenv func(string) string, stdout, stderr io.Writer, log *slog.Logger) error {
	if len(args) != 0 {
		return errors.New(usage)
	}
	period, err := host.StartPeriod(getenv(host.StartPeriodEnv))
	if err != nil {
		return err
	}
	runner := &host.WebRunner{
		Release:   host.ReleaseFile,
		SecretDir: host.WebSecretDir,
		RootUID:   0, WebUID: hostcore.WebUID,
		Docker: hostcore.Docker,
		Notify: func(state string) error { return host.Notify(getenv("NOTIFY_SOCKET"), state) },
		Poll:   host.WebPoll,
		// The renderer's own bound on a run, so a slow boot render is waited
		// out and a failed one retried when the unit restarts.
		Await:          host.RenderBound,
		StartPeriod:    period,
		Stop:           host.StopBound,
		Migrate:        host.ReleaseBound,
		SealPublic:     host.SealPublicKey,
		TailscaledUnit: host.TailscaledEnabledUnit,
		TailscaleRun:   host.TailscaleRunDir,
		Stdout:         stdout, Stderr: stderr, Log: log,
	}
	// HQ starts only on a configuration that reads, so what holds its
	// sign-in key is the host's choice and never a default.
	config, err := host.LoadConfig(host.ConfigFile)
	if err != nil {
		return err
	}
	runner.ClientKey = host.ClientKeyOf(config, host.SignWebDir)
	return runner.Run(ctx)
}

// check is the deploy host's half of a preflight.
func check(ctx context.Context, args []string, stdout, stderr io.Writer) int {
	if len(args) != 0 {
		fmt.Fprintln(stderr, usage)
		return 2
	}
	return hostChecker(stdout).Check(ctx)
}

func hostChecker(out io.Writer) *host.Checker {
	return &host.Checker{
		Lib: host.Lib, RootUID: 0,
		FreeBytes: host.DeployFreeBytes, Free: host.Free,
		Command: hostcore.Command, Out: out,
		SignKeys: host.SignKeyDir, SignSockets: host.SignSocketDir,
		Account: host.SystemAccount, GroupID: host.SystemGroupID,
		HostConfig: host.ConfigFile, Workerd: host.WorkerdProgram,
	}
}

// verified prints each unit path host.Verified gives for the directory named.
func verified(args []string, stdout, stderr io.Writer) int {
	if len(args) != 1 {
		fmt.Fprintln(stderr, usage)
		return 2
	}
	shipped, err := host.Shipped(args[0])
	if err != nil {
		fmt.Fprintln(stderr, err)
		return 1
	}
	verified, err := host.Verified(args[0], shipped)
	if err != nil {
		fmt.Fprintln(stderr, err)
		return 1
	}
	for _, path := range verified {
		fmt.Fprintln(stdout, path)
	}
	return 0
}

// drill prints the docker arguments of the web or its release phase for an
// image on a copy (host.Copy), one per line: the image check and the upgrade
// drill run an image through them, so the host's flag list is the only one.
// A release phase's command, when given, runs in place of the release.
func drill(args []string, stdout, stderr io.Writer) int {
	options := flag.NewFlagSet("drill", flag.ContinueOnError)
	options.SetOutput(stderr)
	name := options.String("name", "", "the web container's name; the release phase's adds "+host.ReleaseSuffix)
	data := options.String("data", "", "the volume at /data")
	runDir := options.String("run-dir", "", "the directory bound as the doorbell's")
	appEnv := options.String("app-env", "", "the application environment, bound read-only")
	if err := options.Parse(args); err != nil || options.NArg() < 2 || *name == "" || *data == "" || *runDir == "" || *appEnv == "" {
		fmt.Fprintln(stderr, usage)
		return 2
	}
	web := host.Web{Image: options.Arg(1), Copy: &host.Copy{
		Name: *name, Volumes: map[string]string{"/data": *data}, RunDir: *runDir, AppEnv: *appEnv,
	}}
	var run []string
	switch {
	case options.Arg(0) == "web" && options.NArg() == 2:
		run = web.Args()
	case options.Arg(0) == "release":
		run = web.ReleaseArgs(options.Args()[2:]...)
	default:
		fmt.Fprintln(stderr, usage)
		return 2
	}
	for _, arg := range run {
		fmt.Fprintln(stdout, arg)
	}
	return 0
}

// edgeReceiver writes the tree's edge receiver to stdout, which is never a
// terminal: it is a tar for the edge to unpack. The verdicts behind it go
// to stderr.
func edgeReceiver(ctx context.Context, args []string, stdout, stderr io.Writer) int {
	if len(args) != 0 {
		fmt.Fprintln(stderr, usage)
		return 2
	}
	if terminal(stdout) {
		fmt.Fprintln(stderr, "hq-host edge-receiver writes a tar; pipe it to the edge (docs/Deployment.md, Remote targets).")
		return 2
	}
	if err := hostChecker(stderr).EdgeReceiver(ctx, stdout); err != nil {
		fmt.Fprintln(stderr, err)
		return 1
	}
	return 0
}

func release(ctx context.Context, args []string, stdout io.Writer) error {
	options := flag.NewFlagSet("release", flag.ContinueOnError)
	stage := options.String("stage", "", "the directory deploy copied this program into, removed when done")
	if err := options.Parse(args); err != nil || options.NArg() != 1 {
		return errors.New(usage)
	}
	if *stage != "" {
		defer os.RemoveAll(*stage)
	}
	return deployer(stdout).Release(ctx, options.Arg(0))
}

// runtimeDir is where this run stages what it must not leave behind: the
// directory systemd gives a unit that asks for one (RuntimeDirectory=), which
// a sandboxed unit can write, else /run.
func runtimeDir() string {
	if dir, _, _ := strings.Cut(os.Getenv("RUNTIME_DIRECTORY"), ":"); dir != "" {
		return dir
	}
	return "/run"
}

func machine(stdout io.Writer) *host.Machine {
	return &host.Machine{
		Lib:        host.Lib,
		Systemd:    "/etc/systemd/system",
		Tmpfiles:   "/etc/tmpfiles.d",
		LogDir:     "/var/log/severino-hq",
		State:      host.StateDir,
		Seal:       host.SealDir,
		SealPublic: host.SealPublicKey,
		Runtime:    runtimeDir(),
		Backups:    host.BackupDir,
		Runs:       host.RunsDir,
		Sudoers:    "/etc/sudoers.d",
		HostConfig: host.ConfigFile,
		Command:    hostcore.Command,
		Own:        func(path string) error { return os.Lchown(path, 0, 0) },
		Owner:      func(root *os.Root, name string) error { return root.Lchown(name, hostcore.WebUID, hostcore.WebGID) },
		Lend:       func(path string) error { return os.Lchown(path, 0, hostcore.WebGID) },
		Programs: func(ctx context.Context) error {
			client := &http.Client{Timeout: 3 * time.Minute}
			if err := host.InstallVerifier(ctx, client, host.CosignURL, cosign); err != nil {
				return err
			}
			return host.InstallWorkerd(ctx, client, host.WorkerdProgram)
		},
		Out: stdout,
	}
}

// cosign is root's own verifier, outside the tree a deploy replaces.
const cosign = "/usr/local/lib/severino-hq-verifier/cosign"

func controller(stdout, stderr io.Writer, log *slog.Logger) *host.Controller {
	return &host.Controller{
		Machine:        machine(stdout),
		SecretDir:      hostcore.SecretDir,
		ACME:           host.ACMEDir,
		CertStore:      "/usr/local/share/ca-certificates",
		Tailscaled:     host.TailscaledSocket,
		UnitSocket:     host.UnitSocket,
		LocalEvents:    host.LocalEventsSocket,
		LocalKeys:      host.LocalEventsKeys,
		ClientKey:      clientKey(host.SignControllerDir, stderr),
		Grants:         hostGrants(stderr),
		DependencyRun:  host.DependencyRunFile,
		MountTable:     hostcore.MountTable,
		Statfs:         hostcore.Statfs,
		RebootRequired: hostcore.RebootRequired,
		Born:           born.At,
		Connections:    requireConnections,
		Lock:           host.IdentityLock.Shared,
		LookPath:       exec.LookPath,
		Now:            time.Now,
		Stdout:         stdout, Stderr: stderr, Log: log,
	}
}

// hostGrants is HQ's own grants and those the host's configuration adds.
func hostGrants(stderr io.Writer) []host.Grant {
	return host.Grants(hostConfiguration(stderr))
}

// hostConfiguration is the host's own configuration, for what a pass adds
// from it. One that cannot be read adds nothing, and says why.
func hostConfiguration(stderr io.Writer) host.Config {
	config, err := host.LoadConfig(host.ConfigFile)
	if err != nil {
		fmt.Fprintf(stderr, "The host's own configuration was not read: %v\n", err)
	}
	return config
}

// clientKey is what the host's configuration chooses to hold the key whose
// signer socket is in dir. One that cannot be read chooses nothing, which
// the container refuses rather than keep a key file.
func clientKey(dir string, stderr io.Writer) host.ClientKey {
	config, err := host.LoadConfig(host.ConfigFile)
	if err != nil {
		fmt.Fprintf(stderr, "The host's own configuration was not read: %v\n", err)
		return host.ClientKey{}
	}
	return host.ClientKeyOf(config, dir)
}

func automation(stdout, stderr io.Writer) *host.Automation {
	config := hostConfiguration(stderr)
	id, _ := os.Hostname()
	return &host.Automation{
		Machine:     machine(stdout),
		Source:      host.Source(host.BuildSource),
		SecretDir:   hostcore.SecretDir,
		Journal:     host.AutomationState,
		Mounts:      func() ([]byte, error) { return os.ReadFile(hostcore.MountTable) },
		Project:     config.Automation,
		Grants:      config.Grants,
		ID:          id,
		Bound:       host.AutomationBound,
		TokenPoll:   time.Minute,
		Connections: requireConnections,
		Lock:        host.IdentityLock.Shared,
		Stdout:      stdout, Stderr: stderr,
	}
}

func renovator(stdout io.Writer) *host.Renovator {
	return &host.Renovator{
		Machine:    machine(stdout),
		Spool:      host.RenovateSpool,
		Outcome:    host.DependencyRunFile,
		OwnerBound: host.RenovateOwnerBound,
		Now:        time.Now,
	}
}

// dryRun reads what a pass reads of the host itself: the mount table, and
// the renderer's directory's mount. The rehearsal runs it in each unit's
// sandbox, so a path one hides fails the release before it is installed.
func dryRun() error {
	if _, err := os.ReadFile(hostcore.MountTable); err != nil {
		return err
	}
	return install.SystemMounts(hostcore.SecretDir)
}

func requireConnections() error {
	return install.RequireConnections(hostcore.SecretDir, install.SystemMounts)
}

func deployer(stdout io.Writer) *host.Deployer {
	return &host.Deployer{
		Machine:   machine(stdout),
		Source:    host.Source(host.BuildSource),
		Cosign:    cosign,
		Exec:      syscall.Exec,
		Drain:     3 * time.Minute,
		Poll:      5 * time.Second,
		FreeBytes: host.DeployFreeBytes,
		FreeOn:    "/",
		Free:      host.Free,
		Rehearsal: host.Rehearsal{
			SecretDir: hostcore.SecretDir, ACME: host.ACMEDir,
			LookPath: exec.LookPath, Poll: 250 * time.Millisecond, Ready: host.RehearsalReady, Migrate: host.ReleaseBound,
		},
		Lock: host.DeployLock,
	}
}

// piped is stdin when something was piped to it: the deploy job writes the
// registry credential there, and a person at a terminal has none to give.
func piped(stdin io.Reader) io.Reader {
	if terminal(stdin) {
		return nil
	}
	return stdin
}

// terminal is whether stream is a terminal.
func terminal(stream any) bool {
	file, ok := stream.(*os.File)
	if !ok {
		return false
	}
	info, err := file.Stat()
	return err == nil && info.Mode()&os.ModeCharDevice != 0
}
