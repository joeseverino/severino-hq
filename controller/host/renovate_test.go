package host

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"regexp"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/joeseverino/severino-hq/controller/host/hosttest"
	"github.com/joeseverino/severino-hq/controller/internal/secret"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

const exampleImage = "ghcr.io/renovatebot/renovate:1.2.3@sha256:" + "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

// renovation is a host with the pinned image; whatever a run does, its spool
// ends empty: no handoff, claimed copy or environment file.
type renovation struct {
	f *fakeHost
	r *Renovator
	// renovate is what Renovate does in its container.
	renovate func(hosttest.Call) error
}

func newRenovation(t *testing.T) *renovation {
	t.Helper()
	f := newFakeHost(t)
	put(t, filepath.Join(f.machine.Lib, "deploy", "renovate", "image"), exampleImage+"\n")
	put(t, filepath.Join(f.machine.Lib, "deploy", "renovate", "config.json"), "{}\n")
	f.images[exampleImage] = true
	v := &renovation{f: f, renovate: func(hosttest.Call) error { return nil }, r: &Renovator{
		Machine:    f.machine,
		Spool:      filepath.Join(f.root, "spool"),
		Outcome:    filepath.Join(f.root, "state", "renovate", "dependency-run.json"),
		OwnerBound: time.Hour,
		Now:        time.Now,
	}}
	if err := os.Mkdir(v.r.Spool, 0o700); err != nil {
		t.Fatal(err)
	}
	f.Over(func(c hosttest.Call) (bool, error) {
		if !c.Is("docker run ") {
			return false, nil
		}
		f.keep(c.Args[1:])
		return true, v.renovate(c)
	})
	t.Cleanup(func() {
		if left, _ := os.ReadDir(v.r.Spool); len(left) != 0 {
			t.Errorf("a run left %v", left)
		}
	})
	return v
}

func (v *renovation) spool(t *testing.T, runs ...HandoffRun) {
	t.Helper()
	if err := spool(v.r.Spool, Handoff{Version: 1, Runs: runs}); err != nil {
		t.Fatal(err)
	}
}

func exampleRun(owner string) HandoffRun {
	return HandoffRun{Owner: owner, Repositories: []string{owner + "/app"}, Token: secret.New(exampleToken), ExpiresAt: time.Now().Add(50 * time.Minute)}
}

// outcome is the run's records as the next pass is given them.
func (v *renovation) outcome(t *testing.T) []runtime.GitHubDependencyRunRecord {
	t.Helper()
	records, err := readDocument[runtime.GitHubDependencyRunRecord]("the outcome", v.r.Outcome)
	if err != nil {
		t.Fatal(err)
	}
	for _, record := range records {
		if record.StartedAt == "" || record.FinishedAt < record.StartedAt || record.ExitCode == nil {
			t.Errorf("recorded %+v", record)
		}
	}
	return records
}

// Each owner's run is given its own token, in a file root alone reads, and
// no other's.
func TestEachOwnerRunsWithItsOwnToken(t *testing.T) {
	v := newRenovation(t)
	other := exampleRun("example-org")
	other.Token = secret.New("ghs_othertokenvalue")
	v.spool(t, exampleRun("example"), other)

	if err := v.r.Run(context.Background()); err != nil {
		t.Fatal(err)
	}

	if len(v.f.ran) != 2 {
		t.Fatalf("ran %d times", len(v.f.ran))
	}
	outcome := v.outcome(t)
	for i, owner := range []string{"example", "example-org"} {
		token := []string{exampleToken, "ghs_othertokenvalue"}[i]
		if got := v.f.ran[i].files["--env-file"]; got != "RENOVATE_TOKEN="+token+"\nRENOVATE_REPOSITORIES="+owner+"/app\n" {
			t.Errorf("%s's environment file is %q", owner, got)
		}
		if run := outcome[i]; run.Owner != owner || run.Outcome != "ok" || *run.ExitCode != 0 || !slices.Equal(run.Repositories, []string{owner + "/app"}) {
			t.Errorf("recorded %+v", run)
		}
	}
	if log := text(filepath.Join(v.r.LogDir, "renovate.log")); !strings.Contains(log, "example-org") || strings.Contains(log, exampleToken) {
		t.Errorf("log %q", log)
	}
}

