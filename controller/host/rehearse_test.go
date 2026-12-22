package host

import (
	"context"
	"errors"
	"fmt"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"github.com/joeseverino/severino-hq/controller/runtime"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"
)

// The rehearsal's container and volumes, written out so these tests read the
// names a host sees.
const (
	rehearsed       = "severino-hq-rehearsal"
	rehearsedVolume = "severino-hq-rehearsal-data"
	planCall        = "docker run --pull never --rm --name severino-hq-rehearsal-plan"
	storedCall      = "docker exec " + rehearsed + " timeout 120 python manage.py stored_json"
	// storedRefusal is one line stored_json prints for a value its column's shape refuses.
	storedRefusal = "refused example_table/7/example.Model.field 0.name:extra_forbidden"
	walkCall      = "docker exec " + rehearsed + " timeout 180 python manage.py page_costs"
	migrateCall   = "docker run --pull never --rm --name severino-hq-rehearsal-release"
	// rehearsedRevision is the commit the rehearsed image's label names.
	rehearsedRevision = "0123456789abcdef0123456789abcdef01234567"
	// walked is a walk in which every page answered.
	walked = `{"revision": "", "pages": {"/": {"status": 200}, "/example-moved/": {"status": 302}}}`
	// What the web container's cgroup holds once its first visits end, and
	// its peak, and the CPU it used by its first ready answer.
	heldAnon, heldFile, heldAtPeak, usedAtReady = 104857600, 52428800, 209715200, 1500000
	// How long before its first ready answer the web container started.
	startedBefore = 3 * time.Second
)

// rehearsal is how the host answers a rehearsal's checks. Its zero value is a
// release that passes every one.
type rehearsal struct {
	// notReady exits without answering ready; starting runs on unanswering.
	notReady, starting, noSocket, damaged, runsAnyJob, killed, liveRestarts bool
	// stalls is a release phase still migrating at its bound, which ends
	// when its stacks are asked for, as a container whose first process
	// takes the signal does.
	stalls   bool
	stalled  *exec.Cmd
	planExit int
	// refused is what the stored-values check prints as it fails.
	refused string
	marks   int
	// visited is that the web's first visits were waited for.
	visited bool
	// pages is what the walk prints, walked when empty.
	pages string
}

// rehearses answers the rehearsal's checks as r says, over what the fake host
// already answers; a call f.fail names still fails.
func (f *fakeHost) rehearses(r *rehearsal) {
	program := f.machine.Command
	f.machine.Command = func(ctx context.Context, name string, args ...string) *exec.Cmd {
		inner := program(ctx, name, args...)
		call := strings.Join(append([]string{name}, args...), " ")
		for _, prefix := range f.fail {
			if strings.HasPrefix(call, prefix) {
				return inner
			}
		}
		answer := func(out string, failed bool) *exec.Cmd {
			code := 0
			if failed {
				code = 1
			}
			return exec.CommandContext(ctx, "/bin/sh", "-c", `printf '%s' "$1"; exit "$2"`, "sh", out, strconv.Itoa(code))
		}
		switch {
		case call == `docker inspect --format {{index .Config.Labels "org.opencontainers.image.revision"}} `+next:
			return answer(rehearsedRevision+"\n", false)
		case r.stalls && strings.HasPrefix(call, migrateCall):
			r.stalled = exec.CommandContext(ctx, "/bin/sh", "-c", "exec sleep 60")
			return r.stalled
		case r.stalled != nil && call == "docker exec "+rehearsed+ReleaseSuffix+" sh -c "+stacksScript:
			_ = r.stalled.Process.Kill()
		case call == "docker exec "+rehearsed+" hq-controller ready http://127.0.0.1:8000/health/ready/":
			return answer("", r.notReady || r.starting)
		case call == "docker inspect --format {{.State.Running}} "+rehearsed:
			return answer(strconv.FormatBool(!r.notReady)+"\n", false)
		case strings.HasPrefix(call, "docker exec "+rehearsed+" python") && strings.Contains(call, "S_ISSOCK"):
			return answer("", r.noSocket)
		case strings.HasPrefix(call, "docker exec "+rehearsed+" python") && strings.Contains(call, "integrity_check"):
			if r.damaged {
				return answer("*** in database main ***\nPage 7 is never used\n", false)
			}
			return answer("ok\n", false)
		case call == storedCall:
			return answer(r.refused, r.refused != "")
		case call == "docker exec "+rehearsed+" hq-controller job no.such.job":
			return answer("", !r.runsAnyJob)
		case call == "docker logs --follow "+rehearsed:
			r.visited = true
			return answer("Booting\n{\"message\": \"ahead.first_visits pages=2 ms=40\"}\n", false)
		case call == "docker exec "+rehearsed+" cat /sys/fs/cgroup/memory.stat" && r.visited:
			return answer(fmt.Sprintf("anon %d\nfile %d\nkernel 4096\n", heldAnon, heldFile), false)
		case call == "docker exec "+rehearsed+" cat /sys/fs/cgroup/cpu.stat":
			return answer(fmt.Sprintf("usage_usec %d\nuser_usec 1200000\n", usedAtReady), false)
		case call == "docker exec "+rehearsed+" cat /sys/fs/cgroup/memory.peak":
			return answer(strconv.Itoa(heldAtPeak)+"\n", false)
		case call == "docker inspect --format {{.State.StartedAt}} "+rehearsed:
			return answer(time.Now().Add(-startedBefore).Format(time.RFC3339Nano)+"\n", false)
		case call == "docker inspect --format {{.State.OOMKilled}} "+rehearsed:
			return answer(strconv.FormatBool(r.killed)+"\n", false)
		case call == walkCall:
			pages := r.pages
			if pages == "" {
				pages = walked
			}
			return exec.CommandContext(ctx, "/bin/sh", "-c", `echo "Booting" >&2; printf 'Booting\n%s\n' "$1"`, "sh", pages)
		case strings.HasPrefix(call, planCall):
			return exec.CommandContext(ctx, "/bin/sh", "-c", `echo '{"mode":"plan"}'; exit "$1"`, "sh", strconv.Itoa(r.planExit))
		case call == "docker inspect --format {{.State.StartedAt}} "+hostcore.Container:
			r.marks++
			if r.liveRestarts && r.marks > 1 {
				return answer("2026-10-18T11:00:00Z\n", false)
			}
			return answer("2026-10-18T09:00:00Z\n", false)
		}
		return inner
	}
}

