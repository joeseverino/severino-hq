package host

import (
	"context"
	"encoding/json"
	jsonv2 "encoding/json/v2"
	"errors"
	"fmt"
	"github.com/joeseverino/severino-hq/controller/internal/clock"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"io"
	"io/fs"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/joeseverino/severino-hq/controller/api"
	"github.com/joeseverino/severino-hq/controller/internal/atomicfile"
	"github.com/joeseverino/severino-hq/controller/internal/flock"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// Rehearsal is where a release rehearses itself before anything live is
// held, synced or restarted. Before its approval the image's release phase
// migrates a copy of production's database and its web process boots on it,
// both as the web unit runs them (Web, with a Copy). After it, a deploy goes on
// from root's record of that (rehearsed) with the checks that need the
// approved release's own code on the host (confirm): that it reads host.json,
// and that each program a unit runs from the image's tree starts once in the
// sandbox the image gives that unit, as a dry run (hostcore.DryRun), once the
// release made the accounts and directories its units name (preinstall), which
// only add to the host.
//
// Its security properties:
//   - It runs as root only through the runner's sudo rule, and only on the
//     digest admit verified with cosign: every container is run with --pull
//     never, so nothing else can be fetched in its place.
//   - Before the approval the program already installed drives it, and the
//     image runs only in containers with no network. No program of the image
//     starts as root on the host until it is approved (sandboxes).
//   - What spares a deploy the whole rehearsal is root's alone to write: its
//     record and the release's, each in a directory only root writes, the
//     record refused where another account owns it or may write it (ownfile).
//     The runner may only ask for a rehearsal, whose checks root judges.
//   - One runs at a time (alone): a deploy waits for the one under way, and
//     Rehearse beside either is refused before it touches the other's copy.
//   - The database copy and the doorbell live in a
//     root-only scratch directory on /run and in volumes of the rehearsal's
//     own, all removed however it ends, and cleared first in case a killed
//     rehearsal left them. The release's tree is staged beside it, root's
//     and readable by every account as the installed tree is, since it holds
//     only what the image ships.
//   - The release phase and the web process have no network, no
//     capabilities and no new privileges.
//     It reads the live application environment, and the copy is written as
//     HQ's account, so nothing it makes beside the live database is root's.
//   - It is lent no provider's credential: the setup's preflight asks each
//     connection, by the release's own controller, and rolls back.
//   - It never renders secrets: the renderer restarts the live web unit. A
//     dry run reads the host and writes nothing, under the unit's own
//     sandbox, as a transient unit of a name no shipped drop-in reaches, so
//     the live tree's drop-ins do not widen it.
//   - It is lent no sealing key (SealDir), and its web no public key, so
//     nothing in it seals a secret or opens one.
//   - Only the verdict and the checks it failed reach the public log; each
//     step's output is the private host log's rehearsal.log. The record HQ
//     reads holds the line's words, page paths and costs, never a step's
//     output.
type Rehearsal struct {
	// Poll is how often the web process is asked whether it is ready, Ready
	// how long it has to answer (RehearsalReady on a host), and Migrate how
	// long the release phase has (ReleaseBound on a host).
	Poll, Ready, Migrate time.Duration
	// Lock is held while one runs (RehearsalLock on a host).
	Lock string
}

// alone holds the rehearsal's names on the host for one run, waiting at most
// wait for another's.
func (r Rehearsal) alone(ctx context.Context, wait time.Duration) (func(), error) {
	release, err := flock.Lock{Path: r.Lock, Wait: wait}.Exclusive(ctx)
	if _, held := errors.AsType[flock.Held](err); held {
		return nil, errors.New("another rehearsal or a deploy is under way")
	}
	return release, err
}

const (
	// The rehearsal's containers and volumes have fixed names, so one a
	// killed rehearsal left is removed by the next.
	rehearsalName   = "severino-hq-rehearsal"
	rehearsalCopy   = rehearsalName + "-copy"
	rehearsalData   = rehearsalName + "-data"
	rehearsalBridge = rehearsalName + "-bridge"
	// RehearsalReady bounds the wait for the web process to answer ready:
	// twice what the live start is given, since the copy boots beside it.
	RehearsalReady = 2 * HealthStartPeriod
	// rehearsalBound bounds the whole rehearsal; the Deploy job's timeout
	// allows for it.
	rehearsalBound = 10 * time.Minute
	// rehearsalStands is how long a rehearsal speaks for production's data.
	rehearsalStands = 24 * time.Hour
	// rehearsalPagesBound bounds the walk of every page, inside the
	// rehearsal's own bound.
	rehearsalPagesBound = 3 * time.Minute
	// rehearsalStoredBound bounds the load of every stored value.
	rehearsalStoredBound = 2 * time.Minute
	rehearsalBegins      = "Rehearsing the release on a copy of production's data."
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

// verdict is each check the rehearsal ran, in the order it ran them, one run
// again by what it found last.
type verdict []runtime.RehearsedCheck

// says keeps what the check name found, and whether that lets the release through.
func (v *verdict) says(name runtime.RehearsedCheckName, outcome string, held bool) bool {
	*v = append(slices.DeleteFunc(*v, func(ran runtime.RehearsedCheck) bool { return ran.Name == name }),
		runtime.RehearsedCheck{Name: name, Outcome: outcome, Held: held})
	return held
}

// ok keeps what the check name found, which lets the release through as "ok" alone.
func (v *verdict) ok(name runtime.RehearsedCheckName, outcome string) bool {
	return v.says(name, outcome, outcome == "ok")
}

// failed is each check that did not hold, with what it found.
func (v verdict) failed() []string {
	var failed []string
	for _, check := range v {
		if !check.Held {
			failed = append(failed, string(check.Name)+"="+check.Outcome)
		}
	}
	return failed
}

// result is pass when every check it ran held. A check that fails ends the
// checks that depend on it, so one not run never passes a release.
func (v verdict) result() runtime.HostRehearsalRecordResult {
	if len(v.failed()) > 0 {
		return runtime.Fail
	}
	return runtime.Pass
}

// Rehearse is image's rehearsal before its approval, on an image admitted as
// Deploy admits it, with the runner image it pins pulled beside it, so a deploy
// finds both here. said gets the verdict and nothing before it, for the Deploy
// run's summary to word; what comes before goes where a deploy's progress does.
// It prunes nothing, since an image a deploy just pulled is in no container
// yet; the next deploy runs what this pulled or prunes it.
func (d *Deployer) Rehearse(ctx context.Context, image string, piped io.Reader, said io.Writer) error {
	stage, _, err := d.admit(ctx, image, readGiven(piped))
	defer os.RemoveAll(stage)
	if err != nil {
		return err
	}
	if err := d.pull(ctx, image); err != nil {
		return err
	}
	if _, err := d.pullRunner(ctx, image); err != nil {
		return err
	}
	release, err := d.Rehearsal.alone(ctx, 0)
	if err != nil {
		return err
	}
	defer release()
	fmt.Fprintln(d.Out, rehearsalBegins)
	d.Out = said
	_, err = d.rehearse(ctx, image)
	return err
}

// rehearsed is root's record of the last rehearsal and when it ended, where it
// speaks for a deploy of image now, else why the deploy runs it again.
func (d *Deployer) rehearsed(image string) (last runtime.HostRehearsalRecord, ended time.Time, again string) {
	path := d.RehearsalPagesPath()
	records, unread := readDocument[runtime.HostRehearsalRecord]("the last rehearsal", path)
	written, err := os.Stat(path)
	switch {
	case unread != nil || err != nil || len(records) == 0:
		return last, ended, "No rehearsal is on record."
	case records[0].Image != image:
		return last, ended, "The last one was of another image."
	case records[0].Result != runtime.Pass:
		return last, ended, "The last one did not pass."
	case d.beforeRelease(path):
		return last, ended, "A release went live since the last one."
	case time.Since(written.ModTime()).Abs() > rehearsalStands:
		return last, ended, "The last one is over a day old."
	}
	return records[0], written.ModTime(), ""
}

// confirm refuses the approved image unless it passed its rehearsal, before
// its approval or here again (rehearsed), and what only its own code on this
// host can show, from its staged tree, which its record then holds too.
func (d *Deployer) confirm(ctx context.Context, image, tree string) error {
	record, ended, again := d.rehearsed(image)
	if again == "" {
		fmt.Fprintln(d.Out, "The release passed its rehearsal before its approval.")
	} else {
		fmt.Fprintln(d.Out, rehearsalBegins, again)
		var err error
		if record, err = d.rehearse(ctx, image); err != nil {
			return err
		}
		ended = time.Now()
	}
	log, err := d.privateLog("sandbox")
	if err != nil {
		return err
	}
	defer log.Discard()
	r := &rehearsing{Deployer: d, image: image, log: log, record: record}
	checks := verdict(record.Checks)
	checks.ok(runtime.Env, r.environment())
	checks.ok(runtime.Sandbox, r.sandboxes(ctx, tree))
	err = r.ends(checks)
	// The record is as old as the copy it speaks of.
	_ = os.Chtimes(d.RehearsalPagesPath(), ended, ended)
	_ = log.Replace()
	return err
}

// rehearse refuses image unless it passes its rehearsal, and returns its record.
func (d *Deployer) rehearse(ctx context.Context, image string) (record runtime.HostRehearsalRecord, err error) {
	mountpoint, err := d.dataDir(ctx)
	if err != nil {
		return record, err
	}
	// The copy, and room for its migrations to rewrite it, above the floor
	// the deploy keeps.
	size := fileSize(filepath.Join(mountpoint, Database)) + fileSize(filepath.Join(mountpoint, Database+"-wal"))
	if free, _, err := hostcore.Statfs(d.FreeOn); err == nil && free < d.FreeBytes+2*size {
		return record, fmt.Errorf("a rehearsal needs %d MiB free for its copy of the database; %d MiB are",
			(d.FreeBytes+2*size)>>20, free>>20)
	}
	log, err := d.privateLog("rehearsal")
	if err != nil {
		return record, err
	}
	defer log.Discard()
	r := &rehearsing{Deployer: d, image: image, data: volumeAt("/data").Name, log: log,
		scratch: filepath.Join(d.Runtime, rehearsalName)}
	r.record = runtime.HostRehearsalRecord{Revision: r.revision(ctx), Image: image, Result: runtime.Running}
	r.keep()
	err = r.ends(r.run(ctx))
	_ = log.Replace()
	return r.record, err
}

type rehearsing struct {
	*Deployer
	image, data, scratch string
	log                  io.Writer
	// own is the run every container of the rehearsal is labeled with.
	own ownRun
	// record is what it keeps for the controller to read.
	record runtime.HostRehearsalRecord
}

// ends keeps and says what checks found, and refuses the image unless every
// one held.
func (r *rehearsing) ends(checks verdict) error {
	r.record.Checks, r.record.Result = checks, checks.result()
	r.keep()
	fmt.Fprintln(r.Out, "Rehearsal: "+verdictLine(r.record))
	if failed := checks.failed(); len(failed) > 0 {
		fmt.Fprintf(r.Out, "Failed: %s. Nothing live was held, synced or restarted; the private host log says why.\n", strings.Join(failed, ", "))
		return fmt.Errorf("refusing to deploy %s: it failed its rehearsal on a copy of production's data", r.image)
	}
	return nil
}

// RehearseUnits is what an approved release does on the host of the release
// before, ahead of anything live, run alone: the release's accounts and
// directories made (preinstall), then each program a unit of image runs from
// its tree started once in that unit's sandbox (sandboxes). CI's upgrade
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
	r := &rehearsing{Deployer: d, image: image, log: d.Out}
	if outcome := r.sandboxes(ctx, tree); outcome != "ok" {
		return fmt.Errorf("refusing %s: sandbox=%s", image, outcome)
	}
	fmt.Fprintln(d.Out, "sandbox=ok")
	return nil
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

	said.ok(runtime.Env, r.environment())
	if !said.ok(runtime.Copy, r.copyDatabase(ctx)) {
		return said
	}
	// As live: the release phase migrates the copy before a web starts on it.
	// Its outcome is the phase's state and its whole seconds ("ok,12").
	state, took := releasePhase(ctx, r.docker, r.web(), r.Rehearsal.Migrate, r.Rehearsal.Poll, r.log)
	outcome := state + "," + strconv.Itoa(int(took.Round(time.Second).Seconds()))
	if !said.says(runtime.Migrate, outcome, state == "ok") {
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
	// Last, so a second process in the web container's memory cannot trip
	// the memory check.
	r.warmed(ctx)
	pages := r.pages(ctx)
	said.says(runtime.Pages, pages, pages == "ok" || pages == noOperator)
	return said
}

// revision is the commit the image is built for, as its OCI label names it;
// "" where unread.
func (r *rehearsing) revision(ctx context.Context) string {
	label, _ := r.exec(ctx, "docker", "inspect", "--format",
		`{{index .Config.Labels "org.opencontainers.image.revision"}}`, r.image)
	return strings.TrimSpace(label)
}

// keep writes the record to RehearsalPagesPath for the controller to read,
// beside the running release's own, whose figures HQ may not have read yet. A
// record it cannot write is removed, so no pass reads an earlier one, or this
// one as still under way, in its place.
func (r *rehearsing) keep() {
	kept := r.RehearsalPagesPath()
	records := []runtime.HostRehearsalRecord{r.record}
	live, _ := os.ReadFile(r.ReleasePath())
	before, _ := readDocument[runtime.HostRehearsalRecord]("the last rehearsal", kept)
	for _, each := range before {
		if each.Image == strings.TrimSpace(string(live)) && each.Image != r.image {
			records = append(records, each)
		}
	}
	data, err := jsonv2.Marshal(held[runtime.HostRehearsalRecord]{Records: records})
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

// walk is what `manage.py page_costs` prints (hq.platform.core.page_costs.walk):
// the extensions its image composed, and each page's costs by its address, or
// why it read none, and whether that is for want of an operator to read as.
type walk struct {
	NoOperator bool                             `json:"no_operator"`
	Unread     string                           `json:"unread"`
	Extensions []runtime.ComposedExtension      `json:"extensions"`
	Pages      map[string]runtime.RehearsedPage `json:"pages"`
}

// noOperator is the walk of a copy that holds nobody to sign in as, as an HQ
// not yet set up does: the one that reads no page and lets a release through.
const noOperator = "no-operator"

var (
	rehearsalRevision   = api.MustPattern("HostRehearsalRecord", "properties", "revision")
	rehearsalImage      = api.MustAdmit("HostRehearsalRecord", "properties", "image")
	rehearsalReason     = api.MustAdmit("HostRehearsalRecord", "properties", "reason")
	rehearsalPages      = api.MustLimit("HostRehearsalRecord", "properties", "pages", "maxItems")
	rehearsalExtensions = api.MustLimit("HostRehearsalRecord", "properties", "extensions", "maxItems")
	rehearsalOutcome    = api.MustAdmit("RehearsedCheck", "properties", "outcome")
	rehearsedPage       = api.MustAdmit("RehearsedPage", "properties", "page")
	composedID          = api.MustAdmit("ComposedExtension", "properties", "id")
	composedVersion     = api.MustAdmit("ComposedExtension", "properties", "version")
)

// walked puts the walk in the record. A page whose path the contract does not
// admit, or whose costs no walk could measure, is left out alone, as is an
// extension whose id or version it does not admit.
func (r *rehearsing) walked(found walk) {
	if rehearsalReason(found.Unread) {
		r.record.Reason = found.Unread
	}
	for _, extension := range found.Extensions {
		if len(r.record.Extensions) < rehearsalExtensions && composedID(extension.ID) && composedVersion(extension.Version) {
			r.record.Extensions = append(r.record.Extensions, extension)
		}
	}
	for _, path := range slices.Sorted(maps.Keys(found.Pages)) {
		page := found.Pages[path]
		page.Page = path
		if len(r.record.Pages) < rehearsalPages && rehearsedPage(path) && page.Status >= 100 && page.Status <= 599 &&
			min(page.Queries, page.RepeatedQueries, page.Rows, page.HTMLBytes, page.RowHTMLBytes) >= 0 {
			r.record.Pages = append(r.record.Pages, page)
		}
	}
}

// lastRehearsal is root's record of the last rehearsal and of the running
// release's, once there is one. A check whose name or outcome the contract does
// not admit, as an earlier release's may be, is left out alone.
func (c *Controller) lastRehearsal(context.Context) ([]runtime.HostRehearsalRecord, error) {
	records, err := kept[runtime.HostRehearsalRecord](c, "the last rehearsal", c.RehearsalPagesPath())
	for i, record := range records {
		if !rehearsalRevision.MatchString(record.Revision) || !rehearsalImage(record.Image) {
			return nil, errors.New("the last rehearsal names no release")
		}
		records[i].Checks = slices.DeleteFunc(record.Checks, func(check runtime.RehearsedCheck) bool {
			return !check.Name.Valid() || !rehearsalOutcome(check.Outcome)
		})
	}
	return records, err
}

// verdictLine is the Deploy job's verdict: the record's result and each
// check's outcome, by the names the record gives them.
func verdictLine(record runtime.HostRehearsalRecord) string {
	said := []string{"result=" + string(record.Result)}
	for _, check := range record.Checks {
		said = append(said, string(check.Name)+"="+check.Outcome)
	}
	return strings.Join(said, " ")
}

// measured is a measurement, or nil where it was not read.
func measured(value int64) *int {
	if value <= 0 {
		return nil
	}
	return new(int(value))
}

// pages walks every page the release lists, in its web process on the copy,
// and adds the walk to the record, with the peak after it. It is "ok" when it
// read a page and every one answers 200 or a redirect, "<n>-failed" when n
// answer anything else, noOperator, and "unread" when it read nothing for any
// other reason. Page names go only to the private log and the root-only record.
func (r *rehearsing) pages(ctx context.Context) string {
	args := []string{"exec", rehearsalName, "timeout", strconv.Itoa(int(rehearsalPagesBound.Seconds())),
		"python", "manage.py", "page_costs"}
	fmt.Fprintf(r.log, "$ docker %s\n", strings.Join(args, " "))
	command := r.Command(ctx, "docker", args...)
	var out strings.Builder
	command.Stdout, command.Stderr = &out, r.log
	if err := command.Run(); err != nil {
		fmt.Fprintf(r.log, "(%v)\n", err)
		return "unread"
	}
	lines := strings.Split(strings.TrimSpace(out.String()), "\n")
	document := lines[len(lines)-1]
	var found walk
	if err := json.Unmarshal([]byte(document), &found); err != nil || found.Pages == nil {
		fmt.Fprintf(r.log, "The walk printed no document: %q\n", document)
		return "unread"
	}
	r.walked(found)
	r.record.MemoryPeak = measured(r.cgroup(ctx, "memory.peak")[""])
	if found.NoOperator {
		return noOperator
	}
	if found.Unread != "" || len(found.Pages) == 0 {
		fmt.Fprintf(r.log, "The walk read no page: %s\n", found.Unread)
		return "unread"
	}
	failed := 0
	for _, page := range slices.Sorted(maps.Keys(found.Pages)) {
		if status := found.Pages[page].Status; status != 200 && status/100 != 3 {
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

// warmed records the memory the web process holds once its first visits have
// ended, so every release's is read with the same pages drawn. It is left out
// where they had not ended within the walk's bound.
func (r *rehearsing) warmed(ctx context.Context) {
	if !r.visited(ctx) {
		return
	}
	memory := r.cgroup(ctx, "memory.stat")
	r.record.MemoryAnon, r.record.MemoryFile = measured(memory["anon"]), measured(memory["file"])
}

// visited follows the web container's log until its first visits end, and
// keeps the line that says how long they took.
func (r *rehearsing) visited(ctx context.Context) bool {
	ctx, stop := context.WithTimeout(ctx, rehearsalPagesBound)
	defer stop()
	said, ended := awaitSaid(ctx, r.docker, rehearsalName, webVisited)
	fmt.Fprintf(r.log, "$ docker logs --follow %s\nfirst visits ended: %t\n%s\n", rehearsalName, ended, said)
	return ended
}

// cgroup is one of the web container's cgroup files, read inside it: each
// line's number by the name before it, "" for a file of one number. A line
// that cannot be read is left out.
func (r *rehearsing) cgroup(ctx context.Context, file string) map[string]int64 {
	read := map[string]int64{}
	out, err := r.exec(ctx, "docker", "exec", rehearsalName, "cat", hostcore.ContainerCgroup+file)
	if err != nil {
		return read
	}
	for line := range strings.Lines(out) {
		name, number, named := strings.Cut(strings.TrimSpace(line), " ")
		if !named {
			name, number = "", name
		}
		if value, err := strconv.ParseInt(number, 10, 64); err == nil {
			read[name] = value
		}
	}
	return read
}

// sandboxes starts each program a shipped service runs from the image's
// staged tree once, as a dry run, in the sandbox the image's units and drop-ins give that
// service (sandboxed), and waits for it to end. One that waits for a file this
// host does not have is skipped, as systemd skips it. It is "ok" when every one
// exits 0, else "refused-" and the first service whose dry run failed.
func (r *rehearsing) sandboxes(ctx context.Context, tree string) string {
	units := filepath.Join(tree, "deploy", "systemd")
	services, err := sandboxed(units)
	if err != nil {
		fmt.Fprintln(r.log, err)
		return "unread"
	}
	for _, service := range services {
		if _, err := os.Stat(service.needs); service.needs != "" && errors.Is(err, fs.ErrNotExist) {
			continue
		}
		args := append([]string{"--wait", "--pipe", "--collect", "--service-type=exec",
			"--unit=" + dryRunUnit(service.name), "--property=RuntimeMaxSec=1min"}, service.properties...)
		// After the unit's own, so the dry run yields to the live app whatever it sets.
		for _, setting := range background {
			args = append(args, "--property="+setting)
		}
		args = append(args, "--", filepath.Join(tree, "deploy", "bin", service.program), hostcore.DryRun)
		if _, err := r.exec(ctx, "systemd-run", args...); err != nil {
			return "refused-" + strings.TrimSuffix(service.name, ".service")
		}
	}
	return "ok"
}

// sandboxedService is one service as its sandbox runs it: its name, the
// program of the tree it runs, the file it is skipped without ("" for none),
// and its sandbox as systemd-run's properties.
type sandboxedService struct {
	name, program, needs string
	properties           []string
}

// sandboxed is each service under units that runs a program of the tree: a
// template once for each instance the units want, as that instance, and once
// as itself when they want none. A service that gives an X- key in [Service] is
// refused whatever it runs: systemd ignores one there, and systemd-run does not.
// So is one that waits for more than a file, which a rehearsal would not know to skip.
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
		for _, name := range instancesOf(unit, wanted) {
			settings, err := unitSettings(units, name, shipped)
			if err != nil {
				return nil, err
			}
			program := ""
			for _, set := range settings {
				if set.section == "[Unit]" && strings.HasPrefix(set.key, "Condition") && (set.key != "ConditionPathExists" || !filepath.IsAbs(set.value)) {
					return nil, fmt.Errorf("%s gives %s=%s, and a rehearsal reads only a ConditionPathExists= of one path", name, set.key, set.value)
				}
				if set.section == "[Service]" && strings.HasPrefix(set.key, "X-") {
					return nil, fmt.Errorf("%s gives %s in [Service], which systemd-run refuses: it belongs in [Unit]", name, set.key)
				}
				if set.section != "[Service]" || set.key != "ExecStart" {
					continue
				}
				// An empty one drops every command before it (systemd.service(5)).
				if runs := unitProgram(set.value); runs != "" || set.value == "" {
					program = runs
				}
			}
			if program != "" {
				services = append(services, sandboxedService{
					name: name, program: program, needs: ends(settings, "[Unit]", "ConditionPathExists"),
					properties: sandboxProperties(settings),
				})
			}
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
	name, _, _ = strings.CutLast(name, ".")
	_, argument, _ := strings.Cut(name, "@")
	return argument
}

// environment is "ok", or "host-config" for a host.json that is not there or
// this release does not read (a field it no longer knows), which each of its readers would fail on
// from the setup on.
func (r *rehearsing) environment() string {
	if _, err := RequiredConfig(r.HostConfig); err != nil {
		fmt.Fprintln(r.log, err)
		return "host-config"
	}
	return "ok"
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
	for _, dir := range []string{r.scratch, filepath.Join(r.scratch, "bell")} {
		if err := os.MkdirAll(dir, 0o700); err != nil {
			fmt.Fprintln(r.log, err)
			return "failed"
		}
	}
	step := container{name: rehearsalCopy, image: r.image, label: r.own.label(), limits: stepLimits, background: true}
	// The new volume is root's to give away, whatever its directory's mode.
	give, read := step, step
	give.user, give.capabilities = "0:0", []string{"CHOWN", "DAC_OVERRIDE"}
	give.mounts = []mount{volume(rehearsalData, "/data")}
	give.program, give.args = "sh", []string{"-c", "chown -R " + user + " /data"}
	// Production's database is read in the idle IO class (background).
	read.mounts = []mount{volume(r.data, "/src"), volume(rehearsalData, "/data")}
	read.program, read.args = "ionice", []string{"-c", "3", "python", "-c", backupScript}
	for _, step := range [][]string{
		{"docker", "volume", "create", rehearsalData},
		{"docker", "volume", "create", rehearsalBridge},
		append([]string{"docker"}, give.arguments()...),
		append([]string{"docker"}, read.arguments()...),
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
	return r.copied(r.image, Copy{
		Name: rehearsalName, Label: r.own.label(),
		Volumes: map[string]string{"/data": rehearsalData, filepath.Dir(BridgeSocket): rehearsalBridge},
		RunDir:  filepath.Join(r.scratch, "bell"),
	})
}

// docker runs docker as a host step does.
func (r *rehearsing) docker(ctx context.Context, args ...string) *hostcore.Cmd {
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
		if _, err := r.exec(ctx, "docker", "exec", rehearsalName, "hq-controller", "ready", "unix:"+ProbeSocket, readyURL); err == nil {
			r.record.ReadyMs = measured(r.sinceStart(ctx, time.Now()).Milliseconds())
			r.record.ReadyCPUUs = measured(r.cgroup(ctx, "cpu.stat")["usage_usec"])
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

// liveMarks is when the live web unit and its container last started.
func (r *rehearsing) liveMarks(ctx context.Context) string {
	unit, err := r.Units.Unit(ctx, hostcore.WebUnit)
	if err != nil {
		fmt.Fprintln(r.log, err)
	}
	container, _ := r.exec(ctx, "docker", "inspect", "--format", "{{.State.StartedAt}}", hostcore.Container)
	return unit.ActiveEnter.String() + " " + strings.TrimSpace(container)
}

// clear removes everything the rehearsal makes, whether or not it is there.
func (r *rehearsing) clear() {
	ctx := context.Background()
	_, _ = r.exec(ctx, "docker", removal(rehearsalName, rehearsalName+ReleaseSuffix, rehearsalCopy)...)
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