// However an owner's run ends it is recorded, with Renovate's own output in
// the host's log, and one that outlives its token is stopped, its container
// removed.
func TestEachWayARunEndsIsRecorded(t *testing.T) {
	for name, c := range map[string]struct {
		arrange func(v *renovation, run *HandoffRun)
		outcome string
		code    int
		ran     int
		logged  string
	}{
		"Renovate fails": {func(v *renovation, _ *HandoffRun) {
			v.renovate = func(c hosttest.Call) error { return c.Exits(3, "", "renovate failed\n") }
		}, "failed", 3, 1, "renovate failed"},
		"its image cannot be fetched": {func(v *renovation, _ *HandoffRun) {
			delete(v.f.images, exampleImage)
			v.f.fail = []string{"docker pull --quiet " + exampleImage}
			v.renovate = func(c hosttest.Call) error {
				if !v.f.called(v.f.fail[0]) {
					v.f.t.Error("an owner runs before the image is asked for")
				}
				return c.Exits(125, "", "")
			}
		}, "failed", 125, 1, "the image was not pulled"},
		"it outlives its bound": {func(v *renovation, _ *HandoffRun) {
			v.r.OwnerBound, v.renovate = 50*time.Millisecond, hosttest.Call.Hangs
		}, "timeout", 1, 1, ""},
		"its token expired before its turn": {func(_ *renovation, run *HandoffRun) {
			run.ExpiresAt = time.Now().Add(-time.Second)
		}, "timeout", -1, 0, ""},
	} {
		t.Run(name, func(t *testing.T) {
			v := newRenovation(t)
			run := exampleRun("example")
			c.arrange(v, &run)
			v.spool(t, run)

			if err := v.r.Run(context.Background()); err != nil {
				t.Fatal(err)
			}

			if got := v.outcome(t); len(got) != 1 || got[0].Outcome != c.outcome || *got[0].ExitCode != c.code || len(v.f.ran) != c.ran {
				t.Errorf("ran %d times, recorded %+v (%d)", len(v.f.ran), got, *got[0].ExitCode)
			}
			if c.outcome == "timeout" && c.ran == 1 && !v.f.called("docker rm --force --volumes "+value(v.f.ran[0].args, "--name")) {
				t.Errorf("the container was not removed: %q", v.f.Lines())
			}
			if log := text(filepath.Join(v.r.LogDir, "renovate.log")); !strings.Contains(log, c.logged) {
				t.Errorf("log %q", log)
			}
		})
	}
}

// Open PR's run names one repository and has Renovate open its branches as
// if their boxes were ticked; the report the run writes gives the outcome
// each branch of that repository: its result, its pull request, and each
// image it moves with the tag and digest it moves to. A branch that is not a
// branch's shape, or an upgrade that moves no image or none HQ can hold, is
// left out, the last with a line in the log saying which field.
//
// The report is testdata/renovate-report-45.json: a lookup Renovate 45.30.1
// ran, with the branches a full run keeps of its updates.
func TestARunsOutcomeCarriesEachBranchItsReportNames(t *testing.T) {
	v := newRenovation(t)
	report := text(filepath.Join("testdata", "renovate-report-45.json"))
	for _, branch := range []string{
		`{"branchName":"renovate/../escape","result":"pr-created","prNo":9,"upgrades":[]}`,
		`{"branchName":"renovate/odd","result":"Not A Result","prNo":null,"upgrades":[]}`,
		`{"branchName":"renovate/mixed","result":"needs-approval","prNo":null,"upgrades":[` +
			`{"datasource":"github-tags","depName":"actions/checkout","newValue":"v5","packageFile":".github/workflows/ci.yml","updateType":"major"},` +
			`{"datasource":"docker","depName":"${IMAGE}","newValue":"2","packageFile":"apps/db/compose.yaml","updateType":"major"},` +
			`{"datasource":"docker","depName":"example/cache","newValue":"7","packageFile":"apps/db/compose.yaml","updateType":"major"}]}`,
	} {
		report = strings.Replace(report, `"branches": [`, `"branches": [`+branch+",", 1)
	}
	v.renovate = func(c hosttest.Call) error {
		for _, arg := range c.Args {
			if dir, target, ok := bind(arg); ok && target == renovateReports {
				put(t, filepath.Join(dir, reportName), report)
			}
		}
		return nil
	}
	run := exampleRun("example")
	run.Branches = []string{"renovate/postgres-16.x"}
	v.spool(t, run)

	if err := v.r.Run(context.Background()); err != nil {
		t.Fatal(err)
	}

	if got := v.f.ran[0].files["--env-file"]; !strings.HasSuffix(got, "\nRENOVATE_CHECKED_BRANCHES=[\"renovate/postgres-16.x\"]\n") {
		t.Errorf("environment %q", got)
	}
	want := []runtime.Branch{
		{Repository: "example/app", Branch: "renovate/mixed", Result: "needs-approval", Upgrades: []runtime.Upgrade{{File: "apps/db/compose.yaml", Image: "example/cache", Tag: "7", UpdateType: "major"}}},
		{Repository: "example/app", Branch: "renovate/postgres-16.x", Result: "pr-created", PullRequest: new(52), Upgrades: []runtime.Upgrade{{File: "apps/db/compose.yaml", Image: "postgres", Tag: "16.16", Digest: "sha256:ce81150802644ddfac1db4da9e63be6f2a3818aa6ee98a7a28838aeea65dc37a", UpdateType: "minor"}}},
		{Repository: "example/app", Branch: "renovate/postgres-19.x", Result: "not-scheduled", Upgrades: []runtime.Upgrade{{File: "apps/db/compose.yaml", Image: "postgres", Tag: "19.0", Digest: "sha256:4ea94de574c17f0372722806c949757050fbb1cd7648410fe45d6bba275cc00e", UpdateType: "major"}}},
	}
	if got := v.outcome(t)[0].Branches; !reflect.DeepEqual(got, want) {
		t.Errorf("branches\n%+v\nwant\n%+v", got, want)
	}
	if log := text(filepath.Join(v.r.LogDir, "renovate.log")); !strings.Contains(log, "an upgrade of renovate/mixed in example/app is left out: its image is not one HQ holds") {
		t.Errorf("log %q", log)
	}
}