// outlast gives the step r holds back the shortest bound: a stalled release
// phase or a web process that never answers outlasts any, and every other
// step keeps the host's own, which no load on the machine running the test
// reaches.
func (r rehearsal) outlast(bounds *Rehearsal) {
	if r.stalls {
		bounds.Migrate = time.Nanosecond
	}
	if r.starting {
		bounds.Ready = time.Nanosecond
	}
}

// What a rehearsal left: every docker run comes before the last removal of
// its volumes, and its scratch directory is gone.
func (f *fakeHost) rehearsalLeftNothing(t *testing.T) {
	t.Helper()
	removed, lastRun := -1, -1
	for i, call := range f.calls() {
		if strings.HasPrefix(call, "docker volume rm --force "+rehearsedVolume) {
			removed = i
		}
		if strings.HasPrefix(call, "docker run") && !isSetup(call) {
			lastRun = i
		}
	}
	if removed < 0 || removed < lastRun {
		t.Errorf("the rehearsal's volumes outlived it:\n%s", strings.Join(f.calls(), "\n"))
	}
	if _, err := os.Stat(filepath.Join(f.machine.Runtime, rehearsed)); err == nil {
		t.Error("the rehearsal's scratch directory, with its copies of secrets, was left")
	}
	if _, err := os.Stat(filepath.Join(f.machine.Runtime, "severino-hq-release-tree")); err == nil {
		t.Error("the release's staged tree was left")
	}
}

