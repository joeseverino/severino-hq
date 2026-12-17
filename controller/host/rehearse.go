package host

import (
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"github.com/joeseverino/severino-hq/controller/internal/clock"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"io"
	"io/fs"
	"maps"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/joeseverino/severino-hq/controller/internal/atomicfile"
	"github.com/joeseverino/severino-hq/controller/runtime"
	"github.com/joeseverino/severino-hq/controller/secrets/project"
)

// Rehearsal is where a release rehearses itself before anything live is
// held, synced or restarted: the image's release phase migrates a copy of production's
// database and its web process boots on it, both as the web unit runs them
// (Web, with a Copy), and the image's controller plans on copies of the host's
// connections, identities and certificate state. Each program a unit runs
// from the image's tree starts once in the sandbox the image gives that unit,
// as a dry run (hostcore.DryRun), after the release made the accounts and
// directories its units name (preinstall), which only add to the host.
//
// Its security properties:
//   - It runs inside `hq-host release`, so as root only through the runner's
//     one deploy rule, after the deployment was approved, and only on the
//     digest Deploy verified with cosign and pulled: every container is run
//     with --pull never, so nothing else can be fetched in its place.
//   - The database copy, the secret copies and the doorbell live in a
//     root-only scratch directory on /run and in volumes of the rehearsal's
//     own, all removed however it ends, and cleared first in case a killed
//     rehearsal left them. The release's tree is staged beside it, root's
//     and readable by every account as the installed tree is, since it holds
//     only what the image ships.
//   - The release phase and the web process have no network, no
//     capabilities and no new privileges.
//     It reads the live application environment, and the copy is written as
//     HQ's account, so nothing it makes beside the live database is root's.
//   - The controller runs in plan mode, which reads providers and writes to
//     none, and reaches only the rehearsal's own bridge, never live HQ's.
//   - It never renders secrets: the renderer restarts the live web unit. A
//     dry run reads the host and writes nothing, under the unit's own
//     sandbox, as a transient unit of a name no shipped drop-in reaches, so
//     the live tree's drop-ins do not widen it.
//   - It is lent no sealing key (SealDir), and its web no public key, so
//     nothing in it seals a secret or opens one.
//   - Only the verdict line reaches the public log; each step's output is
//     the private host log's rehearsal.log. The record HQ reads holds the
//     line's words, page paths and costs, never a step's output.
type Rehearsal struct {
	// SecretDir is the renderer's tmpfs (SecretDir on a host), and ACME the
	// controller's certificate state (ACMEDir).
	SecretDir, ACME string
	// LookPath finds a host program to lend the controller, as a pass has.
	LookPath func(name string) (string, error)
	// Poll is how often the web process is asked whether it is ready, Ready
	// how long it has to answer (RehearsalReady on a host), and Migrate how
	// long the release phase has (ReleaseBound on a host).
	Poll, Ready, Migrate time.Duration
}

const (
	// The rehearsal's containers and volumes have fixed names, so one a
	// killed rehearsal left is removed by the next.
	rehearsalName   = "severino-hq-rehearsal"
	rehearsalCopy   = rehearsalName + "-copy"
	rehearsalPlan   = rehearsalName + "-plan"
	rehearsalData   = rehearsalName + "-data"
	rehearsalBridge = rehearsalName + "-bridge"
	// RehearsalReady bounds the wait for the web process to answer ready:
	// twice what the live start is given, since the copy boots beside it.
	RehearsalReady = 2 * HealthStartPeriod
	// rehearsalBound bounds the whole rehearsal, the controller's plan in it;
	// the Deploy job's timeout allows for it.
	rehearsalBound    = 10 * time.Minute
	rehearsalReadyURL = "http://127.0.0.1:8000/health/ready/"
	// rehearsalPagesBound bounds the walk of every page, inside the
	// rehearsal's own bound.
	rehearsalPagesBound = 3 * time.Minute
	// rehearsalStoredBound bounds the load of every stored value.
	rehearsalStoredBound = 2 * time.Minute
	// rehearsalCgroup is the web container's own cgroup, as it sees it: the
	// daemon runs each container in a private cgroup namespace
	// (default-cgroupns-mode), so its /sys/fs/cgroup is its cgroup v2
	// directory (the kernel's Documentation/admin-guide/cgroup-v2.rst).
	rehearsalCgroup = "/sys/fs/cgroup/"
)

