// Command hq-host is the host's side of HQ: what systemd and the deploy run
// to keep HQ running on this machine. Its commands are the table below, which
// it prints when it is run with none of them; docs/Deployment.md says more of
// each.
package main

import (
	"bufio"
	"context"
	"errors"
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
	"slices"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/google/go-tpm/tpm2/transport"
	"github.com/google/go-tpm/tpm2/transport/linuxtpm"
	"golang.org/x/sys/unix"

	"github.com/joeseverino/severino-hq/controller/host"
	"github.com/joeseverino/severino-hq/controller/host/hostevents"
	"github.com/joeseverino/severino-hq/controller/host/sign"
	"github.com/joeseverino/severino-hq/controller/host/systemd"
	"github.com/joeseverino/severino-hq/controller/host/unit"
	"github.com/joeseverino/severino-hq/controller/internal/mask"
	"github.com/joeseverino/severino-hq/controller/internal/usage"
	"github.com/joeseverino/severino-hq/controller/secrets/install"
	"github.com/joeseverino/severino-hq/controller/secrets/project"
)

// call is what one run of hq-host was given beside its arguments.
type call struct {
	getenv         func(string) string
	euid           int
	stdin          io.Reader
	stdout, stderr io.Writer
	log            *slog.Logger
}

// command is one way to run hq-host.
type command struct {
	usage.Form
	// anyone is whether any account may run it; else root alone may.
	anyone bool
	// run is the command, given its form's values in order, and answers its
	// exit status.
	run func(ctx context.Context, c call, values []string) int
}

// drillOn is what a drill is run on: its web's name, whose release phase adds
// host.ReleaseSuffix, and what it is mounted.
const drillOn = "drill --name NAME --data VOLUME --run-dir DIR --app-env FILE "

