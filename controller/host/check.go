package host

import (
	"context"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"os/exec"
	"os/user"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"syscall"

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

// Checker is the deploy host's half of a preflight: run there by the
// operator's own account from a build of the release being checked, so what
// is checked is what that release needs. Read-only: it changes nothing, and
// prints verdicts, never file contents, and of sudo's rules only a command
// it fails. Its sudo never prompts.
type Checker struct {
	// Lib is where the tree is installed.
	Lib string
	// RootUID owns every program a sudo rule names, and the directories
	// above it.
	RootUID uint32
	// FreeBytes is the free space a deploy needs on /, as Free reads it.
	FreeBytes uint64
	Free      func(path string) (uint64, error)
	Command   func(ctx context.Context, name string, args ...string) *exec.Cmd
	Out       io.Writer
	// SignKeys and SignSockets hold a directory per signer's caller
	// (SignKeyDir, SignSocketDir). Account is an account's uid and the
	// names of its groups, and GroupID a group's gid, from the host's
	// databases (SystemAccount, SystemGroupID).
	SignKeys, SignSockets string
	Account               func(name string) (uid uint32, groups []string, err error)
	GroupID               func(name string) (uint32, error)
	// HostConfig is host.json, which names what holds the web's key.
	HostConfig string
	// Workerd is where the install puts the events Worker's runtime
	// (WorkerdProgram).
	Workerd string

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
	c.verified(ctx)
	c.signers(ctx)
	c.webKey(ctx)
	c.egress(ctx)
	c.workerd(ctx)
	c.rootsAlone(hostRelative, "a sudo rule runs %s as root")
	c.rootsAlone(edgeRelative, "an edge installs %s as its root receiver")
	c.room()
	switch {
	case c.failed:
		return CheckFailed
	case c.unverified:
		return CheckUnverified
	}
	return CheckReady
}

func (c *Checker) output(ctx context.Context, name string, args ...string) (string, error) {
	out, err := c.Command(ctx, name, args...).Output()
	return strings.TrimSpace(string(out)), err
}

// hostRelative and edgeRelative are HostProgram's and EdgeProgram's paths in
// the tree.
var (
	hostRelative = strings.TrimPrefix(HostProgram, Lib+"/")
	edgeRelative = strings.TrimPrefix(EdgeProgram, Lib+"/")
)

// verified: the host is the release it runs, the tree, the units, the
// runner's sudo rules and nothing else. hq-host verify runs as root, the one
// account that can read every sudo rule. Where sudo asks for a password, the
// evidence is the drift unit's last run, which systemd reports to anyone,
// provided it started after this release was installed: every deploy
// rewrites the tree's .source, and verify compares the two.
func (c *Checker) verified(ctx context.Context) {
	out, err := c.Command(ctx, "sudo", "-n", filepath.Join(c.Lib, "deploy", "bin", "hq-host"), "verify").CombinedOutput()
	if err == nil {
		c.ok("the host is the release it runs, the runner's sudo rules with it")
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
		c.unknown("hq-host verify needs a password here, and when this release was installed cannot be read")
		return
	}
	switch outcome, _ := c.lastRun(ctx, DriftUnit, installed.ModTime().Unix()); outcome {
	case "success":
		c.ok("the host is the release it runs, the runner's sudo rules with it (%s, since this release was installed)", DriftUnit)
	case "failure":
		c.bad("%s failed since this release was installed; 'journalctl -u %s' there says why", DriftUnit, DriftUnit)
	default:
		c.unknown("hq-host verify needs a password here, and %s has not run since this release was installed; run 'sudo systemctl start %s' there", DriftUnit, DriftUnit)
	}
}

// lastRun is how unit's last run ended, when it started after since and has
// finished: "success" as systemd counts it, "failure", "skipped" when its
// condition kept it from running, "missing" when the host has no such unit,
// or "" for no such run; and the status it left (STATUS=), which systemd
// keeps until it next starts.
func (c *Checker) lastRun(ctx context.Context, unit string, since int64) (outcome, said string) {
	shown, err := c.output(ctx, "systemctl", "show", "--timestamp=unix",
		"--property=Id,LoadState,ConditionResult,ActiveState,Result,StatusText,ExecMainStartTimestamp,ExecMainExitTimestamp", "--", unit)
	if err != nil {
		return "", ""
	}
	value := map[string]string{}
	for line := range strings.SplitSeq(shown, "\n") {
		if key, v, ok := strings.Cut(line, "="); ok {
			value[key] = v
		}
	}
	switch {
	case value["LoadState"] == "not-found":
		return "missing", ""
	case value["ConditionResult"] == "no":
		return "skipped", ""
	}
	instant := func(key string) (int64, bool) {
		seconds, err := strconv.ParseInt(strings.TrimPrefix(value[key], "@"), 10, 64)
		return seconds, err == nil
	}
	started, ok := instant("ExecMainStartTimestamp")
	exited, done := instant("ExecMainExitTimestamp")
	if !ok || !done || started <= since || exited < started || value["ActiveState"] == "activating" {
		return "", ""
	}
	if value["Result"] == "success" {
		return "success", value["StatusText"]
	}
	return "failure", value["StatusText"]
}

// signers: each caller's signer account, its key's directory and its
// socket's directory are as the release's install made them, and its probe
// has run since and says what holds its key, or why not and the command that
// fixes it. A provision or renew changes the key's directory, which starts
// the probe again (SignProbePathUnit). A host whose release predates the
// probe gets all of it with this deploy.
func (c *Checker) signers(ctx context.Context) {
	installed, err := os.Stat(filepath.Join(c.Lib, ".source"))
	if err != nil {
		return
	}
	for _, caller := range SignCallers {
		unit := SignProbeOf(caller)
		outcome, said := c.lastRun(ctx, unit, installed.ModTime().Unix())
		if outcome == "missing" {
			c.skip("%s is not installed yet; this release installs it, and %s's signer with it", unit, caller)
			continue
		}
		c.signer(caller)
		switch {
		case outcome == "success" && said != "":
			c.ok("%s: %s", unit, said)
		case outcome == "success":
		case outcome == "failure" && said != "":
			c.bad("%s: %s", unit, said)
		case outcome == "failure":
			c.bad("%s failed before it could say why; 'journalctl -u %s' there says how it ended", unit, unit)
		default:
			c.bad("%s has not run since this release was installed; run 'sudo systemctl start %s' there, then 'journalctl -u %s' says how it ended", unit, unit, unit)
		}
	}
}

// webKeyShown is the running web's key holder (ClientKeyEnv=...) and
// "mounted" when the signer's socket directory is, as docker inspect prints
// them: the one variable of its environment, so nothing else of it is read.
const webKeyShown = `{{range .Config.Env}}{{if eq (index (split . "=") 0) "` + ClientKeyEnv + `"}}{{.}}{{end}}{{end}} ` +
	`{{range .Mounts}}{{if eq .Destination "` + SignSocketTarget + `"}}mounted{{end}}{{end}}`

// webKey: the running web holds its sign-in key as host.json names it now.
// hq-host run-web decides it once, as the web starts (ClientKeyOf), so a
// signer named or removed after the start is taken up only by a restart.
func (c *Checker) webKey(ctx context.Context) {
	config, err := LoadConfig(c.HostConfig)
	if errors.Is(err, fs.ErrPermission) {
		c.skip("%v, so the running web's key holder is not compared with it", err)
		return
	}
	// Every reader of it is this release's hq-host: each sign-in's signer, a
	// controller pass, the web's next start. One it does not read fails them all.
	if err != nil {
		c.bad("%v; 'sudo hq-host install --config FILE' installs one this release reads", err)
		return
	}
	shown, err := c.output(ctx, "docker", "inspect", "--format", webKeyShown, hostcore.Container)
	if err != nil {
		c.skip("the running web cannot be inspected here, so its key holder is not compared with %s's", c.HostConfig)
		return
	}
	held, mounted := "", false
	for field := range strings.FieldsSeq(shown) {
		if mode, ok := strings.CutPrefix(field, ClientKeyEnv+"="); ok {
			held = mode
		}
		mounted = mounted || field == "mounted"
	}
	want := ClientKeyOf(config, SignWebDir)
	switch {
	case held == "":
		c.skip("the running web is told no key holder: its release predates the choice, and a deploy of this one starts one that is")
	case held == want.mode && (want.dir == "" || mounted):
		c.ok("the running web holds its sign-in key as %s names (%s)", c.HostConfig, held)
	default:
		if want.dir != "" && held == want.mode {
			held += ", without the signer's socket"
		}
		c.bad("the running web holds its sign-in key as %s, and %s names %s; 'sudo systemctl restart %s' there starts it so",
			held, c.HostConfig, want.mode, hostcore.WebUnit)
	}
}

// signer: caller's signer account is in the TPM's group, owns its key's
// directory alone, and the socket's directory is root's, entered by
// caller's group alone.
func (c *Checker) signer(caller string) {
	account, group := SignerOf(caller), SignGroupOf(caller)
	install := fmt.Sprintf("'sudo %s install' makes it", HostProgram)
	uid, groups, err := c.Account(account)
	if err != nil {
		c.bad("%s's signer account %s cannot be read (%v); %s", caller, account, err, install)
		return
	}
	if !slices.Contains(groups, TPMGroup) {
		c.bad("%s is in %s and not %s, so it cannot open %s; %s", account, strings.Join(groups, ", "), TPMGroup, TPMDevice, install)
	} else {
		c.ok("%s is in %s", account, strings.Join(groups, ", "))
	}
	keys := filepath.Join(c.SignKeys, caller)
	c.held(keys, uid, -1, 0o700, account+"'s alone", install)
	c.reached(keys, account, uid, groups)
	gid, err := c.GroupID(group)
	if err != nil {
		c.bad("the group %s cannot be read (%v); %s", group, err, install)
		return
	}
	c.held(filepath.Join(c.SignSockets, caller), c.RootUID, int64(gid), 0o750, "root's, entered by "+group+" alone", install)
}

// reached: account (uid, in groups) may enter each directory above path, as
// the kernel decides it from each one's owner, group and mode, read here
// without becoming the account. The first that shuts it out fails.
func (c *Checker) reached(path, account string, uid uint32, groups []string) {
	var gids []uint32
	for _, name := range groups {
		if gid, err := c.GroupID(name); err == nil {
			gids = append(gids, gid)
		}
	}
	var above []string
	for dir := filepath.Dir(path); ; dir = filepath.Dir(dir) {
		above = append(above, dir)
		if dir == filepath.Dir(dir) {
			break
		}
	}
	for _, dir := range slices.Backward(above) {
		info, err := os.Stat(dir)
		if err != nil {
			return
		}
		stat := info.Sys().(*syscall.Stat_t)
		search := os.FileMode(0o001)
		switch {
		case uid == 0:
			continue
		case stat.Uid == uid:
			search = 0o100
		case slices.Contains(gids, stat.Gid):
			search = 0o010
		}
		if info.Mode().Perm()&search == 0 {
			c.bad("%s cannot enter %s (%s, owner %d, group %d), above its key's directory; 'sudo %s install' opens it",
				account, dir, info.Mode(), stat.Uid, stat.Gid, HostProgram)
			return
		}
	}
}

// held: path is a directory owner owns, of group where it is not -1, with
// mode exactly; what says so.
func (c *Checker) held(path string, owner uint32, group int64, mode os.FileMode, what, fix string) {
	info, err := os.Lstat(path)
	if err != nil {
		c.bad("%s cannot be read (%v); %s", path, err, fix)
		return
	}
	stat := info.Sys().(*syscall.Stat_t)
	if !info.IsDir() || stat.Uid != owner || (group >= 0 && int64(stat.Gid) != group) || info.Mode().Perm() != mode {
		c.bad("%s is %s, owner %d, group %d, and not %s (%04o); %s", path, info.Mode(), stat.Uid, stat.Gid, what, mode, fix)
		return
	}
	c.ok("%s is %s (%04o)", path, what, mode)
}

// egress: the Renovate container's egress table, where loaded, is the one
// hq-host renders. Each run loads it before it starts and refuses to start
// without it, so an absent table (a firewall reload flushes it) is waiting for
// the next run, and only a different one is a fault.
func (c *Checker) egress(ctx context.Context) {
	tables, err := c.output(ctx, "sudo", "-n", "nft", "list", "tables")
	if err != nil {
		c.skip("the Renovate egress table cannot be read without root here; each run refuses to start without it")
		return
	}
	if !slices.Contains(strings.Split(tables, "\n"), "table inet "+EgressTable) {
		c.ok("the Renovate egress table is not loaded; each run loads it before it starts")
		return
	}
	listed, err := c.output(ctx, "sudo", "-n", "nft", "list", "table", "inet", EgressTable)
	switch {
	case err != nil:
		c.bad("the Renovate egress table %s cannot be listed", EgressTable)
	case !sameRules(listed, EgressRules()):
		c.bad("the Renovate egress table %s is not the one hq-host renders; 'sudo nft list table inet %s' there shows it, and the next run replaces it", EgressTable, EgressTable)
	default:
		c.ok("the Renovate egress table is the one hq-host renders")
	}
}

// rootsAlone: a program that runs as root is root's, and so is every
// directory above it in the tree, none a link and none writable by anyone
// else. runs says where it runs as root, with the program's path for %s.
func (c *Checker) rootsAlone(relative, runs string) {
	program := filepath.Join(c.Lib, relative)
	why := fmt.Sprintf(runs, program)
	alone := true
	path := c.Lib
	for _, part := range append([]string{""}, strings.Split(relative, "/")...) {
		path = filepath.Join(path, part)
		info, err := os.Lstat(path)
		switch {
		case err != nil:
			c.bad("%s cannot be read; %s", path, why)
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
		c.ok("%s is root's alone", program)
	}
}

// room: space for the deploy's pull.
func (c *Checker) room() {
	free, err := c.Free("/")
	switch {
	case err != nil:
		c.bad("the free space on / cannot be read")
	case free < c.FreeBytes:
		c.bad("%d MiB free on /; the deploy needs %d MiB", free>>20, c.FreeBytes>>20)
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

// workerd: the events Worker's runtime is the release this one pins, and the
// program the install verified. Another release is what this release's
// install replaces, so it decides nothing; a program that is not the one the
// install put there is a fault.
func (c *Checker) workerd(ctx context.Context) {
	reports, err := c.output(ctx, c.Workerd, "--version")
	if err != nil || reports != WorkerdReports {
		c.skip("%s is not workerd %s; this release's install puts it there", c.Workerd, WorkerdVersion)
		return
	}
	installed, err := readWorkerdInstalled(c.Workerd)
	digest, digestErr := fileDigest(c.Workerd)
	switch {
	case err != nil || digestErr != nil:
		c.bad("%s has no record of the package it came from; 'sudo hq-host install' puts the pinned one there", c.Workerd)
	case installed.Integrity != WorkerdIntegrity:
		c.skip("%s came from another package than this release pins; this release's install replaces it", c.Workerd)
	case digest != installed.SHA256:
		c.bad("%s is not the program the install verified (sha256 %s); 'sudo hq-host install' puts the pinned one there", c.Workerd, digest)
	default:
		c.ok("%s is workerd %s, sha256 %s, from the package the Worker's lock pins", c.Workerd, WorkerdVersion, digest)
	}
}