// The checks the rehearsal runs in the web process, as python one-liners.
const (
	backupScript = `import sqlite3
source = sqlite3.connect("file:/src/` + Database + `?mode=ro", uri=True)
copy = sqlite3.connect("/data/` + Database + `")
source.backup(copy)
copy.close()
source.close()`
	socketScript = `import os, stat, sys
info = os.stat("` + BridgeSocket + `")
sys.exit(0 if stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid() else 1)`
	integrityScript = `import sqlite3
print(sqlite3.connect("file:/data/` + Database + `?mode=ro", uri=True).execute("pragma integrity_check").fetchone()[0])`
)

// verdict is each check the rehearsal ran, in the order it ran them.
type verdict []runtime.HostRehearsalRehearsedCheck

// says keeps what the check name found, and whether that lets the release through.
func (v *verdict) says(name runtime.HostRehearsalRehearsedCheckName, outcome string, held bool) bool {
	*v = append(*v, runtime.HostRehearsalRehearsedCheck{Name: name, Outcome: outcome, Held: held})
	return held
}

// ok keeps what the check name found, which lets the release through as "ok" alone.
func (v *verdict) ok(name runtime.HostRehearsalRehearsedCheckName, outcome string) bool {
	return v.says(name, outcome, outcome == "ok")
}

// result is pass when every check it ran held. A check that fails ends the
// checks that depend on it, so one not run never passes a release.
func (v verdict) result() runtime.HostRehearsalRecordResult {
	for _, check := range v {
		if !check.Held {
			return runtime.Fail
		}
	}
	return runtime.Pass
}

// rehearse refuses image, whose tree is staged at tree, unless it passes its
// rehearsal.
func (d *Deployer) rehearse(ctx context.Context, image, tree string) error {
	data := volumeAt("/data")
	mountpoint, err := d.mountpoint(ctx, data)
	if err != nil {
		return err
	}
	// The copy, and room for its migrations to rewrite it, above the floor
	// the deploy keeps.
	size := fileSize(filepath.Join(mountpoint, Database)) + fileSize(filepath.Join(mountpoint, Database+"-wal"))
	if free, err := d.Free(d.FreeOn); err == nil && free < d.FreeBytes+2*size {
		return fmt.Errorf("a rehearsal needs %d MiB free for its copy of the database; %d MiB are",
			(d.FreeBytes+2*size)>>20, free>>20)
	}
	if err := os.MkdirAll(d.LogDir, 0o700); err != nil {
		return err
	}
	log, err := atomicfile.Create(filepath.Join(d.LogDir, "rehearsal.log"), 0o600)
	if err != nil {
		return err
	}
	defer log.Discard()
	fmt.Fprintln(d.Out, "Rehearsing the release on a copy of production's data.")
	r := &rehearsing{Deployer: d, image: image, tree: tree, data: data.Name, log: log,
		scratch: filepath.Join(d.Runtime, rehearsalName)}
	r.record = WalkedPages{Revision: r.revision(ctx), Image: image, Result: runtime.Running}
	r.keep()
	r.record.Checks = r.run(ctx)
	r.record.Result = r.record.Checks.result()
	r.keep()
	_ = log.Replace()
	fmt.Fprintln(d.Out, "Rehearsal: "+r.record.line())
	for _, name := range r.unset {
		fmt.Fprintf(d.Out, "%s is unset on the application environment. Set it (rehearsal.log names the vault and item): %s, then on this host: sudo systemctl start %s. Then deploy again.\n",
			name, supplying(name, "<vault>", "<env_item>"), SecretsUnit)
	}
	if r.record.Result != runtime.Pass {
		fmt.Fprintln(d.Out, "The rehearsal failed; inspect the private host log. Nothing live was held, synced or restarted.")
		return fmt.Errorf("refusing to deploy %s: it failed its rehearsal on a copy of production's data", image)
	}
	return nil
}

// RehearseUnits is what a release does on the host of the release before
// ahead of its rehearsal's other checks, run alone: the release's accounts
// and directories made (preinstall), then each program a unit of image runs
// from its tree started once in that unit's sandbox (sandboxes). CI's upgrade
// scenario runs it there (deploy/ansible/molecule).
func (d *Deployer) RehearseUnits(ctx context.Context, image string) error {
	tree, err := d.stageTree(ctx, image)
	if err != nil {
		return err
	}
	defer os.RemoveAll(tree)
	if err := d.preinstall(ctx, tree); err != nil {
		return err
	}
	r := &rehearsing{Deployer: d, image: image, tree: tree, log: d.Out}
	if outcome := r.sandboxes(ctx); outcome != "ok" {
		return fmt.Errorf("refusing %s: sandbox=%s", image, outcome)
	}
	fmt.Fprintln(d.Out, "sandbox=ok")
	return nil
}