// commands is every command: what it takes and says it does, who may run it
// and what it runs.
var commands = []command{
	{usage.Form{Words: "run-web", Does: "run the web container, until it stops (severino-hq-web.service)"}, false, func(ctx context.Context, c call, _ []string) int {
		return c.ended(runWeb(ctx, c))
	}},
	{usage.Form{Words: "hand-over", Does: "have another web take over from the one that serves (the reload of severino-hq-web.service)"}, false, func(ctx context.Context, c call, _ []string) int {
		return c.ended(handOver(ctx, c))
	}},
	{usage.Form{Words: "controller", Does: "ask every connection whether it answers, and change nothing"}, false, pass(host.Probe)},
	{usage.Form{Words: "controller --apply", Does: "run one controller pass that applies what is queued and sweeps"}, false, pass(host.Apply)},
	{usage.Form{Words: "controller --glance", Does: "read only the dashboard panels HQ waits on"}, false, pass(host.Glance)},
	{usage.Form{Words: "controller --events", Does: "hold the inbound-events socket until stopped"}, false, pass(host.Listen)},
	{usage.Form{Words: "renovate", Does: "run the dependency handoff a pass spooled"}, false, func(ctx context.Context, c call, _ []string) int {
		return c.ended(renovator(c.stdout).Run(ctx))
	}},
	{usage.Form{Words: "automation", Does: "run the automation worker until no run is queued"}, false, func(ctx context.Context, c call, _ []string) int {
		return c.ended(automation(c.stdout, c.stderr).Run(ctx))
	}},
	{usage.Form{Words: "deploy IMAGE", Does: "verify and pull IMAGE, then hand over to its hq-host"}, false, func(ctx context.Context, c call, values []string) int {
		return c.ended(deployer(c.stdout).Deploy(ctx, values[0], c.getenv("SUDO_USER"), piped(c.stdin)))
	}},
	// Its progress is on stderr, so stdout is what a run's summary shows.
	{usage.Form{Words: "rehearse IMAGE", Does: "verify and pull IMAGE, then run the half of its rehearsal that needs no approval, changing nothing live"}, false, func(ctx context.Context, c call, values []string) int {
		return c.ended(deployer(c.stderr).Rehearse(ctx, values[0], piped(c.stdin), c.stdout))
	}},
	{usage.Form{Words: "release IMAGE", Does: "switch HQ to IMAGE, install it, or roll back"}, false, func(ctx context.Context, c call, values []string) int {
		return c.ended(deployer(c.stdout).Release(ctx, values[0]))
	}},
	{usage.Form{Words: "release --stage DIR IMAGE", Does: "the same, from DIR, where deploy copied this program, which is removed when done"}, false, func(ctx context.Context, c call, values []string) int {
		defer os.RemoveAll(values[0])
		return c.ended(deployer(c.stdout).Release(ctx, values[1]))
	}},
	{usage.Form{Words: "release --forward --stage DIR IMAGE", Does: "the same, where no person named IMAGE, so one built before the running release is refused"}, false, func(ctx context.Context, c call, values []string) int {
		defer os.RemoveAll(values[0])
		d := deployer(c.stdout)
		d.Forward = true
		return c.ended(d.Release(ctx, values[1]))
	}},
	// The boot drill's, which runs a release's switch and its rollback on
	// images nothing signed.
	{usage.Form{Words: "replace --overlap ANSWER IMAGE", Does: "release's second half: switch HQ to IMAGE, a digest this host holds, verified by nothing here, install it, or roll back; ANSWER is what its rehearsal said of the overlap"}, false, func(ctx context.Context, c call, values []string) int {
		return c.ended(deployer(c.stdout).Replace(ctx, values[1], values[0]))
	}},
	{usage.Form{Words: "install IMAGE", Does: "make this a host that runs IMAGE: check what HQ needs of it, verify and pull IMAGE, set it up, have Tailscale serve HQ and make its first operator"}, false, func(ctx context.Context, c call, values []string) int {
		return c.ended(deployer(c.stdout).InstallImage(ctx, values[0], host.Place{}, operator(c)))
	}},
	{usage.Form{Words: "install --address ADDRESS IMAGE", Does: "the same, with HQ at ADDRESS, which a proxy of yours on this host serves to the network it asks for"}, false, func(ctx context.Context, c call, values []string) int {
		return c.ended(deployer(c.stdout).InstallImage(ctx, values[1], host.Place{Address: values[0]}, operator(c)))
	}},
	{usage.Form{Words: "install --address ADDRESS --network NETWORK IMAGE", Does: "the same, to the devices on NETWORK, such as 10.0.0.0/24"}, false, func(ctx context.Context, c call, values []string) int {
		return c.ended(deployer(c.stdout).InstallImage(ctx, values[2], host.Place{Address: values[0], Networks: values[1]}, operator(c)))
	}},
	{usage.Form{Words: "install", Does: "set the host up for the release in the root-owned tree"}, false, func(ctx context.Context, c call, _ []string) int {
		return c.ended(deployer(c.stdout).Install(ctx))
	}},
	{usage.Form{Words: "install --config FILE", Does: "the same, with FILE made host.json first, once this release reads it"}, false, func(ctx context.Context, c call, values []string) int {
		return c.ended(deployer(c.stdout).Configure(ctx, values[0]))
	}},
	{usage.Form{Words: "install --network NETWORK", Does: "let the devices on NETWORK reach the HQ installed here too, and restart it on that"}, false, func(ctx context.Context, c call, values []string) int {
		return c.ended(deployer(c.stdout).Admit(ctx, values[0]))
	}},
	{usage.Form{Words: "install --check", Does: "print what an install would change, changing nothing"}, false, func(ctx context.Context, c call, _ []string) int {
		drift, err := machine(c.stdout).SetupDrift(ctx, host.Lib)
		return c.drifted(drift, err, "An install would change nothing.")
	}},
	{usage.Form{Words: "setup RUNNER", Does: "install's second half: install the programs the units run, then apply the tree's setup in RUNNER, a digest this host holds, verified by nothing here"}, false, func(ctx context.Context, c call, values []string) int {
		runner, err := host.Pinned(values[0])
		if err != nil {
			return c.ended(err)
		}
		return c.ended(machine(c.stdout).Setup(ctx, runner, host.Lib, host.SetupLog))
	}},
	{usage.Form{Words: "setup --vars", Does: "print the variables the setup applies its playbook with"}, false, func(ctx context.Context, c call, _ []string) int {
		vars, err := machine(c.stdout).SetupVariables(ctx, host.Lib)
		if err == nil {
			_, err = fmt.Fprintln(c.stdout, string(vars))
		}
		return c.ended(err)
	}},
	{usage.Form{Words: "setup --tls", Does: "renew the certificate the events Worker answers its senders with (severino-hq-workerd-tls.service)"}, false, func(ctx context.Context, c call, _ []string) int {
		return c.ended(machine(c.stdout).RenewTLS(ctx, host.Lib))
	}},
	{usage.Form{Words: "connect PROVIDER [NAME=VALUE...]", Does: "have HQ use a credential of PROVIDER's, which is asked for or read from stdin, tried, and kept encrypted on this host"}, false, func(ctx context.Context, c call, values []string) int {
		return c.ended(controller(c.stdout, c.stderr, c.log).Connect(ctx, operator(c), values[0], values[1:]))
	}},
	{usage.Form{Words: "connect", Does: "print each connection this host keeps, and fail naming one that does not open"}, false, func(ctx context.Context, c call, _ []string) int {
		// The renderer's unit runs it as it stops, with how it ended.
		if c.getenv("SERVICE_RESULT") == "success" {
			return 0
		}
		return c.ended(controller(c.stdout, c.stderr, c.log).Kept(ctx))
	}},
	{usage.Form{Words: "disconnect NAME", Does: "forget the connection NAME this host keeps, whose credential works at its provider until it is revoked there"}, false, func(ctx context.Context, c call, values []string) int {
		return c.ended(controller(c.stdout, c.stderr, c.log).Disconnect(ctx, values[0]))
	}},
	{usage.Form{Words: "sync IMAGE", Does: "replace the root-owned tree with IMAGE's"}, false, func(ctx context.Context, c call, values []string) int {
		return c.ended(machine(c.stdout).Sync(ctx, values[0]))
	}},
	{usage.Form{Words: "verify", Does: "report where the host differs from its release, which check asks too (severino-hq-script-drift.service)"}, false, func(ctx context.Context, c call, _ []string) int {
		drift, err := machine(c.stdout).Verify(ctx)
		return c.drifted(drift, err, "The host is its release: the tree, its setup, the runner's sudo rules and nothing else.")
	}},
	{usage.Form{Words: "backup", Does: "back up HQ: its volumes (database, uploads and exports) and its secrets"}, false, func(ctx context.Context, c call, _ []string) int {
		return c.ended(machine(c.stdout).Backup(ctx, c.getenv))
	}},
	{usage.Form{Words: "backup --key", Does: "back HQ up every night from now on: make the key that opens its backups, print it once, and make the first"}, false, func(ctx context.Context, c call, _ []string) int {
		return c.ended(machine(c.stdout).SetUpBackup(ctx, host.BackupSettingsFile))
	}},
	{usage.Form{Words: "restore ARCHIVE", Does: "put HQ back as ARCHIVE, a decrypted one or the directory it was extracted to, holds it, or change nothing and say why"}, false, func(ctx context.Context, c call, values []string) int {
		return c.ended(deployer(c.stdout).Restore(ctx, values[0], func(asked string) bool {
			fmt.Fprintln(c.stdout, asked)
			person := operator(c)
			if person.Ask != nil {
				answer, err := person.Ask(ctx, "Type restore to go on: ", false)
				return err == nil && strings.TrimSpace(answer) == "restore"
			}
			answer, _ := bufio.NewReader(person.Piped).ReadString('\n')
			return strings.TrimSpace(answer) == "restore"
		}))
	}},
	{usage.Form{Words: "unit --serve", Does: "stop, start or restart the unit a container names, as one request on stdin asks (package unit)"}, true, func(ctx context.Context, c call, _ []string) int {
		return unit.Main(ctx, c.euid, c.stdin, c.stdout, systemd.Units())
	}},
	{usage.Form{Words: "check", Does: "say whether HQ here is well: it answers, its secrets were rendered, and the host is its release"}, true, func(ctx context.Context, c call, _ []string) int {
		return hostChecker(c.stdout, c.euid).Check(ctx)
	}},
	{usage.Form{Words: "receiver FOLDER", Does: "put the receiver a server's Caddy is managed through in FOLDER, once each file is proven to be a release's"}, false, func(ctx context.Context, c call, values []string) int {
		return c.ended(deployer(c.stdout).Receiver(ctx, host.ReceiverVersion, values[0]))
	}},
	{usage.Form{Words: "events", Does: "tell HQ of each change to a container and each failed job here, until stopped"}, false, func(ctx context.Context, c call, _ []string) int {
		hostevents.New(hostevents.TellHQ, c.log, hostevents.Docker(hostevents.DockerSocket, c.log), hostevents.Systemd()).Run(ctx)
		return 0
	}},
	{usage.Form{Words: "sign --provision CLIENT", Does: "make CLIENT's key for Pocket ID, web's or controller's, in this host's TPM (package sign)"}, true, signer("--provision")},
	{usage.Form{Words: "sign --renew CLIENT", Does: "replace CLIENT's key"}, true, signer("--renew")},
	{usage.Form{Words: "sign --serve CLIENT", Does: "answer one request on stdin with CLIENT's key"}, true, signer("--serve")},
	{usage.Form{Words: "sign --probe CLIENT", Does: "prove the TPM still signs with CLIENT's key"}, true, signer("--probe")},
	{usage.Form{Words: "mint-keys DIR LIST", Does: "mint once in DIR each secret LIST names, before the events Worker that reads them starts"}, false, func(_ context.Context, c call, values []string) int {
		return c.ended(host.MintKeys(values[0], values[1]))
	}},
	{usage.Form{Words: "rehearse-units IMAGE", Does: "start each program a unit of IMAGE runs once in that unit's sandbox, as a release's rehearsal does"}, false, func(ctx context.Context, c call, values []string) int {
		return c.ended(deployer(c.stdout).RehearseUnits(ctx, values[0]))
	}},
	// Run as the unit's own account, which may be none of root's (a signer's).
	{usage.Form{Words: hostcore.DryRun, Does: "read what a unit's run reads of the host, and nothing else"}, true, func(ctx context.Context, c call, _ []string) int {
		return c.ended(dryRun(ctx, c.euid))
	}},
	// CI's lint:units verifies the set install verifies, from this list.
	{usage.Form{Words: "verified DIR", Does: "print the units in DIR install verifies, one per line"}, true, func(_ context.Context, c call, values []string) int {
		shipped, err := host.Shipped(values[0])
		if err != nil {
			return c.ended(err)
		}
		verified, err := host.Verified(values[0], shipped)
		c.print(verified)
		return c.ended(err)
	}},
	// CI runs an image as a host does from this, in the image itself, so the
	// host's flag list is the only one.
	{usage.Form{Words: drillOn + "web IMAGE", Does: "print the docker arguments of IMAGE's web on a copy, one per line"}, true, func(_ context.Context, c call, values []string) int {
		c.print(drilled(values).Args())
		return 0
	}},
	{usage.Form{Words: drillOn + "release IMAGE [COMMAND...]", Does: "print those of its release phase, or of COMMAND in its place"}, true, func(_ context.Context, c call, values []string) int {
		c.print(drilled(values).ReleaseArgs(values[5:]...))
		return 0
	}},
}

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM, syscall.SIGHUP)
	code := run(ctx, os.Args[1:], os.Getenv, os.Geteuid(), os.Stdin, os.Stdout, os.Stderr)
	stop()
	os.Exit(code)
}

