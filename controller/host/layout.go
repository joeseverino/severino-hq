// Package host is what an HQ host is made of: the accounts, paths, names and
// units every host program agrees on, declared once. The ones hq-secrets and
// hq-edge need too are hostcore's (controller/internal/hostcore), so those
// root programs link none of host's dependencies.
package host

import (
	"fmt"
	"regexp"
	"time"

	"github.com/joeseverino/severino-hq/controller/internal/flock"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// The bounds a boot nests: the web unit waits out one render, then the
// release phase, then HQ's start, and stops HQ within its own stop timeout.
// The unit files restate them, and a test holds each to these.
const (
	// RenderBound is the longest one render runs: the secrets unit's
	// TimeoutStartSec, and how long the web unit waits for its environment.
	RenderBound = 4 * time.Minute
	// ReleaseBound is the longest a release phase migrates, live and in the
	// rehearsal: the three minutes GitLab's migration style guide gives a
	// regular migration, past which data work belongs on a job.
	ReleaseBound = 3 * time.Minute
	// HealthStartPeriod is how long HQ may take to answer healthy.
	HealthStartPeriod = 60 * time.Second
	// StartPeriodEnv shortens HealthStartPeriod for one host, so a release
	// that cannot serve fails its start sooner. Only the boot drill sets it.
	StartPeriodEnv = "SEVERINO_HQ_HEALTH_START_PERIOD"
	// StopGrace is how long HQ is given to exit on its own before docker
	// kills it. Its server goes on serving for a moment (hq/config/serve.py
	// LAME_DUCK_SECONDS), then lets a request in flight run for its graceful
	// bound (GRACEFUL_SHUTDOWN_SECONDS there), then its lifespan
	// gives the bridge's server the same, and a request cut while it ran on
	// a thread, which the process waits for as it exits, has one more: that
	// moment and three bounds, which a test holds it to.
	StopGrace = 17 * time.Second
	// StopBound is the whole stop: StopGrace, then docker's kill and the
	// removal of the stopped container, which take a second or two and are
	// given ten. The web unit's TimeoutStopSec is longer, so systemd never
	// kills the stop and leaves the container running.
	StopBound = StopGrace + 10*time.Second
	// HandoverBound is the longest a handover takes to have another web serve:
	// a render waited for, a release phase and a start. AskBound is how long
	// one that asked waits for its answer, which comes once the web that
	// served has stopped. The web unit's start timeout, which bounds a reload
	// too, is longer, so an ask always ends in words.
	HandoverBound = RenderBound + ReleaseBound + HealthStartPeriod
	AskBound      = HandoverBound + StopBound + 5*time.Second
)

// WebHandoffs are the host directories a web waits for its listener in
// (port.go): two, so a web that takes over never shares one with the web it
// takes over from.
var WebHandoffs = [2]string{"/run/severino-hq-handoff/a", "/run/severino-hq-handoff/b"}

// StartPeriod is the health start period StartPeriodEnv asks for:
// HealthStartPeriod when unset, and never longer, since the web unit's start
// timeout is bounded by it.
func StartPeriod(value string) (time.Duration, error) {
	if value == "" {
		return HealthStartPeriod, nil
	}
	period, err := time.ParseDuration(value)
	if err != nil || period <= 0 || period > HealthStartPeriod {
		return 0, fmt.Errorf("%s=%q is not a span of at most %s", StartPeriodEnv, value, HealthStartPeriod)
	}
	return period, nil
}

const (
	// WebSocketUnit holds HQ's port from boot to shutdown and hands it to the
	// web unit (port.go).
	WebSocketUnit = "severino-hq-web.socket"
	// WebAsksDir is the web unit's RuntimeDirectory, where it is asked to hand
	// over (Asks).
	WebAsksDir = "/run/severino-hq-web"
	// OverlapFile holds the image a deploy found may serve beside the one
	// before it, so hand over from it. A handover to any other is refused.
	OverlapFile = StateDir + "/overlaps"
	// SecretsUnit renders the application environment from the vault, and
	// ControllerUnit runs one controller pass: the units HQ's findings tell an
	// operator to start or read, so HQ declares them.
	SecretsUnit    = string(runtime.SecretsUnit)
	ControllerUnit = string(runtime.ControllerUnit)
	// GlanceUnit runs one glance pass, beside a controller pass; HQ keeps
	// its last run for each release.
	GlanceUnit = string(runtime.GlanceUnit)
	// DriftUnit runs `hq-host verify` daily; HQ keeps its last run for each
	// release too.
	DriftUnit = string(runtime.DriftUnit)
	// BackupUnit snapshots HQ's volumes.
	BackupUnit = "severino-hq-backup.service"
	// DeployFreeBytes is the free space on / a deploy needs before it pulls.
	DeployFreeBytes = 512 << 20

	// Lib is the root-owned tree a release installs and every unit runs from.
	Lib = "/usr/local/lib/severino-hq"
	// HostProgram is this program, in the tree.
	HostProgram = Lib + "/deploy/bin/hq-host"
	// ControllerProgram is the controller in the image, which a pass's
	// container runs in place of HQ's own entrypoint.
	ControllerProgram = "/usr/local/bin/hq-controller"

	// WebSecretDir holds the application environment the web container binds.
	WebSecretDir = hostcore.SecretDir + "/web"
	// StateDir holds what the host records about itself across boots.
	StateDir = "/var/lib/severino-hq"
	// ReleaseFile names the image the web unit runs: one digest-pinned
	// reference, written by a deploy.
	ReleaseFile = StateDir + "/release"
	// BridgeSocket is where HQ serves the controller's contract, in the
	// bridge volume. The web container is told it, and the controller mounts
	// that volume, from this one declaration.
	BridgeSocket = "/run/hq-bridge/bridge.sock"
	// AutomationBridgeSocket is where HQ serves the automation worker its
	// claim, renewal and report, in a volume of its own, so the worker, run
	// as the web account, is lent this socket and never the controller's.
	AutomationBridgeSocket = "/run/hq-automation-bridge/bridge.sock"
	// EventsBridgeSocket is where HQ serves the event readers the events
	// action alone, in a volume of its own: the listener is lent it, and
	// `hq-controller events` in the web container reaches it there.
	EventsBridgeSocket = "/run/hq-events-bridge/bridge.sock"
	// LocalEventsSocket is where systemd binds the listener's socket to the
	// events Worker this host runs (severino-hq-workerd.socket), in a
	// directory of the web account's alone, and LocalEventsKeys where the
	// secrets that Worker shares with its senders and its listener are
	// minted, root's alone (deploy/systemd/severino-hq-workerd.service.d).
	LocalEventsSocket = "/run/severino-hq-events-local/listener.sock"
	LocalEventsKeys   = "/var/lib/severino-hq/local-events"
	// LocalEventsTokenName is the listener's token's file there: the Worker
	// secret the listener's socket is checked with
	// (control_plane.inbound_worker.SOCKET_TOKEN).
	LocalEventsTokenName = "SOCKET_TOKEN"
	// WorkerdProgram is the runtime that Worker runs in, root's, outside the
	// tree a deploy replaces, as the install puts it there (InstallWorkerd).
	WorkerdProgram = "/usr/local/lib/severino-hq-workerd/workerd"
	// UnitSocketDir holds the socket root's `hq-host unit --serve` answers
	// on (severino-hq-unit.socket). Only WebUID may enter it, and only the
	// controller's container mounts it, at the same path.
	UnitSocketDir = "/run/severino-hq-unit"
	UnitSocket    = UnitSocketDir + "/unit.sock"
	// SignWeb and SignController are the callers of `hq-host sign`, each
	// with a directory of its own in SignSocketDir and in SignKeyDir.
	SignWeb        = "web"
	SignController = "controller"
	// SignSocketDir holds one directory for each caller of `hq-host sign
	// --serve`, with that caller's socket in it (severino-hq-sign-web.socket
	// and severino-hq-sign-controller.socket), each root's, entered only by
	// that caller's group, and mounted into that caller's container alone, at
	// SignSocketTarget. SignKeyDir holds, in a directory per caller that its
	// signer's account owns, the key the TPM wrapped.
	SignSocketDir     = "/run/severino-hq-sign"
	SignWebDir        = SignSocketDir + "/" + SignWeb
	SignControllerDir = SignSocketDir + "/" + SignController
	SignSocketTarget  = "/run/severino-hq-sign"
	SignSocketName    = "sign.sock"
	SignKeyDir        = StateDir + "/sign"
	// TPMDevice is the kernel's resource manager for the TPM, which keeps
	// each open's transient objects its own.
	TPMDevice = "/dev/tpmrm0"
	// SignProbeUnit runs `hq-host sign --probe CALLER` at boot, on each
	// install and when the caller's key directory changes
	// (SignProbePathUnit), an instance for each caller as its signer's
	// account; `hq-host check` reads each one's last run and the status it
	// left. It exits SignProbeInFile on a host with a TPM whose keys are in
	// files, which its unit counts a success, and SignProbeUnprovisioned
	// where the caller's key is not yet made, a failure whose next step is
	// --provision, which an install names and does not fail on.
	SignProbeUnit          = "severino-hq-sign-probe@.service"
	SignProbePathUnit      = "severino-hq-sign-probe@.path"
	SignProbeInFile        = 3
	SignProbeUnprovisioned = 4
	// ConfigCredential is the name a signer's unit hands it ConfigFile by
	// (LoadCredential=), which its account may not open itself.
	ConfigCredential = "host.json"
	// DeployLockDir is root's alone and mounted nowhere (flock.Lock), and the
	// tmpfiles rule makes the lock in it at boot, since the socket's service
	// sees /run read-only.
	DeployLockDir = "/run/severino-hq-deploy"
	// DeployLock is held exclusively while a deploy replaces the release and
	// holds its timers, and shared by the unit socket while it acts on a unit
	// the release ships, so HQ never starts one a deploy stopped on purpose.
	DeployLock = DeployLockDir + "/deploy.lock"
	// WebLock is held exclusively while a rollback puts HQ's database back,
	// and taken shared as the web unit starts, so a request the held port
	// queues cannot start HQ on a database being replaced.
	WebLock = DeployLockDir + "/web.lock"
	// RehearsalLock is held exclusively by a rehearsal, and by a deploy from
	// before its own to its end: every rehearsal uses the same names, and one
	// reads whether the live web restarted.
	RehearsalLock = DeployLockDir + "/rehearsal.lock"
	// RestoreLock is held exclusively by a restore, which puts back what it finds
	// one before it left.
	RestoreLock = DeployLockDir + "/restore.lock"
	// ACMEDir is the controller's certificate state on the host.
	ACMEDir = "/opt/apps/severino-hq/secrets/acme"
	// SealDir holds the private keys HQ's web seals secrets to: the
	// controller's alone, lent to a pass read-only and never to the web.
	SealDir = "/opt/apps/severino-hq/secrets/seal"
	// SealPublicKey is the public half the web seals with, root's, so the
	// account the web and the controller share cannot replace it.
	SealPublicKey = StateDir + "/seal/public.key"
	// SecretKeyFile is the key HQ signs its sessions with (prepareSecretKey),
	// beside what is the controller's alone and lent to the web alone.
	SecretKeyFile = "/opt/apps/severino-hq/secrets/django.key" //nolint:gosec // G101: a file's path
	// SystemdDir is where systemd reads the units the machine's administrator
	// creates (systemd.unit(5)), HQ's installed ones among them.
	SystemdDir = "/etc/systemd/system"
	// TailscaledEnabledUnit is the link systemctl enable keeps for tailscaled:
	// the durable sign that this host has a tailnet, there while the daemon
	// restarts and after a reboot.
	TailscaledEnabledUnit = SystemdDir + "/multi-user.target.wants/tailscaled.service"
	// NftablesEnabledUnit is the same link for the unit that loads the host's
	// firewall.
	NftablesEnabledUnit = SystemdDir + "/sysinit.target.wants/nftables.service"

	// RenovateSpool is root's directory on /run's tmpfs that a valid
	// dependency handoff waits in, and each run stages its environment files
	// in; RenovateUnit's path unit starts it when a handoff arrives.
	RenovateSpool = "/run/severino-hq-renovate"
	RenovateUnit  = "severino-hq-renovate.service"
	// DependencyRunFile is the last dependency run's outcome, root's, which
	// the next controller pass is given read-only.
	DependencyRunFile = StateDir + "/renovate/dependency-run.json"

	// AutomationUnit runs the automation worker until no run is queued. Its
	// path unit starts it when HQ rings AutomationDoorbell, beside the
	// controller's.
	AutomationUnit     = "severino-hq-automation.service"
	AutomationDoorbell = hostcore.RunDir + "/automation-doorbell"
	// ControllerDoorbell is the file HQ replaces when a pass is due, which
	// the controller's path unit waits for and a pass under way hears.
	ControllerDoorbell = hostcore.RunDir + "/controller-doorbell"
	// controllerBellDir is where a pass finds the doorbell's directory,
	// read-only: beside RunDir, whose targets the pass's other files take.
	controllerBellDir = "/run/hq-doorbell"
	// AutomationState is the worker's journal directory, the one place it
	// writes that outlives a crash: the worker's account's alone, made by
	// the tmpfiles rule.
	AutomationState = StateDir + "/automation"
	// AutomationImage is the worker's image in the tree, one digest-pinned
	// reference; a release without one runs no worker.
	AutomationImage = "deploy/automation/image"
	// RenovateImage is Renovate's, pinned in the tree the same way.
	RenovateImage = "deploy/renovate/image"
	// LongestRun is the longest run a playbook's declaration may ask for: HQ's
	// LONGEST_TIMEOUT_SECONDS (tested).
	LongestRun = time.Hour
	// automationWork is room for what the worker does around one run, its
	// checkout and its report.
	automationWork = 10 * time.Minute
	// AutomationBound is the longest the worker runs before it is removed. It
	// works every queued run in turn, so it covers one of the longest behind
	// another as long: an update's apply and the host's after it. The unit's
	// start timeout outlasts it (tested).
	AutomationBound = 2 * (LongestRun + automationWork)
)

// IdentityLock is the renderer's lock on the connections document and the
// identities, held shared while a run copies them.
var IdentityLock = flock.Lock{Path: hostcore.SecretDir + "/" + hostcore.IdentityLockName, Wait: hostcore.IdentityLockWait}

// Renderers names each secret renderer on the host and its status document
// in SecretDir. The name, one HQ declares with the unit that runs it, is all
// HQ is told of where a document came from.
var Renderers = []struct{ Name, Status string }{
	{string(runtime.SecretRendererHQ), "status.json"},
}

// Volume is a named docker volume and where the container mounts it. A host's
// data is under these names, so one renamed would start HQ empty.
type Volume struct{ Name, Target string }

// Volumes are HQ's state: the database, uploads, exports and the bridge
// sockets' directories. A backup reads the same volumes.
var Volumes = []Volume{
	{"severino-hq_severino_data", "/data"},
	{"severino-hq_severino_media", "/media"},
	{"severino-hq_severino_exports", "/exports"},
	{"severino-hq_severino_bridge", "/run/hq-bridge"},
	{"severino-hq_severino_automation_bridge", "/run/hq-automation-bridge"},
	{"severino-hq_severino_events_bridge", "/run/hq-events-bridge"},
}

// volumeAt is the declared volume the container mounts at target.
func volumeAt(target string) Volume {
	for _, volume := range Volumes {
		if volume.Target == target {
			return volume
		}
	}
	panic("no volume is declared at " + target)
}

// On the data volume: the database, the copy of it a boot keeps before
// changing its schema, which a release that fails puts back, and the web's
// sign-in key where a file holds it (OIDC_RP_CLIENT_KEY_PATH in
// hq/config/settings.py).
const (
	Database       = "severino.sqlite3"
	SchemaSnapshot = Database + ".before-migrate"
	SignInKeyFile  = "sign-in-key.pem"
)

// pinned is an image reference that names its content: a repository and an
// optional tag, then the digest. A tag alone could be moved under a host.
var pinned = regexp.MustCompile(`^[a-z0-9]+(?:[._/-][a-z0-9]+)*(?::[0-9]+)?(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?@sha256:[0-9a-f]{64}$`)

// Pinned returns ref when it is a digest-pinned image reference.
func Pinned(ref string) (string, error) {
	if !pinned.MatchString(ref) {
		return "", fmt.Errorf("%q is not a digest-pinned image reference", ref)
	}
	return ref, nil
}