// A release that fails any check of its rehearsal is refused as not deployed,
// and nothing live is held, synced, recorded, restarted or rendered.
func TestAFailedRehearsalLeavesProductionAsItWas(t *testing.T) {
	for _, tc := range []struct {
		name, says string
		host       rehearsal
		fail       string
		// env is the live application environment, appEnv when empty.
		env string
		// config is the live host.json, hostJSON when empty.
		config string
	}{
		{name: "the web process never answers ready", says: "ready=exited", host: rehearsal{notReady: true}},
		{name: "the web process is still starting at the deadline", says: "ready=timeout", host: rehearsal{starting: true}},
		{name: "the live environment lacks a variable the release requires", says: "env=unset-DJANGO_SECRET_KEY copy=ok",
			env: "DJANGO_ALLOWED_HOSTS='hq.example.com'\nEXAMPLE_NOTE='it'\\''s\nlong'\n"},
		{name: "the live host.json names a field the release does not read", says: "env=host-config copy=ok",
			config: strings.Replace(hostJSON, "{", `{"an_earlier_release": {},`, 1)},
		{name: "the database could not be copied", says: "copy=failed live=", fail: "docker run --pull never --rm --name severino-hq-rehearsal-copy --cpu-shares 2 --user 10001:10001"},
		{name: "the release phase fails to migrate the copy", says: "migrate=failed,0 live=", fail: migrateCall},
		{name: "the release phase is still migrating at its bound", says: "migrate=timeout,", host: rehearsal{stalls: true}},
		{name: "no bridge socket", says: "socket=missing", host: rehearsal{noSocket: true}},
		{name: "a damaged copy", says: "integrity=damaged", host: rehearsal{damaged: true}},
		{name: "a stored value its shape refuses", says: "stored=2-refused", host: rehearsal{refused: storedRefusal + "\n" + storedRefusal + "\n"}},
		{name: "the stored-values check cannot say", says: "stored=failed", fail: storedCall},
		{name: "a scheduled job fails", says: "jobs=failed", fail: "docker exec " + rehearsed + " hq-controller job audit.prune"},
		{name: "an undeclared job runs", says: "jobs=failed", host: rehearsal{runsAnyJob: true}},
		{name: "killed for memory", says: "memory=killed", host: rehearsal{killed: true}},
		{name: "the plan fails", says: "plan=exit-3", host: rehearsal{planExit: 3}},
		{name: "the live web restarted meanwhile", says: "live=restarted", host: rehearsal{liveRestarts: true}},
		{name: "a page breaks on production's data", says: "pages=1-failed", host: rehearsal{
			pages: `{"revision": "", "pages": {"/": {"status": 200}, "/example-broken/": {"status": 500}}}`}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newFakeHost(t)
			f.active = []string{"severino-hq-secrets.timer", "severino-hq-ring@controller.path"}
			if err := f.machine.Record(running); err != nil {
				t.Fatal(err)
			}
			d, _ := newDeployer(f)
			host := tc.host
			f.rehearses(&host)
			host.outlast(&d.Rehearsal)
			if tc.fail != "" {
				f.fail = []string{tc.fail}
			}
			if tc.config != "" {
				if err := os.WriteFile(f.machine.HostConfig, []byte(tc.config), 0o600); err != nil {
					t.Fatal(err)
				}
			}
			if tc.env != "" {
				if err := os.WriteFile(filepath.Join(d.Rehearsal.SecretDir, "web", hostcore.AppEnvName), []byte(tc.env), 0o600); err != nil {
					t.Fatal(err)
				}
			}

			err := d.Release(context.Background(), next)

			if err == nil {
				t.Fatalf("a release that failed its rehearsal deployed:\n%s", f.out.String())
			}
			if got := OutcomeOf(err); got != DeployNotDeployed {
				t.Errorf("a refused release ended %s: %v", got.Name, err)
			}
			verdict := ""
			for line := range strings.SplitSeq(f.out.String(), "\n") {
				if strings.Contains(line, "result=") {
					verdict = line
				}
			}
			if !strings.Contains(verdict, "result=fail") || !strings.Contains(verdict, tc.says) {
				t.Errorf("the deploy's log does not say %s:\n%s", tc.says, f.out.String())
			}
			// The record HQ reads names the release and the check that refused it.
			kept, err := keptRehearsal(f)
			refusing, _, _ := strings.Cut(tc.says, "=")
			if err != nil || kept.Result != runtime.Fail || kept.Image != next ||
				kept.Revision != rehearsedRevision || !slices.ContainsFunc(kept.Checks, func(check runtime.RehearsedCheck) bool {
				return string(check.Name) == refusing && !check.Held
			}) {
				t.Errorf("the rehearsal's record does not name %s as refusing the release: %+v", refusing, kept)
			}
			for _, call := range f.calls() {
				if strings.HasPrefix(call, "systemctl stop") || strings.HasPrefix(call, "systemctl start") ||
					strings.HasPrefix(call, "systemctl restart") || strings.HasPrefix(call, "systemctl daemon-reload") ||
					strings.Contains(call, SecretsUnit) {
					t.Errorf("a refused release touched the host: %s", call)
				}
			}
			if data, _ := os.ReadFile(f.machine.ReleasePath()); strings.TrimSpace(string(data)) != running {
				t.Errorf("a refused release was recorded: %q", data)
			}
			if _, err := os.Stat(filepath.Join(f.machine.Lib, "hq", "config", "synced-release")); err == nil {
				t.Error("a refused release's tree was synced")
			}
			if tc.host.refused != "" {
				kept, _ := os.ReadFile(filepath.Join(f.machine.LogDir, "rehearsal.log"))
				if !strings.Contains(string(kept), storedRefusal) || strings.Contains(f.out.String(), storedRefusal) {
					t.Errorf("a refusal was not kept in the private log alone:\n%s", f.out.String())
				}
			}
			// The command that sets it: the host's vault and item in the
			// private log alone.
			if tc.env != "" {
				kept, _ := os.ReadFile(filepath.Join(f.machine.LogDir, "rehearsal.log"))
				if !strings.Contains(f.out.String(), "op item edit --vault '<vault>' '<env_item>' 'DJANGO_SECRET_KEY[password]=<value>'") ||
					strings.Contains(f.out.String(), "Example Vault") ||
					!strings.Contains(string(kept), "op item edit --vault 'Example Vault' 'example env' 'DJANGO_SECRET_KEY[password]=<value>'") {
					t.Errorf("the deploy's log does not give the command that sets the variable:\n%s", f.out.String())
				}
			}
			if strings.HasPrefix(tc.says, "migrate=") && f.called("docker run --pull never -d") {
				t.Error("a web started on a copy its release phase did not migrate")
			}
			if tc.host.stalls && !f.called("docker exec severino-hq-rehearsal-release sh -c kill -s ABRT 1 -1") {
				t.Error("a stalled release phase was removed without printing its stacks")
			}
			// One that ended as its stacks were printed is not waited on
			// for the whole stop bound after.
			for _, check := range kept.Checks {
				took, stalled := strings.CutPrefix(check.Outcome, "timeout,")
				if seconds, _ := strconv.Atoi(took); stalled && time.Duration(seconds)*time.Second >= StopBound {
					t.Errorf("a stalled release phase was waited on after it ended: %s=%s", check.Name, check.Outcome)
				}
			}
			if tc.host.notReady && f.called(planCall) {
				t.Error("the controller planned against a web process that never became ready")
			}
			f.rehearsalLeftNothing(t)
		})
	}
}