type rehearsing struct {
	*Deployer
	// tree is the release's tree, staged (stageTree).
	image, tree, data, scratch string
	log                        io.Writer
	// own is the run every container of the rehearsal is labeled with.
	own ownRun
	// ready is how long the web container took from its start to answer
	// ready; zero where that was not read.
	ready time.Duration
	// unset is each variable the release requires that the live application
	// environment does not set.
	unset []string
	// record is what it keeps for the controller to read.
	record WalkedPages
}

func (r *rehearsing) run(ctx context.Context) (said verdict) {
	ctx, cancel := context.WithTimeout(ctx, rehearsalBound)
	defer cancel()
	r.own = r.beginRun()
	defer r.own.end()
	r.clear()
	defer r.clear()
	before := r.liveMarks(ctx)
	defer func() {
		if after := r.liveMarks(context.WithoutCancel(ctx)); after == before {
			said.says(runtime.Live, "untouched", true)
		} else {
			fmt.Fprintf(r.log, "The live web restarted: %s -> %s\n", before, after)
			said.says(runtime.Live, "restarted", false)
		}
	}()

	said.ok(runtime.Sandbox, r.sandboxes(ctx))
	said.ok(runtime.Env, r.environment())
	if !said.ok(runtime.Copy, r.copyDatabase(ctx)) {
		return said
	}
	// As live: the release phase migrates the copy before a web starts on it.
	// Its outcome is the phase's state and its whole seconds ("ok,12").
	state, took := releasePhase(ctx, r.docker, r.web(), r.Rehearsal.Migrate, r.Rehearsal.Poll, r.log)
	if !said.says(runtime.Migrate, state+","+strconv.Itoa(int(took.Round(time.Second).Seconds())), state == "ok") {
		return said
	}
	if !said.ok(runtime.Ready, r.startWeb(ctx)) {
		return said
	}

	socket := "missing"
	if _, err := r.exec(ctx, "docker", "exec", rehearsalName, "python", "-c", socketScript); err == nil {
		socket = "ok"
	}
	said.ok(runtime.Socket, socket)
	integrity := "damaged"
	if answer, err := r.exec(ctx, "docker", "exec", rehearsalName, "python", "-c", integrityScript); err == nil && strings.TrimSpace(answer) == "ok" {
		integrity = "ok"
	}
	said.ok(runtime.Integrity, integrity)
	said.ok(runtime.Stored, r.stored(ctx))
	jobs := "ok"
	for _, name := range []string{"audit.prune", "sessions.clear"} {
		if _, err := r.exec(ctx, "docker", "exec", rehearsalName, "hq-controller", "job", name); err != nil {
			jobs = "failed"
		}
	}
	// A job HQ does not declare is refused, not run.
	if _, err := r.exec(ctx, "docker", "exec", rehearsalName, "hq-controller", "job", "no.such.job"); err == nil {
		jobs = "failed"
	}
	said.ok(runtime.Jobs, jobs)
	memory := "killed"
	if killed, err := r.exec(ctx, "docker", "inspect", "--format", "{{.State.OOMKilled}}", rehearsalName); err == nil && strings.TrimSpace(killed) == "false" {
		memory = "ok"
	}
	said.ok(runtime.Memory, memory)
	said.ok(runtime.Plan, r.plan(ctx))
	// Last, so a second process in the web container's memory cannot trip
	// the memory check or starve the bridge the plan asks. A walk that could
	// not run says nothing of the release.
	pages := r.pages(ctx, r.cgroupBytes(ctx, "memory.current"))
	said.says(runtime.Pages, pages, pages == "ok" || pages == "unread")
	return said
}

// revision is the commit the image is built for, as its OCI label names it;
// "" where unread.
func (r *rehearsing) revision(ctx context.Context) string {
	label, _ := r.exec(ctx, "docker", "inspect", "--format",
		`{{index .Config.Labels "org.opencontainers.image.revision"}}`, r.image)
	return strings.TrimSpace(label)
}