func forms() []usage.Form {
	forms := make([]usage.Form, len(commands))
	for i, command := range commands {
		forms[i] = command.Form
	}
	return forms
}

func run(ctx context.Context, args []string, getenv func(string) string, euid int, stdin io.Reader, stdout, stderr io.Writer) int {
	// An error is printed as well as logged, so the stream is struck of
	// every learned secret, not the log alone.
	stderr = mask.Writer(stderr)
	at, values, err := usage.Match("hq-host", forms(), args)
	if err != nil {
		fmt.Fprintln(stderr, err)
		return 2
	}
	if euid != 0 && !commands[at].anyone {
		fmt.Fprintln(stderr, "hq-host must run as root.")
		return 1
	}
	return commands[at].run(ctx, call{getenv: getenv, euid: euid, stdin: stdin, stdout: stdout, stderr: stderr, log: mask.Logger(stderr)}, values)
}

// ended is a run's exit status, 0 when it did what it was asked, its error
// said where it did not. The status of a deploy's error is the one
// deploy/outcomes.json declares for the outcome it reports, which the Deploy
// workflow reads to say what production runs; a failure that carries no
// outcome exits as not-deployed does, 1.
func (c call) ended(err error) int {
	if err == nil {
		return 0
	}
	fmt.Fprintln(c.stderr, err)
	// systemd keeps what a unit last said of itself until it next starts,
	// so the unit's reading carries why this run failed (host.unit's status).
	failure, _, _ := strings.Cut(mask.Text(err.Error()), "\n")
	_ = host.Notify(c.getenv("NOTIFY_SOCKET"), "STATUS="+failure)
	return host.OutcomeOf(err).Exit
}