// A web process still starting when the wait for ready ends prints every
// thread's stack before the log is kept, so the log says where it stood; one
// that already exited has nothing to print.
func TestARehearsalThatGivesUpOnReadyKeepsWhereTheBootStood(t *testing.T) {
	const stacks, logs = "docker exec " + rehearsed + " sh -c kill -s ABRT 1 -1", "docker logs --tail 200 " + rehearsed
	for _, tc := range []struct {
		name   string
		host   rehearsal
		signal bool
	}{
		{name: "still starting", host: rehearsal{starting: true}, signal: true},
		{name: "exited", host: rehearsal{notReady: true}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newFakeHost(t)
			if err := f.machine.Record(running); err != nil {
				t.Fatal(err)
			}
			d, _ := newDeployer(f)
			f.rehearses(&tc.host)
			tc.host.outlast(&d.Rehearsal)

			if err := d.Release(context.Background(), next); err == nil {
				t.Fatal("a release that never answered ready deployed")
			}

			signaled, kept := f.index(stacks), f.index(logs)
			if kept < 0 {
				t.Fatalf("the rehearsal kept no log of the web container:\n%s", strings.Join(f.calls(), "\n"))
			}
			if tc.signal && (signaled < 0 || signaled > kept) {
				t.Errorf("the stacks were not asked for before the log was kept:\n%s", strings.Join(f.calls(), "\n"))
			}
			if !tc.signal && signaled >= 0 {
				t.Error("an exited web container was signaled")
			}
		})
	}
}

// keptRehearsal is the rehearsal's record as root keeps it.
func keptRehearsal(f *fakeHost) (runtime.HostRehearsalRecord, error) {
	records, err := readDocument[runtime.HostRehearsalRecord]("the rehearsal", f.machine.RehearsalPagesPath())
	if err != nil || len(records) != 1 {
		return runtime.HostRehearsalRecord{}, errors.Join(errors.New("no one record"), err)
	}
	return records[0], nil
}