// keep writes the record to RehearsalPagesPath for the controller to read. A
// record it cannot write is removed, so no pass reads an earlier one, or this
// one as still under way, in its place.
func (r *rehearsing) keep() {
	kept := r.RehearsalPagesPath()
	data, err := json.Marshal(r.record)
	if err == nil {
		err = os.MkdirAll(r.State, 0o755)
	}
	if err == nil {
		err = atomicfile.WriteFile(kept, append(data, '\n'), 0o600)
	}
	if err != nil {
		fmt.Fprintln(r.log, err)
		if err := os.Remove(kept); err != nil && !errors.Is(err, fs.ErrNotExist) {
			fmt.Fprintln(r.log, err)
		}
	}
}

// WalkedPages is root's record of the last rehearsal: the release's
// revision and image, how the rehearsal stands and each check it ran, and
// what the walk `manage.py page_costs` prints
// (hq.platform.core.page_costs.walk): the extensions its image composed, and
// each page's costs by its address, or why it read none, beside what the
// rehearsal measured of the web container around the walk.
type WalkedPages struct {
	Revision   string                            `json:"revision"`
	Image      string                            `json:"image"`
	Result     runtime.HostRehearsalRecordResult `json:"result"`
	Checks     verdict                           `json:"checks,omitempty"`
	Unread     string                            `json:"unread,omitempty"`
	Extensions []ComposedExtension               `json:"extensions,omitempty"`
	Pages      map[string]PageCost               `json:"pages"`
	// Bytes the web container's cgroup held before the walk (memory.current)
	// and at most since it started, the walk included (memory.peak); zero
	// where unread.
	MemoryBefore int64 `json:"memory_before,omitempty"`
	MemoryPeak   int64 `json:"memory_peak,omitempty"`
	// ReadyMS is the milliseconds from the web container's start to its
	// first ready answer; zero where unread.
	ReadyMS int64 `json:"ready_ms,omitempty"`
}

// line is the Deploy job's verdict: the record's result and each check's
// outcome, by the names the record gives them.
func (w WalkedPages) line() string {
	said := []string{"result=" + string(w.Result)}
	for _, check := range w.Checks {
		said = append(said, string(check.Name)+"="+check.Outcome)
	}
	return strings.Join(said, " ")
}

// ComposedExtension is an extension the rehearsed image composed.
type ComposedExtension struct {
	ID      string `json:"id"`
	Version string `json:"version"`
}

// PageCost is what one page cost to draw.
type PageCost struct {
	Status          int `json:"status"`
	Queries         int `json:"queries"`
	RepeatedQueries int `json:"repeated_queries"`
	Rows            int `json:"rows"`
	HTMLBytes       int `json:"html_bytes"`
	RowHTMLBytes    int `json:"row_html_bytes"`
}

// pages walks every page the release lists, in its web process on the copy,
// and adds the walk to the record, with memoryBefore, the peak after the walk
// and the time to ready. It is "ok" when every page answers 200 or a
// redirect, "<n>-failed" when n answer anything else, and "unread" when the
// walk read nothing. Page names go only to the private log and the root-only
// record.
func (r *rehearsing) pages(ctx context.Context, memoryBefore int64) string {
	args := []string{"exec", rehearsalName, "timeout", strconv.Itoa(int(rehearsalPagesBound.Seconds())),
		"python", "manage.py", "page_costs"}
	fmt.Fprintf(r.log, "$ docker %s\n", strings.Join(args, " "))
	walk := r.Command(ctx, "docker", args...)
	var out strings.Builder
	walk.Stdout, walk.Stderr = &out, r.log
	if err := walk.Run(); err != nil {
		fmt.Fprintf(r.log, "(%v)\n", err)
		return "unread"
	}
	lines := strings.Split(strings.TrimSpace(out.String()), "\n")
	document := lines[len(lines)-1]
	var walked WalkedPages
	if err := json.Unmarshal([]byte(document), &walked); err != nil || walked.Pages == nil {
		fmt.Fprintf(r.log, "The walk printed no document: %q\n", document)
		return "unread"
	}
	r.record.Unread, r.record.Extensions, r.record.Pages = walked.Unread, walked.Extensions, walked.Pages
	r.record.MemoryBefore, r.record.MemoryPeak = memoryBefore, r.cgroupBytes(ctx, "memory.peak")
	r.record.ReadyMS = r.ready.Milliseconds()
	if walked.Unread != "" {
		fmt.Fprintf(r.log, "The walk read no page: %s\n", walked.Unread)
		return "unread"
	}
	failed := 0
	for _, page := range slices.Sorted(maps.Keys(walked.Pages)) {
		if status := walked.Pages[page].Status; status != 200 && status/100 != 3 {
			failed++
			fmt.Fprintf(r.log, "%s answered %d\n", page, status)
		}
	}
	if failed > 0 {
		return strconv.Itoa(failed) + "-failed"
	}
	return "ok"
}

