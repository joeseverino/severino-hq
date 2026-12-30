package host

import (
	"cmp"
	"context"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"os/user"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
)

// What a check of the deploy host exits with: the host is ready for this
// release, something on it is wrong, or nothing was found wrong but whether
// it is the release it runs could not be read.
const (
	CheckReady      = 0
	CheckFailed     = 1
	CheckUnverified = 3
)

// Checker says whether this host's HQ is well: it answers, its secrets were
// rendered, and the host is the release it runs, set up as that release sets it
// up. It is also the deploy host's half of a preflight: run there by the
// operator's own account from a build of the release being checked, so what
// is checked is what that release needs. Read-only: it changes nothing, and
// prints verdicts, never file contents, and of sudo's rules only a command
// it fails. Its sudo never prompts.
type Checker struct {
	// Root is that root runs it, which asks as itself rather than through sudo.
	Root bool
	// Lib is where the tree is installed.
	Lib string
	// RootUID owns every program a sudo rule names, and the directories
	// above it.
	RootUID uint32
	// FreeBytes is the free space a deploy needs on /.
	FreeBytes uint64
	Command   func(ctx context.Context, name string, args ...string) *hostcore.Cmd
	// Units is this host's systemd (package systemd).
	Units Units
	Out   io.Writer
	// SignKeys and SignSockets hold a directory per signer's caller
	// (SignKeyDir, SignSocketDir). Account is an account's uid and the
	// names of its groups, and GroupID a group's gid, from the host's
	// databases (SystemAccount, SystemGroupID).
	SignKeys, SignSockets string
	Account               func(name string) (uid uint32, groups []string, err error)
	GroupID               func(name string) (uint32, error)
	// HostConfig is host.json, and AppEnv the application environment the
	// renderer wrote (Machine.AppEnv).
	HostConfig, AppEnv string
	// OnTailnet is whether this machine is on a tailnet (OnTailnet on a host).
	OnTailnet func() bool

	failed, unverified bool
}

func (c *Checker) ok(format string, args ...any) { fmt.Fprintf(c.Out, "ok      "+format+"\n", args...) }

func (c *Checker) bad(format string, args ...any) {
	fmt.Fprintf(c.Out, "FAIL    "+format+"\n", args...)
	c.failed = true
}

func (c *Checker) unknown(format string, args ...any) {
	fmt.Fprintf(c.Out, "UNKNOWN "+format+"\n", args...)
	c.unverified = true
}

// skip is a fact the check cannot read whose absence no release depends on.
func (c *Checker) skip(format string, args ...any) {
	fmt.Fprintf(c.Out, "skip    "+format+"\n", args...)
}

// Check runs every check and returns the exit it adds up to.
func (c *Checker) Check(ctx context.Context) int {
	c.answers(ctx)
	c.verified(ctx)
	c.signers(ctx)
	c.started(ctx)
	c.egress(ctx)
	c.rootsAlone()
	c.room()
	switch {
	case c.failed:
		return CheckFailed
	case c.unverified:
		return CheckUnverified
	}
	return CheckReady
}

// asRoot is a command run as root, which fails where sudo would prompt.
func (c *Checker) asRoot(ctx context.Context, name string, args ...string) *hostcore.Cmd {
	if c.Root {
		return c.Command(ctx, name, args...)
	}
	return c.Command(ctx, "sudo", append([]string{"-n", name}, args...)...)
}

// answers: HQ answers its own health check, as Docker last asked it, so no
// port is opened here; and the renderer's last run wrote what HQ reads.
func (c *Checker) answers(ctx context.Context) {
	docker := func(ctx context.Context, args ...string) *hostcore.Cmd { return c.Command(ctx, "docker", args...) }
	switch health := hostcore.Health(ctx, docker, hostcore.Container); health {
	case "healthy":
		c.ok("HQ answers its health check")
	case "":
		c.skip("Docker doesn't show HQ's health; 'systemctl status %s' says whether it's running", hostcore.WebUnit)
	default:
		c.bad("HQ is %s; 'journalctl -u %s' says why", health, hostcore.WebUnit)
	}
	if state, err := c.Units.Unit(ctx, SecretsUnit); err == nil && state.ActiveState == "failed" {
		c.bad("HQ couldn't load its secrets, so it keeps using the old ones; 'journalctl -u %s' says why", SecretsUnit)
	}
}