// drifted reports a check of the host: each line of drift, failing, or clean
// when there is none.
func (c call) drifted(drift []string, err error, clean string) int {
	if err != nil {
		return c.ended(err)
	}
	for _, line := range drift {
		fmt.Fprintln(c.stderr, "drift:", line)
	}
	if len(drift) > 0 {
		return 1
	}
	fmt.Fprintln(c.stdout, clean)
	return 0
}

func (c call) print(lines []string) {
	for _, line := range lines {
		fmt.Fprintln(c.stdout, line)
	}
}

// pass is the run of one controller pass.
func pass(asked host.Pass) func(context.Context, call, []string) int {
	return func(ctx context.Context, c call, _ []string) int {
		return c.ended(controller(c.stdout, c.stderr, c.log).Run(ctx, asked))
	}
}

// signer is the run of `hq-host sign` that does verb, on the host's
// configuration, which must read: a signer that took an unreadable file for
// none would refuse every request with the wrong reason. Its units run it as
// a signer's account, which may not open the file, and hand it a copy as a
// credential; run by hand, it is root, and reads the file before it gives
// root up.
func signer(verb string) func(context.Context, call, []string) int {
	return func(_ context.Context, c call, values []string) int {
		path := host.ConfigFile
		if dir := c.getenv("CREDENTIALS_DIRECTORY"); dir != "" {
			path = filepath.Join(dir, host.ConfigCredential)
		}
		config, err := host.LoadConfig(path)
		if err != nil {
			fmt.Fprintf(c.stderr, "hq-host sign: %v\n", err)
			return 1
		}
		return sign.Main(verb, sign.Client(values[0]), c.stdin, c.stdout, c.stderr, &sign.Signer{
			Config: config.Signer,
			Keys:   host.SignKeyDir,
			Device: host.TPMDevice,
			Open:   func() (transport.TPMCloser, error) { return linuxtpm.Open(host.TPMDevice) },
			Notify: func(state string) error { return host.Notify(c.getenv("NOTIFY_SOCKET"), state) },
			Now:    time.Now,
			Log:    c.log,
			Caller: hostcore.WebUID,
			Become: sign.Become,
			Former: func(client sign.Client) ([]string, error) {
				return machine(c.stderr).FormerKeys(context.Background(), string(client), host.ACMEDir)
			},
		})
	}
}