// stored loads every stored value the copy holds, as its migrations left
// it, through the shape its column declares (`manage.py stored_json`). It is
// "ok" when every one loads, "<n>-refused" when n are refused, and "failed"
// when the check could not say. Each refusal's table, row, field and the
// shape's errors, never the value, go only to the private log.
func (r *rehearsing) stored(ctx context.Context) string {
	out, err := r.exec(ctx, "docker", "exec", rehearsalName, "timeout", strconv.Itoa(int(rehearsalStoredBound.Seconds())),
		"python", "manage.py", "stored_json")
	if err == nil {
		return "ok"
	}
	refused := 0
	for line := range strings.SplitSeq(out, "\n") {
		if strings.HasPrefix(line, "refused ") {
			refused++
		}
	}
	if refused == 0 {
		return "failed"
	}
	return strconv.Itoa(refused) + "-refused"
}

// cgroupBytes is one of the web container's cgroup memory files, read
// inside it, in bytes; zero where it cannot be read.
func (r *rehearsing) cgroupBytes(ctx context.Context, file string) int64 {
	out, err := r.exec(ctx, "docker", "exec", rehearsalName, "cat", rehearsalCgroup+file)
	if err != nil {
		return 0
	}
	bytes, err := strconv.ParseInt(strings.TrimSpace(out), 10, 64)
	if err != nil || bytes < 0 {
		return 0
	}
	return bytes
}

// sandboxes starts each program a shipped service runs from the image's tree
// once, as a dry run, in the sandbox the image's units and drop-ins give that
// service (sandboxed), and waits for it to end. It is "ok" when every one
// exits 0, else "refused-" and the first service whose dry run failed.
func (r *rehearsing) sandboxes(ctx context.Context) string {
	units := filepath.Join(r.tree, "deploy", "systemd")
	services, err := sandboxed(units)
	if err != nil {
		fmt.Fprintln(r.log, err)
		return "unread"
	}
	for _, service := range services {
		args := append([]string{"--wait", "--pipe", "--collect", "--service-type=exec",
			"--unit=" + dryRunUnit(service.name), "--property=RuntimeMaxSec=1min"}, service.properties...)
		// After the unit's own, so the dry run yields to the live app whatever it sets.
		for _, setting := range background {
			args = append(args, "--property="+setting)
		}
		args = append(args, "--", filepath.Join(r.tree, "deploy", "bin", service.program), hostcore.DryRun)
		if _, err := r.exec(ctx, "systemd-run", args...); err != nil {
			return "refused-" + strings.TrimSuffix(service.name, ".service")
		}
	}
	return "ok"
}

// sandboxedService is one service as its sandbox runs it: its name, the
// program of the tree it runs, and its sandbox as systemd-run's properties.
type sandboxedService struct {
	name, program string
	properties    []string
}

// sandboxed is each service under units that runs a program of the tree: a
// template once for each instance the units want, as that instance, and once
// as itself when they want none.
func sandboxed(units string) ([]sandboxedService, error) {
	shipped, err := Shipped(units)
	if err != nil {
		return nil, err
	}
	wanted, err := instancesNamed(units, shipped, "Wants")
	if err != nil {
		return nil, err
	}
	var services []sandboxedService
	for _, unit := range shipped {
		if strings.Contains(unit, "/") || !strings.HasSuffix(unit, ".service") {
			continue
		}
		assignments, err := sectionAssignments(filepath.Join(units, unit), "[Service]")
		if err != nil {
			return nil, err
		}
		program := ""
		for _, assignment := range assignments {
			if line, ok := strings.CutPrefix(assignment, "ExecStart="); ok && unitProgram(line) != "" {
				program = unitProgram(line)
			}
		}
		if program == "" {
			continue
		}
		for _, name := range instancesOf(unit, wanted) {
			properties, err := sandboxProperties(units, unit, shipped, instanceOf(name))
			if err != nil {
				return nil, err
			}
			services = append(services, sandboxedService{name, program, properties})
		}
	}
	return services, nil
}