// hostRelative is HostProgram's path in the tree.
var hostRelative = strings.TrimPrefix(HostProgram, Lib+"/")

// verified: the host is the release it runs, the tree, the units, the
// runner's sudo rules and nothing else. hq-host verify runs as root, the one
// account that can read every sudo rule. Where sudo asks for a password, the
// evidence is the drift unit's last run, which systemd reports to anyone,
// provided it started after this release was installed: every deploy
// rewrites the tree's .source, and verify compares the two.
func (c *Checker) verified(ctx context.Context) {
	out, err := c.asRoot(ctx, filepath.Join(c.Lib, hostRelative), "verify").CombinedOutput()
	if err == nil {
		c.ok("this server matches its release, including the runner's sudo rules")
		return
	}
	drifted := false
	for line := range strings.SplitSeq(string(out), "\n") {
		if drift, ok := strings.CutPrefix(line, "drift: "); ok {
			c.bad("%s", drift)
			drifted = true
		}
	}
	if drifted {
		return
	}
	installed, err := os.Stat(filepath.Join(c.Lib, ".source"))
	if err != nil {
		c.unknown("hq-host verify needs a password here; run 'sudo hq-host verify'")
		return
	}
	switch outcome, _ := c.lastRun(ctx, DriftUnit, installed.ModTime()); outcome {
	case "success":
		c.ok("this server matches its release, including the runner's sudo rules (%s, since this release was installed)", DriftUnit)
	case "failure":
		c.bad("%s failed since this release was installed; 'journalctl -u %s' says why", DriftUnit, DriftUnit)
	default:
		c.unknown("hq-host verify needs a password here, and %s has not run since this release was installed; run 'sudo systemctl start %s'", DriftUnit, DriftUnit)
	}
}

// lastRun is how unit's last run ended, when it started after since and has
// finished: "success" as systemd counts it, "failure", or "" for no such run,
// of a unit its condition kept from running or the host does not have among
// them; and the status it left (STATUS=), which systemd keeps until it next
// starts.
func (c *Checker) lastRun(ctx context.Context, unit string, since time.Time) (outcome, said string) {
	state, err := c.Units.Unit(ctx, unit)
	started, exited := state.ExecMainStart, state.ExecMainExit
	switch {
	case err != nil, !state.ConditionResult, !started.After(since) || exited.Before(started) || state.ActiveState == "activating":
		return "", ""
	case state.Result == "success":
		return "success", state.StatusText
	}
	return "failure", state.StatusText
}

// signers: each caller's signer account, its key's directory and its
// socket's directory are as the release's install made them, and its probe
// has run since and says what holds its key, or why not and the command that
// fixes it, a directory above the key that shuts the signer out among them. A
// provision or renew changes the key's directory, which starts the probe again
// (SignProbePathUnit).
func (c *Checker) signers(ctx context.Context) {
	installed, err := os.Stat(filepath.Join(c.Lib, ".source"))
	if err != nil {
		return
	}
	for _, caller := range SignCallers {
		unit := SignProbeOf(caller)
		outcome, said := c.lastRun(ctx, unit, installed.ModTime())
		c.signer(caller)
		switch {
		case outcome == "success" && said != "":
			c.ok("%s: %s", unit, said)
		case outcome == "success":
		case outcome == "failure" && said != "":
			c.bad("%s: %s", unit, said)
		case outcome == "failure":
			c.bad("%s failed before it could say why; 'journalctl -u %s' says how it ended", unit, unit)
		default:
			c.bad("%s has not run since this release was installed; run 'sudo systemctl start %s', then 'journalctl -u %s' says how it ended", unit, unit, unit)
		}
	}
}