// Nothing spooled is nothing to do, but for removing what an earlier run
// that was killed left; and an image a tag could move is never run.
func TestARunWithNothingToRunDoesNothing(t *testing.T) {
	for name, unpinned := range map[string]bool{"nothing spooled": false, "an unpinned image": true} {
		t.Run(name, func(t *testing.T) {
			v := newRenovation(t)
			put(t, filepath.Join(v.r.Spool, "run.killed", "0.env"), "RENOVATE_TOKEN="+exampleToken+"\n")
			if unpinned {
				put(t, filepath.Join(v.r.Lib, "deploy", "renovate", "image"), "ghcr.io/renovatebot/renovate:latest\n")
				v.spool(t, exampleRun("example"))
			}

			if err := v.r.Run(context.Background()); (err != nil) != unpinned || len(v.f.Calls()) != 0 || exists(v.r.Outcome) {
				t.Errorf("Run returned %v and ran %v", err, v.f.Calls())
			}
		})
	}
}

// The shipped pin and configuration are what the run reads: a digest-pinned
// image, and a configuration that allows every command HQ's own repository
// configuration runs and names no repository of its own.
func TestTheShippedRenovateFilesAreWhatARunNeeds(t *testing.T) {
	deploy := filepath.Join("..", "..", "deploy", "renovate")
	if _, err := Pinned(strings.TrimSpace(text(filepath.Join(deploy, "image")))); err != nil {
		t.Error(err)
	}
	var global struct {
		AllowedCommands []string `json:"allowedCommands"`
		Repositories    any      `json:"repositories"`
		Autodiscover    any      `json:"autodiscover"`
	}
	if err := json.Unmarshal([]byte(text(filepath.Join(deploy, "config.json"))), &global); err != nil {
		t.Fatal(err)
	}
	if global.Repositories != nil || global.Autodiscover != nil {
		t.Error("the global configuration chooses repositories; the handoff does")
	}
	var repository struct {
		PackageRules []struct {
			PostUpgradeTasks struct {
				Commands []string `json:"commands"`
			} `json:"postUpgradeTasks"`
		} `json:"packageRules"`
	}
	if err := json.Unmarshal([]byte(text(filepath.Join("..", "..", ".github", "renovate.json"))), &repository); err != nil {
		t.Fatal(err)
	}
	for _, rule := range repository.PackageRules {
		for _, command := range rule.PostUpgradeTasks.Commands {
			if !slices.ContainsFunc(global.AllowedCommands, func(pattern string) bool { return regexp.MustCompile(pattern).MatchString(command) }) {
				t.Errorf("%q is a command the repository runs and the global configuration does not allow", command)
			}
		}
	}
}