// instancesOf is each instance of the template unit in wanted, or unit
// itself where it is no template or none is wanted.
func instancesOf(unit string, wanted []string) []string {
	var named []string
	for _, name := range wanted {
		if template(name) == unit {
			named = append(named, name)
		}
	}
	if len(named) == 0 {
		return []string{unit}
	}
	return named
}

// instanceOf is the instance name starts ("web" of a@web.service), "" for a
// unit that is no instance.
func instanceOf(name string) string {
	_, argument, _ := strings.Cut(name, "@")
	instance, _, _ := strings.Cut(argument, ".")
	return instance
}

// environment is "ok" when the live application environment sets every
// variable the release cannot run without, as its own tree's registry
// declares them (hq/config/settings.py REQUIRED_APP_VARIABLES), "unset-" and
// each it lacks, "unread", or "host-config" for a host.json this release
// does not read (a field it no longer knows), which each of its readers would
// fail on from the setup on. So a release that needs a variable nobody set
// is refused with the command that sets it, before a web of it would not
// start. The command, with the host's vault and item, goes to the private
// log alone.
func (r *rehearsing) environment() string {
	config, err := LoadConfig(r.HostConfig)
	if err != nil {
		fmt.Fprintln(r.log, err)
		return "host-config"
	}
	registry, err := os.ReadFile(filepath.Join(r.tree, filepath.FromSlash(project.RegistryFile)))
	if err != nil {
		fmt.Fprintln(r.log, err)
		return "unread"
	}
	declared, err := project.ParseRegistry(registry)
	if err != nil {
		fmt.Fprintln(r.log, err)
		return "unread"
	}
	rendered, err := os.ReadFile(filepath.Join(r.Rehearsal.SecretDir, "web", hostcore.AppEnvName))
	if err != nil {
		fmt.Fprintln(r.log, err)
		return "unread"
	}
	set, err := project.Rendered(rendered)
	if err != nil {
		fmt.Fprintln(r.log, err)
		return "unread"
	}
	if r.unset = project.Unset(declared.RequiredAppVariables, set); len(r.unset) == 0 {
		return "ok"
	}
	vault, item := cmp.Or(config.Vault, "<vault>"), cmp.Or(config.EnvItem, "<env_item>")
	for _, name := range r.unset {
		fmt.Fprintf(r.log, "%s is not set: %s\n", name, supplying(name, vault, item))
	}
	return "unset-" + strings.Join(r.unset, ",")
}

// supplying is the 1Password command that sets name on the application
// environment item, for its value to be typed in: the renderer turns each of
// the item's UPPER_SNAKE fields into a variable.
func supplying(name, vault, item string) string {
	return "op item edit --vault " + project.Quoted(vault) + " " + project.Quoted(item) + " " + project.Quoted(name+"[password]=<value>")
}

// dryRunUnit names the transient unit a dry run of unit, or of an instance,
// runs as. No shipped drop-in directory's name is a prefix of it
// (systemd.unit(5)), so the live tree's sandbox never adds to the one the
// release ships.
func dryRunUnit(unit string) string {
	name := strings.TrimPrefix(strings.TrimSuffix(unit, ".service"), "severino-hq-")
	template, instance, _ := strings.Cut(name, "@")
	if instance != "" {
		template += "-" + instance
	}
	return "hq-rehearsal-" + template + ".service"
}

// copyDatabase copies production's database into the rehearsal's volume,
// read-only and as HQ's account, so a shared-memory file SQLite makes beside
// the live database is one HQ owns.
func (r *rehearsing) copyDatabase(ctx context.Context) string {
	user := fmt.Sprintf("%d:%d", hostcore.WebUID, hostcore.WebGID)
	for _, dir := range []string{r.scratch, filepath.Join(r.scratch, "bell"), filepath.Join(r.scratch, "plan", "ssh"), filepath.Join(r.scratch, "plan", "acme")} {
		if err := os.MkdirAll(dir, 0o700); err != nil {
			fmt.Fprintln(r.log, err)
			return "failed"
		}
	}
	for _, step := range [][]string{
		{"docker", "volume", "create", rehearsalData},
		{"docker", "volume", "create", rehearsalBridge},
		slices.Concat([]string{"docker", "run", "--rm", "--pull", "never"}, backgroundContainer, []string{
			"--user", "0:0", "--network", "none", "--entrypoint", "sh",
			"--mount", "type=volume,source=" + rehearsalData + ",target=/data", "--name", rehearsalCopy, r.own.label(), r.image,
			"-c", "chown -R " + user + " /data"}),
		// Production's database is read in the idle IO class (background).
		slices.Concat([]string{"docker", "run", "--rm", "--pull", "never"}, backgroundContainer, []string{
			"--user", user, "--network", "none", "--entrypoint", "ionice",
			"--mount", "type=volume,source=" + r.data + ",target=/src",
			"--mount", "type=volume,source=" + rehearsalData + ",target=/data", "--name", rehearsalCopy, r.own.label(), r.image,
			"-c", "3", "python", "-c", backupScript}),
		{"chown", user, filepath.Join(r.scratch, "bell")},
	} {
		if _, err := r.exec(ctx, step[0], step[1:]...); err != nil {
			return "failed"
		}
	}
	return "ok"
}