// drilled is the web a drill's values describe, in drillOn's order and then
// the image.
func drilled(values []string) host.Web {
	return host.Web{Image: values[4], Copy: &host.Copy{
		Name: values[0], Volumes: map[string]string{"/data": values[1]}, RunDir: values[2], AppEnv: values[3],
	}}
}

func runWeb(ctx context.Context, c call) error {
	period, err := host.StartPeriod(c.getenv(host.StartPeriodEnv))
	if err != nil {
		return err
	}
	listener, err := host.HeldListener(c.getenv)
	if err != nil {
		return err
	}
	handover, err := host.HandoverOf(c.getenv(host.HandoverEnv))
	if err != nil {
		return err
	}
	runner := &host.WebRunner{
		Hand:     func(ctx context.Context, dir string) error { return listener.Hand(ctx, dir, hostcore.WebUID) },
		Handoffs: host.WebHandoffs,
		Asks:     host.WebAsksDir,
		HandOver: handover,
		Again: func(handover host.Handover) error {
			// The later of two values counts, to this program and to the next.
			env := slices.DeleteFunc(os.Environ(), func(held string) bool { return strings.HasPrefix(held, host.HandoverEnv+"=") })
			env = append(env, host.HandoverEnv+"="+handover.String())
			return listener.Again(&hostcore.Cmd{Cmd: hostcore.Process(ctx, env, host.HostProgram, "run-web")})
		},
		Overlaps:  host.OverlapFile,
		Lock:      host.WebLock,
		Release:   host.ReleaseFile,
		SecretDir: host.WebSecretDir,
		RootUID:   0, WebUID: hostcore.WebUID,
		Docker: hostcore.Docker,
		Notify: func(state string) error { return host.Notify(c.getenv("NOTIFY_SOCKET"), state) },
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
		Stdout:         c.stdout, Stderr: c.stderr, Log: c.log,
		// HQ starts only on a configuration that reads, so what holds its
		// sign-in key is the host's choice and never a default.
		Config:  func() (host.Config, error) { return host.RequiredConfig(host.ConfigFile) },
		SignDir: host.SignWebDir, SecretKey: host.SecretKeyFile, Roots: host.HostRoots,
	}
	return runner.Run(ctx)
}