// A release that passes its rehearsal goes on to the hold and the rest of the
// release, and the rehearsal ran the verified image alone, the web process
// with no network, and the controller in plan mode on copies.
func TestAPassingRehearsalGoesOnToTheRelease(t *testing.T) {
	f := newFakeHost(t)
	f.active = []string{"severino-hq-secrets.timer"}
	if err := f.machine.Record(running); err != nil {
		t.Fatal(err)
	}
	d, _ := newDeployer(f)
	f.rehearses(&rehearsal{})
	// What a pass reads while the release phase migrates the copy.
	var during runtime.HostRehearsalRecord
	var unread error
	program := f.machine.Command
	f.machine.Command = func(ctx context.Context, name string, args ...string) *exec.Cmd {
		if call := strings.Join(append([]string{name}, args...), " "); strings.HasPrefix(call, migrateCall) {
			during, unread = keptRehearsal(f)
		}
		return program(ctx, name, args...)
	}

	if err := d.Release(context.Background(), next); err != nil {
		t.Fatalf("%v\n%s", err, f.out.String())
	}
	if unread != nil || during.Result != runtime.Running || during.Image != next {
		t.Errorf("a pass during the rehearsal does not read it as under way: %+v (%v)", during, unread)
	}

	if !strings.Contains(f.out.String(), "result=pass") || !strings.Contains(f.out.String(), " sandbox=ok env=ok copy=ok migrate=ok,0 ") ||
		!strings.Contains(f.out.String(), " pages=ok ") {
		t.Errorf("no passing verdict in the deploy's log:\n%s", f.out.String())
	}
	if strings.Contains(f.out.String(), "/example-moved/") {
		t.Errorf("a page's name reached the deploy's log:\n%s", f.out.String())
	}
	kept, err := os.Stat(f.machine.RehearsalPagesPath())
	if err != nil || kept.Mode().Perm() != 0o600 {
		t.Fatalf("the walk was not kept for root alone: %v %v", kept, err)
	}
	document, err := keptRehearsal(f)
	if err != nil || !slices.Equal(document.Pages, []runtime.RehearsedPage{{Page: "/", Status: 200}, {Page: "/example-moved/", Status: 302}}) {
		t.Errorf("the kept walk is not the one printed: %+v (%v)", document, err)
	}
	if document.Result != runtime.Pass || document.Revision != rehearsedRevision {
		t.Errorf("the kept record does not say its release passed: %+v", document)
	}
	if document.MemoryAnon == nil || *document.MemoryAnon != heldAnon || document.MemoryFile == nil || *document.MemoryFile != heldFile ||
		document.ReadyCPUUs == nil || *document.ReadyCPUUs != usedAtReady || document.MemoryPeak == nil || *document.MemoryPeak != heldAtPeak ||
		document.ReadyMs == nil || int64(*document.ReadyMs) > startedBefore.Milliseconds() {
		t.Errorf("the kept walk does not hold the web container's memory, CPU and time to ready: %+v", document)
	}
	f.before(t, planCall, "systemctl stop severino-hq-secrets.timer")
	f.before(t, migrateCall, "docker run --pull never -d")
	f.before(t, "docker volume rm --force "+rehearsedVolume, "systemctl stop severino-hq-secrets.timer")
	f.before(t, "systemctl stop severino-hq-secrets.timer", "systemctl restart "+hostcore.WebUnit)
	data, _ := os.ReadFile(f.machine.ReleasePath())
	if strings.TrimSpace(string(data)) != next {
		t.Errorf("the release is %q", data)
	}

	var web, migrate, plan string
	copied := false
	for _, call := range f.calls() {
		if !strings.HasPrefix(call, "docker run") {
			continue
		}
		// Each container the deploy runs beside the live app, the setup's
		// among them, yields it the CPU at Docker's least share; a `docker
		// exec` into one, the page walk's, runs in its cgroup.
		if !strings.Contains(call, " --cpu-shares 2 ") {
			t.Errorf("a container of the deploy competes with the live app at its weight: %s", call)
		}
		if isSetup(call) {
			continue
		}
		if !strings.Contains(call, " "+next) {
			t.Errorf("the rehearsal ran something other than the verified image: %s", call)
		}
		switch {
		case strings.HasPrefix(call, "docker run --pull never -d"):
			web = call
		case strings.HasPrefix(call, migrateCall):
			migrate = call
		case strings.HasPrefix(call, planCall):
			plan = call
		case strings.Contains(call, "source=severino-hq_severino_data,target=/src"):
			copied = strings.Contains(call, Database+"?mode=ro") &&
				strings.Contains(call, " --entrypoint ionice ") && strings.Contains(call, " "+next+" -c 3 python -c ")
		}
	}
	if live := (Web{Image: next}).Args(); slices.Contains(live, "--cpu-shares") {
		t.Errorf("the live web was given a CPU share of its own, not the default the deploy's yield to: %s", live)
	}
	if !copied {
		t.Error("production's database was not copied, read-only and in the idle IO class")
	}
	if strings.Contains(web, "severino-hq_severino_data") {
		t.Error("the rehearsal's web process was given the live database")
	}
	// HQ refuses to start, its release phase first, on a value that names
	// no holder (hq.E114); a copy keeps a file, and never reaches the signer.
	for _, call := range []string{web, migrate, plan} {
		if !strings.Contains(call, "--env SEVERINO_CLIENT_KEY=file ") || strings.Contains(call, "/run/severino-hq-sign") {
			t.Errorf("the rehearsal's container is not told its key is a file, or reaches the signer: %s", call)
		}
	}
	if strings.Contains(plan, "target=/data") || strings.Contains(plan, "--apply") {
		t.Errorf("the controller was given the database or applied: %s", plan)
	}
	if !strings.Contains(plan, filepath.Join(f.machine.Runtime, rehearsed, "plan", "connections.json")+",target=/run/secrets/controller-connections.json,readonly") {
		t.Errorf("the controller did not plan on a copy of the connections: %s", plan)
	}
	f.rehearsalLeftNothing(t)
}