// web is the release's web as the unit runs it, on the copy: no network, the
// copy's database and bridge, the rehearsal's doorbell, and no public key.
func (r *rehearsing) web() Web {
	return Web{Image: r.image, Copy: &Copy{
		Name: rehearsalName, Label: r.own.label(),
		Volumes: map[string]string{"/data": rehearsalData, filepath.Dir(BridgeSocket): rehearsalBridge},
		RunDir:  filepath.Join(r.scratch, "bell"),
		AppEnv:  filepath.Join(r.Rehearsal.SecretDir, "web", hostcore.AppEnvName),
	}}
}

// docker runs docker as a host step does.
func (r *rehearsing) docker(ctx context.Context, args ...string) *exec.Cmd {
	return r.Command(ctx, "docker", args...)
}

// startWeb starts the image's web process on the copy, and waits for it to
// answer ready. It is "ok" once it does, "exited" for one that stopped
// first, "timeout" for one still starting, and "unstarted" for one that never
// ran.
func (r *rehearsing) startWeb(ctx context.Context) string {
	if _, err := r.exec(ctx, "docker", r.web().Args()...); err != nil {
		return "unstarted"
	}
	ready, running := false, true
	for deadline := time.Now().Add(r.Rehearsal.Ready); time.Now().Before(deadline); {
		if _, err := r.exec(ctx, "docker", "exec", rehearsalName, "hq-controller", "ready", rehearsalReadyURL); err == nil {
			r.ready = r.sinceStart(ctx, time.Now())
			ready = true
			break
		}
		if state, _ := r.exec(ctx, "docker", "inspect", "--format", "{{.State.Running}}", rehearsalName); strings.TrimSpace(state) != "true" {
			running = false
			break
		}
		if !r.wait(ctx) {
			return "timeout"
		}
	}
	// Still starting at the deadline: the log keeps where it stood, the
	// stacks written within a poll of the signal.
	if !ready && running {
		_, _ = r.exec(ctx, "docker", "exec", rehearsalName, "sh", "-c", stacksScript)
		if !r.wait(ctx) {
			return "timeout"
		}
	}
	_, _ = r.exec(ctx, "docker", "logs", "--tail", "200", rehearsalName)
	switch {
	case ready:
		return "ok"
	case running:
		return "timeout"
	default:
		return "exited"
	}
}

// wait waits one poll; false when the rehearsal ran out of time first.
func (r *rehearsing) wait(ctx context.Context) bool {
	return clock.Sleep(ctx, r.Rehearsal.Poll) == nil
}

// sinceStart is how long before at the web container started, as the daemon
// recorded its start; zero where that is unread or after at.
func (r *rehearsing) sinceStart(ctx context.Context, at time.Time) time.Duration {
	out, err := r.exec(ctx, "docker", "inspect", "--format", "{{.State.StartedAt}}", rehearsalName)
	if err != nil {
		return 0
	}
	started, err := time.Parse(time.RFC3339Nano, strings.TrimSpace(out))
	if err != nil || started.After(at) {
		return 0
	}
	return at.Sub(started)
}