// started: the running web was started on the address, the settings and the
// holder of its sign-in key host.json names now, which are read once, as it
// starts, and which networks that has it let in.
func (c *Checker) started(ctx context.Context) {
	config, err := RequiredConfig(c.HostConfig)
	if errors.Is(err, fs.ErrPermission) {
		c.skip("%v, so HQ wasn't compared with it", err)
		return
	}
	// Every reader of it is this release's hq-host: each sign-in's signer, a
	// controller pass, the web's next start. One missing, or that it does
	// not read, fails them all.
	if err != nil {
		c.bad("%v; 'sudo hq-host install --config FILE' puts a correct one in place", err)
		return
	}
	web, err := startedOn(ctx, c.Command)
	if err != nil {
		c.skip("couldn't inspect HQ here, so it wasn't compared with %s", c.HostConfig)
		return
	}
	told, unread := web.settings.told(config, c.AppEnv)
	if unread != nil {
		c.skip("HQ's settings may also come from the 1Password item %q, which only root can read here", config.EnvItem)
	}
	c.admits(told, unread != nil)
	c.provider(ctx, told)
	if web.configured(config) {
		c.ok("HQ is running at %s, with the settings in %s", web.address, c.HostConfig)
	} else {
		c.bad("HQ isn't running with the address and settings in %s (%s); run 'sudo systemctl restart %s'", c.HostConfig, config.Address, hostcore.WebUnit)
	}
	want, held := ClientKeyOf(config, SignWebDir), cmp.Or(web.clientKey, "unstated")
	switch {
	case held == want.mode && (want.dir == "" || web.signer):
		c.ok("HQ's sign-in key is kept as %s says (%s)", c.HostConfig, held)
	default:
		if want.dir != "" && held == want.mode {
			held += ", without the signer's socket"
		}
		c.bad("HQ's sign-in key is kept as %s, but %s says %s; run 'sudo systemctl restart %s'",
			held, c.HostConfig, want.mode, hostcore.WebUnit)
	}
}

// admits: the running HQ answers some network a device can be on, and which,
// since a refused one is told only what its operator runs.
func (c *Checker) admits(told Settings, unread bool) {
	const another = "'sudo hq-host install --network NETWORK' lets in another"
	switch named := told[networksEnv]; {
	case named == "" && unread:
		// Said already.
	case !told.admitsNone(c.OnTailnet):
		c.ok("HQ lets in devices on %s only; %s", cmp.Or(named, "your tailnet"), another)
	default:
		c.bad("HQ only lets in your tailnet, but this server isn't on one, so every other device is refused; 'sudo hq-host install --network NETWORK' lets in the network yours are on, such as 10.0.0.0/24")
	}
}

// signer: caller's signer account is in the TPM's group, owns its key's
// directory alone, and the socket's directory is root's, entered by
// caller's group alone.
func (c *Checker) signer(caller string) {
	account, group := SignerOf(caller), SignGroupOf(caller)
	install := fmt.Sprintf("run 'sudo %s install'", HostProgram)
	uid, groups, err := c.Account(account)
	if err != nil {
		c.bad("couldn't read %s's signer account %s (%v); %s", caller, account, err, install)
		return
	}
	if !slices.Contains(groups, TPMGroup) {
		c.bad("%s is in %s but not %s, so it can't open %s; %s", account, strings.Join(groups, ", "), TPMGroup, TPMDevice, install)
	} else {
		c.ok("%s is in %s", account, strings.Join(groups, ", "))
	}
	keys := filepath.Join(c.SignKeys, caller)
	c.held(keys, uid, -1, 0o700, "open to "+account+" only", install)
	gid, err := c.GroupID(group)
	if err != nil {
		c.bad("couldn't read the group %s (%v); %s", group, err, install)
		return
	}
	c.held(filepath.Join(c.SignSockets, caller), c.RootUID, int64(gid), 0o750, "root's, and open to group "+group+" only", install)
}

// held: path is a directory owner owns, of group where it is not -1, with
// mode exactly; what says so.
func (c *Checker) held(path string, owner uint32, group int64, mode os.FileMode, what, fix string) {
	info, err := os.Lstat(path)
	if err != nil {
		c.bad("couldn't read %s (%v); %s", path, err, fix)
		return
	}
	stat := info.Sys().(*syscall.Stat_t)
	if !info.IsDir() || stat.Uid != owner || (group >= 0 && int64(stat.Gid) != group) || info.Mode().Perm() != mode {
		c.bad("%s is %s, owner %d, group %d, but should be %s (%04o); %s", path, info.Mode(), stat.Uid, stat.Gid, what, mode, fix)
		return
	}
	c.ok("%s is %s (%04o)", path, what, mode)
}