// A disk without room for the copy refuses the release before anything is
// made.
func TestARehearsalNeedsRoomForItsCopy(t *testing.T) {
	f := newFakeHost(t)
	if err := f.machine.Record(running); err != nil {
		t.Fatal(err)
	}
	database, err := os.Create(filepath.Join(f.data(), Database))
	if err != nil {
		t.Fatal(err)
	}
	if err := database.Truncate(64 << 20); err != nil {
		t.Fatal(err)
	}
	database.Close()
	d, _ := newDeployer(f)
	f.rehearses(&rehearsal{})
	d.Free = func(string) (uint64, error) { return d.FreeBytes + 100<<20, nil }

	if err := d.Release(context.Background(), next); err == nil {
		t.Fatal("a release deployed with no room to rehearse it")
	}
	if f.called("docker volume create") || f.called("systemctl stop") {
		t.Error("a release with no room to rehearse went on")
	}
}

// imageRunsFromTheTree gives the image being deployed a service that runs a
// program of its tree under the shared sandbox and a widening of its own.
func (f *fakeHost) imageRunsFromTheTree(t *testing.T) {
	t.Helper()
	for name, body := range map[string]string{
		"severino-hq-example.service":                   "[Unit]\nDescription=Example\n\n[Service]\nType=oneshot\nExecStartPre=/bin/rm -f /run/example\nExecStart=" + Lib + "/deploy/bin/hq-secrets\nTimeoutStartSec=4min\nRuntimeDirectory=example\nReadWritePaths=/run/example\n",
		"severino-hq-.service.d/20-sandbox.conf":        "[Service]\nProcSubset=pid\nCapabilityBoundingSet=\nSystemCallFilter=~@privileged @resources\n",
		"severino-hq-example.service.d/30-sandbox.conf": "[Service]\nProcSubset=all\nCapabilityBoundingSet=CAP_CHOWN\n",
		"severino-hq-other.service":                     "[Service]\nExecStart=/usr/bin/docker exec example true\n",
		"../bin/hq-secrets":                             "#!/bin/sh\n",
	} {
		path := filepath.Join(f.image, "deploy", "systemd", name)
		if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, []byte(body), 0o644); err != nil {
			t.Fatal(err)
		}
	}
}

