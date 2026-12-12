package host

import (
	"context"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"syscall"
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
	c.signProbe(ctx)
	c.egress(ctx)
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
	switch c.lastRun(ctx, DriftUnit, installed.ModTime().Unix()) {
	case "success":
		c.ok("the host is the release it runs, the runner's sudo rules with it (%s, since this release was installed)", DriftUnit)
	case "failure":
		c.bad("%s failed since this release was installed; 'journalctl -u %s' there says why", DriftUnit, DriftUnit)
	default:
		c.unknown("hq-host verify needs a password here, and %s has not run since this release was installed; run 'sudo systemctl start %s' there", DriftUnit, DriftUnit)
	}
}

// lastRun is how unit's last run ended, when it started after since and has
// finished: "success", "failure", "skipped" when its condition kept it from
// running, "missing" when the host has no such unit, or "" for no such run.
func (c *Checker) lastRun(ctx context.Context, unit string, since int64) string {
	shown, err := c.output(ctx, "systemctl", "show", "--timestamp=unix",
		"--property=Id,LoadState,ConditionResult,ActiveState,Result,ExecMainStatus,ExecMainStartTimestamp,ExecMainExitTimestamp", "--", unit)
	if err != nil {
		return ""
	}
	value := map[string]string{}
	for line := range strings.SplitSeq(shown, "\n") {
		if key, v, ok := strings.Cut(line, "="); ok {
			value[key] = v
		}
	}
	switch {
	case value["LoadState"] == "not-found":
		return "missing"
	case value["ConditionResult"] == "no":
		return "skipped"
	}
	instant := func(key string) (int64, bool) {
		seconds, err := strconv.ParseInt(strings.TrimPrefix(value[key], "@"), 10, 64)
		return seconds, err == nil
	}
	started, ok := instant("ExecMainStartTimestamp")
	exited, done := instant("ExecMainExitTimestamp")
	if !ok || !done || started <= since || exited < started || value["ActiveState"] == "activating" {
		return ""
	}
	if value["Result"] == "success" && value["ExecMainStatus"] == "0" {
		return "success"
	}
	return "failure"
}

// signProbe: where the host has a TPM, each caller's sign probe run since
// this release was installed proved the TPM signs and loads that caller's
// key, where provisioned. systemd reports it to anyone, and it runs at boot
// and on each install, so no such run is a fault too. A host with no TPM
// keeps its keys in files and is told nothing, and one whose release
// predates the probe gets it with this deploy.
func (c *Checker) signProbe(ctx context.Context) {
	installed, err := os.Stat(filepath.Join(c.Lib, ".source"))
	if err != nil {
		return
	}
	for _, caller := range SignCallers {
		unit := SignProbeOf(caller)
		switch c.lastRun(ctx, unit, installed.ModTime().Unix()) {
		case "success":
			c.ok("the TPM signs and loads HQ's %s key, where provisioned (%s, since this release was installed)", caller, unit)
		case "failure":
			c.bad("%s failed since this release was installed; 'journalctl -u %s' there names the step, and 'sudo %s sign --renew %s' replaces a key the TPM no longer loads", unit, unit, HostProgram, caller)
		case "skipped":
		case "missing":
			c.skip("%s is not installed yet; this release installs it", unit)
		default:
			c.bad("%s has not run since this release was installed; run 'sudo systemctl start %s' there, then 'journalctl -u %s' says how it ended", unit, unit, unit)
		}
	}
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