// egress: the Renovate container's egress table, where loaded, is the one
// hq-host renders. Each run loads it before it starts and refuses to start
// without it, so an absent table (a firewall reload flushes it) is waiting for
// the next run, and only a different one is a fault.
func (c *Checker) egress(ctx context.Context) {
	tables, err := c.asRoot(ctx, "nft", "list", "tables").Said()
	if err != nil {
		c.skip("couldn't read Renovate's firewall rules without root; no run starts without them")
		return
	}
	if !slices.Contains(strings.Split(tables, "\n"), "table inet "+EgressTable) {
		c.ok("Renovate's firewall rules aren't loaded; each run loads them before it starts")
		return
	}
	listed, err := c.asRoot(ctx, "nft", "list", "table", "inet", EgressTable).Said()
	switch {
	case err != nil:
		c.bad("couldn't list Renovate's firewall rules (%s)", EgressTable)
	case !sameRules(listed, EgressRules()):
		c.bad("Renovate's firewall rules (%s) aren't the ones HQ made; 'sudo nft list table inet %s' shows them, and the next run replaces them", EgressTable, EgressTable)
	default:
		c.ok("Renovate's firewall rules are the ones HQ made")
	}
}

// rootsAlone: hq-host, which a sudo rule runs as root, is root's, and so is
// every directory above it in the tree, none a link and none writable by
// anyone else.
func (c *Checker) rootsAlone() {
	program := filepath.Join(c.Lib, hostRelative)
	why := "a sudo rule runs " + program + " as root"
	alone := true
	path := c.Lib
	for _, part := range append([]string{""}, strings.Split(hostRelative, "/")...) {
		path = filepath.Join(path, part)
		info, err := os.Lstat(path)
		switch {
		case err != nil:
			c.bad("couldn't read %s; %s", path, why)
		case info.Mode()&os.ModeSymlink != 0:
			c.bad("%s is a symlink; %s", path, why)
		case info.Sys().(*syscall.Stat_t).Uid != c.RootUID:
			c.bad("%s is not owned by root; %s", path, why)
		case info.Mode().Perm()&0o022 != 0:
			c.bad("%s is writable by its group or others; %s", path, why)
		default:
			continue
		}
		alone = false
	}
	if alone {
		c.ok("only root can change %s", program)
	}
}

// room: space for the deploy's pull.
func (c *Checker) room() {
	free, _, err := hostcore.Statfs("/")
	switch {
	case err != nil:
		c.bad("couldn't read the free space on /")
	case free < c.FreeBytes:
		c.bad("only %d MiB free on /; a deploy needs %d MiB", free>>20, c.FreeBytes>>20)
	default:
		c.ok("%d MiB free on /", free>>20)
	}
}

// SystemAccount is name's uid and the names of its groups, from the host's
// account and group databases.
func SystemAccount(name string) (uint32, []string, error) {
	account, err := user.Lookup(name)
	if err != nil {
		return 0, nil, err
	}
	uid, err := strconv.ParseUint(account.Uid, 10, 32)
	if err != nil {
		return 0, nil, err
	}
	gids, err := account.GroupIds()
	if err != nil {
		return 0, nil, err
	}
	names := make([]string, 0, len(gids))
	for _, gid := range gids {
		named, err := user.LookupGroupId(gid)
		if err != nil {
			return 0, nil, err
		}
		names = append(names, named.Name)
	}
	return uint32(uid), names, nil
}

// SystemGroupID is name's gid, from the host's group database.
func SystemGroupID(name string) (uint32, error) {
	group, err := user.LookupGroup(name)
	if err != nil {
		return 0, err
	}
	gid, err := strconv.ParseUint(group.Gid, 10, 32)
	return uint32(gid), err
}