// plan runs the image's controller in plan mode on copies of what the host
// rendered for a pass. The host's launcher is not used: it runs the live
// image.
func (r *rehearsing) plan(ctx context.Context) string {
	plan := filepath.Join(r.scratch, "plan")
	defer os.RemoveAll(plan)
	copies := [][]string{{"cp", filepath.Join(r.Rehearsal.SecretDir, "controller-connections.json"), filepath.Join(plan, "connections.json")}}
	for _, dir := range [][2]string{{filepath.Join(r.Rehearsal.SecretDir, "ssh"), "ssh"}, {r.Rehearsal.ACME, "acme"}} {
		if info, err := os.Stat(dir[0]); err == nil && info.IsDir() {
			copies = append(copies, []string{"cp", "-R", dir[0] + "/.", filepath.Join(plan, dir[1]) + "/"})
		}
	}
	copies = append(copies, []string{"chown", "-R", fmt.Sprintf("%d:%d", hostcore.WebUID, hostcore.WebGID), plan})
	for _, step := range copies {
		if _, err := r.exec(ctx, step[0], step[1:]...); err != nil {
			return "uncopied"
		}
	}
	args := slices.Concat([]string{"run", "--rm", "--pull", "never", "--network", "host"}, backgroundContainer, []string{
		"--user", fmt.Sprintf("%d:%d", hostcore.WebUID, hostcore.WebGID), "--cap-drop", "ALL",
		"--security-opt", "no-new-privileges:true",
		"--tmpfs", "/tmp:size=64m,noexec,nosuid,nodev", "--entrypoint", ControllerProgram,
		"--mount", readOnly(filepath.Join(plan, "connections.json"), controllerConnections),
		"--mount", readOnly(filepath.Join(plan, "ssh"), controllerSSH),
		"--mount", "type=bind,source=" + filepath.Join(plan, "acme") + ",target=" + controllerACME,
		"--mount", "type=volume,source=" + rehearsalBridge + ",target=" + filepath.Dir(BridgeSocket) + ",readonly",
	})
	if op, err := r.Rehearsal.LookPath("op"); err == nil {
		args = append(args, "--mount", readOnly(op, "/usr/bin/op"))
	}
	args = append(args,
		"--env", "HQ_CONTROLLER_CONNECTIONS="+controllerConnections,
		"--env", "HQ_CONTROLLER_SSH_DIR="+controllerSSH,
		"--env", "HQ_ACME_DIR="+controllerACME,
		"--env", "HQ_CONTROLLER_IMAGE="+r.image,
		"--env", "SEVERINO_BRIDGE_SOCKET="+BridgeSocket)
	// A queued operation is planned, and Pocket ID's signs with the key its
	// holder names, refusing a value that names none.
	args = append(args, copyKey.lend()...)
	args = append(args,
		"--name", rehearsalPlan, r.own.label(),
		// No --apply: a plan reads providers and writes to none.
		r.image)
	_, err := r.exec(ctx, "docker", args...)
	var exit *exec.ExitError
	switch {
	case err == nil:
		return "ok"
	case ctx.Err() != nil:
		return "timeout"
	case errors.As(err, &exit):
		return fmt.Sprintf("exit-%d", exit.ExitCode())
	default:
		return "unrun"
	}
}

// liveMarks is when the live web unit and its container last started.
func (r *rehearsing) liveMarks(ctx context.Context) string {
	unit, _ := r.exec(ctx, "systemctl", "show", hostcore.WebUnit, "-p", "ActiveEnterTimestamp", "--value")
	container, _ := r.exec(ctx, "docker", "inspect", "--format", "{{.State.StartedAt}}", hostcore.Container)
	return strings.TrimSpace(unit) + " " + strings.TrimSpace(container)
}

// clear removes everything the rehearsal makes, whether or not it is there.
func (r *rehearsing) clear() {
	ctx := context.Background()
	_, _ = r.exec(ctx, "docker", "rm", "--force", "--volumes", rehearsalName, rehearsalName+ReleaseSuffix, rehearsalCopy, rehearsalPlan)
	_, _ = r.exec(ctx, "docker", "volume", "rm", "--force", rehearsalData, rehearsalBridge)
	if err := os.RemoveAll(r.scratch); err != nil {
		fmt.Fprintln(r.log, err)
	}
}

// exec runs one step with its output in the private log, and returns it.
func (r *rehearsing) exec(ctx context.Context, name string, args ...string) (string, error) {
	output, err := r.Command(ctx, name, args...).CombinedOutput()
	fmt.Fprintf(r.log, "$ %s %s\n%s", name, strings.Join(args, " "), output)
	if err != nil {
		fmt.Fprintf(r.log, "(%v)\n", err)
	}
	return string(output), err
}

// fileSize is a file's size, or nothing for one that is not there.
func fileSize(path string) uint64 {
	if info, err := os.Stat(path); err == nil {
		return uint64(info.Size()) //nolint:gosec // G115: a regular file's size is never negative
	}
	return 0
}