// handOver asks the web unit's main process, which systemd names to the
// unit's ExecReload=, for a handover.
func handOver(ctx context.Context, c call) error {
	pid, err := strconv.Atoi(c.getenv("MAINPID"))
	if err != nil {
		return errors.New("run it as systemctl reload " + hostcore.WebUnit)
	}
	return host.Asks(host.WebAsksDir).Ask(ctx, pid, time.Second)
}

func hostChecker(out io.Writer, euid int) *host.Checker {
	return &host.Checker{
		Root: euid == 0,
		Lib:  host.Lib, RootUID: 0,
		FreeBytes: host.DeployFreeBytes,
		Command:   hostcore.Command, Units: systemd.Units(), Out: out,
		SignKeys: host.SignKeyDir, SignSockets: host.SignSocketDir,
		Account: host.SystemAccount, GroupID: host.SystemGroupID,
		HostConfig: host.ConfigFile, AppEnv: filepath.Join(host.WebSecretDir, hostcore.AppEnvName), Workerd: host.WorkerdProgram, OnTailnet: host.OnTailnet,
	}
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
		Systemd:    host.SystemdDir,
		Tmpfiles:   "/etc/tmpfiles.d",
		LogDir:     "/var/log/severino-hq",
		State:      host.StateDir,
		Seal:       host.SealDir,
		SealPublic: host.SealPublicKey,
		SecretKey:  host.SecretKeyFile,
		KeptDir:    project.KeptDir,
		AppEnv:     filepath.Join(host.WebSecretDir, hostcore.AppEnvName),
		Roots:      host.HostRoots,
		Runtime:    runtimeDir(),
		Backups:    host.BackupDir,
		Runs:       host.RunsDir,
		Sudoers:    "/etc/sudoers.d",
		HostConfig: host.ConfigFile,
		Units:      systemd.Units(),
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
	config, err := hostConfiguration(stderr)
	// One that cannot be read chooses no holder for the pass's key, which the
	// container refuses rather than keep a key file.
	key := host.ClientKey{}
	if err == nil {
		key = host.ClientKeyOf(config, host.SignControllerDir)
	}
	return &host.Controller{
		Machine:        machine(stdout),
		SecretDir:      hostcore.SecretDir,
		ACME:           host.ACMEDir,
		Tailscaled:     host.TailscaledSocket,
		TailscaledUnit: host.TailscaledEnabledUnit,
		NftablesUnit:   host.NftablesEnabledUnit,
		UnitSocket:     host.UnitSocket,
		LocalEvents:    host.LocalEventsSocket,
		LocalKeys:      host.LocalEventsKeys,
		ClientKey:      key,
		Grants:         host.Grants(config),
		WorkerBell:     host.AutomationDoorbell,
		DependencyRun:  host.DependencyRunFile,
		MountTable:     hostcore.MountTable,
		Statfs:         hostcore.Statfs,
		RebootRequired: hostcore.RebootRequired,
		Born:           born.At,
		Mounted:        install.SystemMounts,
		Connections:    requireConnections,
		Lock:           host.IdentityLock.Shared,
		LookPath:       exec.LookPath,
		Now:            time.Now,
		Stdout:         stdout, Stderr: stderr, Log: log,
	}
}