// Each program a shipped service runs from the image's tree starts once
// before anything live is held, in a transient unit no live drop-in reaches,
// under the sandbox the image's own files give that service, in the order
// systemd reads them, and with nothing of what the service runs or owns.
func TestARehearsalStartsEachProgramInItsUnitsSandbox(t *testing.T) {
	f := newFakeHost(t)
	f.active = []string{"severino-hq-secrets.timer"}
	if err := f.machine.Record(running); err != nil {
		t.Fatal(err)
	}
	f.imageRunsFromTheTree(t)
	d, _ := newDeployer(f)
	f.rehearses(&rehearsal{})

	if err := d.Release(context.Background(), next); err != nil {
		t.Fatalf("%v\n%s", err, f.out.String())
	}

	var runs []string
	for _, call := range f.calls() {
		if strings.HasPrefix(call, "systemd-run ") {
			runs = append(runs, call)
		}
	}
	if len(runs) != 1 {
		t.Fatalf("want one dry run, of the one service that runs a program of the tree:\n%s", strings.Join(runs, "\n"))
	}
	run := runs[0]
	f.before(t, "systemd-run ", "systemctl stop severino-hq-secrets.timer")
	if !strings.Contains(run, "--wait") || !strings.Contains(run, "--unit=hq-rehearsal-example.service") {
		t.Errorf("the dry run is not waited on as a unit of its own: %s", run)
	}
	program := filepath.Join(f.machine.Runtime, "severino-hq-release-tree", "deploy", "bin", "hq-secrets")
	if !strings.HasSuffix(run, " -- "+program+" dry-run") {
		t.Errorf("the dry run is not the image's program in its dry run: %s", run)
	}
	// Last, the lowest CPU weight and the idle IO class, so it yields to the
	// live app whatever its unit sets.
	order := []string{"--property=ReadWritePaths=/run/example", "--property=ProcSubset=pid", "--property=CapabilityBoundingSet=",
		"--property=SystemCallFilter=~@privileged @resources", "--property=ProcSubset=all", "--property=CapabilityBoundingSet=CAP_CHOWN",
		"--property=CPUWeight=1", "--property=IOSchedulingClass=idle"}
	at := 0
	for _, property := range order {
		i := strings.Index(run[at:], property)
		if i < 0 {
			t.Fatalf("the dry run's sandbox lacks %s, or not after what systemd reads before it: %s", property, run)
		}
		at += i + len(property)
	}
	for _, left := range []string{"ExecStart", "Type=", "TimeoutStartSec", "RuntimeDirectory", "Description"} {
		if strings.Contains(run, "--property="+left) {
			t.Errorf("the dry run was given %s: %s", left, run)
		}
	}
	f.rehearsalLeftNothing(t)
}