// hostConfiguration is the host's own configuration, for what a pass adds
// from it. One that cannot be read adds nothing, and says why.
func hostConfiguration(stderr io.Writer) (host.Config, error) {
	config, err := host.LoadConfig(host.ConfigFile)
	if err != nil {
		fmt.Fprintf(stderr, "The host's own configuration was not read: %v\n", err)
	}
	return config, err
}

func automation(stdout, stderr io.Writer) *host.Automation {
	config, _ := hostConfiguration(stderr)
	id, _ := os.Hostname()
	return &host.Automation{
		Machine:     machine(stdout),
		Source:      host.Source(host.BuildSource),
		SecretDir:   hostcore.SecretDir,
		Journal:     host.AutomationState,
		NoExec:      hostcore.NoExec,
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

// dryRun reads what a pass reads of the host itself: the mount table, the
// renderer's directory's mount and, as root, a unit from systemd. The
// rehearsal runs it in each unit's sandbox, so a path or a bus one hides
// fails the release before it is installed.
func dryRun(ctx context.Context, euid int) error {
	if euid == 0 {
		if _, err := systemd.Units().Unit(ctx, hostcore.WebUnit); err != nil {
			return fmt.Errorf("systemd could not be asked for %s: %w", hostcore.WebUnit, err)
		}
	}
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
		Drain:     3 * time.Minute,
		Poll:      5 * time.Second,
		FreeBytes: host.DeployFreeBytes,
		FreeOn:    "/",
		Port:      host.WebPort,
		Local:     host.LocalNetwork,
		OnTailnet: host.OnTailnet,
		Rehearsal: host.Rehearsal{
			SecretDir: hostcore.SecretDir, ACME: host.ACMEDir,
			LookPath: exec.LookPath, Poll: 250 * time.Millisecond, Ready: host.RehearsalReady, Migrate: host.ReleaseBound,
			Lock: host.RehearsalLock,
		},
		Lock: host.DeployLock, WebLock: host.WebLock, RestoreLock: host.RestoreLock, Asks: host.WebAsksDir,
		GitHub: &http.Client{Timeout: 30 * time.Second},
	}
}

// operator is who runs this, asked on their terminal where stdin is one.
// systemd reads each answer, in a program an interrupt ends as it would any
// other, so no question outlives one.
func operator(c call) host.Operator {
	if !terminal(c.stdin) {
		return host.Operator{Piped: c.stdin}
	}
	return host.Operator{Ask: func(ctx context.Context, question string, hidden bool) (string, error) {
		echo := "--echo=yes"
		if hidden {
			echo = "--echo=no"
		}
		command := hostcore.Command(ctx, "systemd-ask-password", echo, "--emoji=no", "--timeout=0", "-n", question)
		command.Stdin, command.Stderr = c.stdin, c.stderr
		answer, err := command.Output()
		if err != nil {
			return "", fmt.Errorf("%q was not answered: %w", question, err)
		}
		return string(answer), nil
	}}
}

// piped is stdin when something was piped to it: the deploy job writes the
// registry credential there, and a person at a terminal has none to give.
func piped(stdin io.Reader) io.Reader {
	if terminal(stdin) {
		return nil
	}
	return stdin
}

// terminal is whether stream is a terminal, which alone has a window: a unit's
// stdin is /dev/null, a character device as a terminal is.
func terminal(stream any) bool {
	file, ok := stream.(*os.File)
	if !ok {
		return false
	}
	_, err := unix.IoctlGetWinsize(int(file.Fd()), unix.TIOCGWINSZ)
	return err == nil
}