// A template is dry-run as each instance the release's units want, with the
// instance in its sandbox as systemd puts it in a unit file's, since a
// transient unit's settings keep their specifiers as written.
func TestATemplateIsDryRunAsEachInstanceItsReleaseWants(t *testing.T) {
	f := newFakeHost(t)
	if err := f.machine.Record(running); err != nil {
		t.Fatal(err)
	}
	f.imageRunsFromTheTree(t)
	for name, body := range map[string]string{
		"severino-hq-probe@.service":                 "[Service]\nUser=example-%i\nExecStart=" + Lib + "/deploy/bin/hq-secrets %i\n",
		"multi-user.target.d/severino-hq-probe.conf": "[Unit]\nWants=severino-hq-probe@web.service severino-hq-probe@controller.service\n",
	} {
		path := filepath.Join(f.image, "deploy", "systemd", name)
		if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, []byte(body), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	d, _ := newDeployer(f)
	f.rehearses(&rehearsal{})
	// The instance's own account starts the program, so every directory on
	// its way and the program itself are open to any account.
	tree := filepath.Join(f.machine.Runtime, "severino-hq-release-tree")
	f.on = map[string]func(){"systemd-run ": func() {
		for _, path := range []string{tree, filepath.Join(tree, "deploy"), filepath.Join(tree, "deploy", "bin"), filepath.Join(tree, "deploy", "bin", "hq-secrets")} {
			if info, err := os.Stat(path); err != nil || info.Mode().Perm()&0o001 == 0 {
				t.Errorf("%s is not open to the unit's account", path)
			}
		}
	}}

	if err := d.Release(context.Background(), next); err != nil {
		t.Fatalf("%v\n%s", err, f.out.String())
	}

	for _, instance := range []string{"web", "controller"} {
		if !slices.ContainsFunc(f.calls(), func(call string) bool {
			return strings.HasPrefix(call, "systemd-run ") && strings.Contains(call, "--unit=hq-rehearsal-probe-"+instance+".service ") &&
				strings.Contains(call, "--property=User=example-"+instance+" ")
		}) {
			t.Errorf("the template was not dry-run as its %s instance:\n%s", instance, strings.Join(f.calls(), "\n"))
		}
	}
	if slices.ContainsFunc(f.calls(), func(call string) bool { return strings.Contains(call, "%i") }) {
		t.Error("a dry run was given a specifier systemd would not put in")
	}
}

// Before its rehearsal, a release makes the accounts its units run as and
// each directory of its tmpfiles rule the host lacks, and leaves one the live
// release holds as it is: so its dry runs and its web's first start find
// them, and a release refused after leaves the live one as it ran.
func TestAReleaseMakesWhatItsUnitsNameBeforeItsRehearsal(t *testing.T) {
	f := newFakeHost(t)
	if err := f.machine.Record(running); err != nil {
		t.Fatal(err)
	}
	f.imageRunsFromTheTree(t)
	held, missing := filepath.Join(f.root, "held"), filepath.Join(f.root, "missing")
	if err := os.Mkdir(held, 0o755); err != nil {
		t.Fatal(err)
	}
	rule := "# a comment\nd " + held + " 0700 root root -\nd " + missing + " 0750 root example -\n"
	for name, body := range map[string]string{"tmpfiles/severino-hq.conf": rule, "sysusers/severino-hq.conf": "u! example - \"Example\"\n"} {
		path := filepath.Join(f.image, "deploy", name)
		if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, []byte(body), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	given := filepath.Join(f.root, "given")
	program := f.machine.Command
	f.machine.Command = func(ctx context.Context, name string, args ...string) *exec.Cmd {
		if name == "systemd-tmpfiles" {
			program(ctx, name, args...)
			return exec.CommandContext(ctx, "/bin/sh", "-c", `cat > "$1"`, "sh", given)
		}
		return program(ctx, name, args...)
	}
	d, _ := newDeployer(f)
	f.rehearses(&rehearsal{})
	f.fail = []string{"systemd-run "}

	if err := d.Release(context.Background(), next); OutcomeOf(err) != DeployNotDeployed {
		t.Fatalf("a release its sandbox refused ended %v:\n%s", err, f.out.String())
	}

	f.before(t, "systemd-sysusers "+filepath.Join(f.machine.Runtime, "severino-hq-release-tree", "deploy", "sysusers", "severino-hq.conf"), "systemd-run ")
	f.before(t, "systemd-tmpfiles --create -", "systemd-run ")
	made, _ := os.ReadFile(given)
	if !strings.Contains(string(made), missing) || strings.Contains(string(made), held) {
		t.Errorf("the tmpfiles rule was not given only what the host lacks: %q", made)
	}
}

// A program its sandbox refuses fails the rehearsal, naming the service, and
// nothing live is touched.
func TestARefusedDryRunFailsTheRehearsal(t *testing.T) {
	f := newFakeHost(t)
	f.active = []string{"severino-hq-secrets.timer"}
	if err := f.machine.Record(running); err != nil {
		t.Fatal(err)
	}
	f.imageRunsFromTheTree(t)
	d, _ := newDeployer(f)
	f.rehearses(&rehearsal{})
	f.fail = []string{"systemd-run "}

	err := d.Release(context.Background(), next)

	if err == nil || OutcomeOf(err) != DeployNotDeployed {
		t.Fatalf("a release its sandbox refused ended %v:\n%s", err, f.out.String())
	}
	if !strings.Contains(f.out.String(), "result=fail sandbox=refused-severino-hq-example ") {
		t.Errorf("the verdict does not name the refused service:\n%s", f.out.String())
	}
	if f.called("systemctl stop") {
		t.Error("a release its sandbox refused held the live units")
	}
	f.rehearsalLeftNothing(t)
}

// A walk that cannot run, or reads no page, says nothing of the release: the
// release goes on, and no walk of an earlier release is left in its place.
func TestAnUnreadWalkDeploysTheRelease(t *testing.T) {
	for _, tc := range []struct {
		name  string
		pages string
		fail  string
	}{
		{name: "the walk is cut off", fail: walkCall},
		{name: "no operator to sign in as", pages: `{"revision": "", "pages": {}, "unread": "no active operator to sign in as"}`},
		{name: "a document it cannot read", pages: "Traceback"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newFakeHost(t)
			if err := f.machine.Record(running); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(f.machine.RehearsalPagesPath(), []byte(walked), 0o600); err != nil {
				t.Fatal(err)
			}
			d, _ := newDeployer(f)
			f.rehearses(&rehearsal{pages: tc.pages})
			if tc.fail != "" {
				f.fail = []string{tc.fail}
			}

			if err := d.Release(context.Background(), next); err != nil {
				t.Fatalf("an unread walk refused the release: %v\n%s", err, f.out.String())
			}
			if !strings.Contains(f.out.String(), "result=pass") || !strings.Contains(f.out.String(), " pages=unread ") {
				t.Errorf("the verdict does not say the walk was unread:\n%s", f.out.String())
			}
			if data, err := os.ReadFile(f.machine.RehearsalPagesPath()); err == nil && strings.TrimSpace(string(data)) == walked {
				t.Error("the walk of an earlier release was left as this one's")
			}
		})
	}
}
