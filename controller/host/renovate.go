package host

import (
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/joeseverino/severino-hq/controller/api"
	"github.com/joeseverino/severino-hq/controller/internal/atomicfile"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// Where the Renovate container finds what it is given, and the layout of the
// image it runs (ghcr.io/renovatebot/renovate, tools/docker/Dockerfile).
const (
	// renovateUser is the image's own account, USER 12021, the containerbase
	// user its tools are installed for.
	renovateUser   = "12021"
	renovateConfig = "/run/renovate/config.json"
	// renovateReports is where the run writes its report (reportType file,
	// lib/instrumentation/reporting.ts exportStats): a directory of this
	// run's own, the image's account's, and the one host path it may write.
	renovateReports = "/run/renovate/report"
	reportName      = "report.json"
	// reportLimit is far more than one owner's report: each repository's
	// branches and the package files Renovate extracted.
	reportLimit = 32 << 20
	// renovateCache is the cache directory the image makes for every account
	// ("/runner/cache is an alternative cache directory used in both Docker
	// and microVMs"); Renovate's containerbaseDir defaults beneath it, so
	// tool downloads persist with it.
	renovateCache = "/runner/cache"
	// RenovateOwnerBound is the longest one owner's run is given, short of
	// its token's own expiry, which bounds it first.
	RenovateOwnerBound = 45 * time.Minute
	// renovateLogLimit is the size at which the log starts afresh, keeping
	// one generation before it.
	renovateLogLimit = 64 << 20
)

// Renovator runs the spooled dependency handoff: Renovate once per owner, in
// a container that holds that owner's token and nothing of the host's.
type Renovator struct {
	*Machine
	// Spool is RenovateSpool on a host; Outcome is DependencyRunFile.
	Spool, Outcome string
	// OwnerBound is RenovateOwnerBound on a host.
	OwnerBound time.Duration
	Now        func() time.Time
}

// DependencyRunV1 is the version of DependencyRun root writes.
const DependencyRunV1 = 1

// DependencyRun is the outcome root gives the next controller pass, and the
// one shape that pass reads it in (providers/github_dependency_run.go).
type DependencyRun struct {
	Version    int        `json:"version"`
	StartedAt  time.Time  `json:"started_at"`
	FinishedAt time.Time  `json:"finished_at"`
	Runs       []OwnerRun `json:"runs"`
}

// OwnerRun is how one owner's run ended: ok, failed or timeout, and each
// branch its report names.
type OwnerRun struct {
	Owner        string           `json:"owner"`
	Repositories []string         `json:"repositories"`
	ExitCode     int              `json:"exit_code"`
	Outcome      string           `json:"outcome"`
	Branches     []runtime.Branch `json:"branches"`
}

// renovateReport is the part of Renovate's report a run's outcome keeps
// (lib/instrumentation/types.ts Report, each branch's result as
// lib/util/cache/repository/types.ts BranchCache holds it, and its upgrades as
// filterDependencyDashboardData leaves them); the rest is left unread.
type renovateReport struct {
	Repositories map[string]struct {
		Branches []struct {
			BranchName string `json:"branchName"`
			PrNo       *int   `json:"prNo"`
			Result     string `json:"result"`
			Upgrades   []struct {
				Datasource  string `json:"datasource"`
				PackageFile string `json:"packageFile"`
				DepName     string `json:"depName"`
				NewValue    string `json:"newValue"`
				NewDigest   string `json:"newDigest"`
				UpdateType  string `json:"updateType"`
			} `json:"upgrades"`
		} `json:"branches"`
	} `json:"repositories"`
}

// dockerDatasource is the datasource of every image Renovate looks up
// (lib/modules/datasource/docker).
const dockerDatasource = "docker"

var (
	// A result as Renovate words one (lib/workers/types.ts BranchResult).
	resultShape = api.MustPattern("Branch", "properties", "result")
	// A package file: a path in the repository, never above it.
	fileShape = regexp.MustCompile(`^[A-Za-z0-9_.][A-Za-z0-9_./ -]{0,254}$`)
	// Each field of an upgrade as the record holds it, by its name there.
	upgradeShapes = []struct {
		field string
		shape *regexp.Regexp
		value func(runtime.Upgrade) string
	}{
		{"image", api.MustPattern("Upgrade", "properties", "image"), func(u runtime.Upgrade) string { return u.Image }},
		{"tag", api.MustPattern("Upgrade", "properties", "tag"), func(u runtime.Upgrade) string { return u.Tag }},
		{"digest", api.MustPattern("Upgrade", "properties", "digest"), func(u runtime.Upgrade) string { return u.Digest }},
		{"update_type", api.MustPattern("Upgrade", "properties", "update_type"), func(u runtime.Upgrade) string { return u.UpdateType }},
	}
)

// reportLimits bound what one run's outcome keeps of its report.
const (
	branchesKept = 500
	upgradesKept = 20
)

// Run claims the spooled handoff, runs it, and records the outcome. Nothing
// spooled is nothing to do. The handoff and every environment file are gone
// when it returns, however it ends; a run killed before that leaves them for
// the next to remove.
func (r *Renovator) Run(ctx context.Context) error {
	work, data, err := r.claim()
	if work != "" {
		defer os.RemoveAll(work)
	}
	if err != nil || data == nil {
		return err
	}
	handoff, err := ParseHandoff(data)
	if err != nil {
		return fmt.Errorf("the spooled handoff: %w", err)
	}
	pin, err := os.ReadFile(filepath.Join(r.Lib, "deploy", "renovate", "image"))
	if err != nil {
		return err
	}
	image, err := Pinned(strings.TrimSpace(string(pin)))
	if err != nil {
		return err
	}
	if err := renovateEgress.confine(ctx, r.Machine); err != nil {
		return err
	}
	log, err := r.openLog()
	if err != nil {
		return err
	}
	defer log.Close()

	r.pull(ctx, image, log)
	outcome := DependencyRun{Version: DependencyRunV1, StartedAt: r.Now().UTC(), Runs: []OwnerRun{}}
	for i, run := range handoff.Runs {
		outcome.Runs = append(outcome.Runs, r.runOwner(ctx, work, strconv.Itoa(i), image, log, run))
	}
	outcome.FinishedAt = r.Now().UTC()
	return r.record(outcome)
}

// pull has docker fetch image, a digest the release pins, where the host does
// not hold it: no container fetches its own. One that cannot be fetched is in
// the log, and each owner's run then records that it failed.
func (r *Renovator) pull(ctx context.Context, image string, log io.Writer) {
	if r.Command(ctx, "docker", "image", "inspect", "--format", "{{.Id}}", image).Run() == nil {
		return
	}
	ctx, cancel := context.WithTimeout(ctx, r.OwnerBound)
	defer cancel()
	command := r.Command(ctx, "docker", "pull", "--quiet", image)
	command.Stdout, command.Stderr = log, log
	if err := command.Run(); err != nil {
		fmt.Fprintf(log, "%s the image was not pulled: %v\n", r.Now().UTC().Format(time.RFC3339), err)
	}
}

// claim moves the spooled handoff into a directory of this run's, so one
// arriving meanwhile waits for the next. What an earlier run left is removed:
// the unit runs one at a time.
func (r *Renovator) claim() (string, []byte, error) {
	left, _ := filepath.Glob(filepath.Join(r.Spool, "run.*"))
	for _, dir := range left {
		os.RemoveAll(dir)
	}
	work, err := os.MkdirTemp(r.Spool, "run.")
	if err != nil {
		return "", nil, err
	}
	claimed := filepath.Join(work, SpoolName)
	if err := os.Rename(filepath.Join(r.Spool, SpoolName), claimed); err != nil {
		if errors.Is(err, os.ErrNotExist) {
			err = nil
		}
		return work, nil, err
	}
	data, err := os.ReadFile(claimed)
	return work, data, err
}

// runOwner runs Renovate over one owner's repositories, until it ends, its
// token expires, or the bound passes.
func (r *Renovator) runOwner(ctx context.Context, work, at, image string, log io.Writer, run HandoffRun) OwnerRun {
	result := OwnerRun{Owner: run.Owner, Repositories: run.Repositories, ExitCode: -1, Outcome: "timeout", Branches: []runtime.Branch{}}
	deadline := r.Now().Add(r.OwnerBound)
	if run.ExpiresAt.Before(deadline) {
		deadline = run.ExpiresAt
	}
	if !deadline.After(r.Now()) {
		fmt.Fprintf(log, "%s %s: its token expired before its turn\n", r.Now().UTC().Format(time.RFC3339), run.Owner)
		return result
	}
	env, reports := filepath.Join(work, at+".env"), filepath.Join(work, at+".report")
	defer os.Remove(env)
	defer os.RemoveAll(reports)
	if err := r.prepare(env, reports, run); err != nil {
		result.Outcome = "failed"
		fmt.Fprintf(log, "%s %s: %v\n", r.Now().UTC().Format(time.RFC3339), run.Owner, err)
		return result
	}
	own := r.beginRun()
	defer own.end()
	runCtx, cancel := context.WithDeadline(ctx, deadline)
	defer cancel()
	fmt.Fprintf(log, "%s %s: %d repositories\n", r.Now().UTC().Format(time.RFC3339), run.Owner, len(run.Repositories))
	err := r.launch(runCtx, r.renovate(image, env, reports, run.Owner, own), log, log)
	var exit *exec.ExitError
	switch {
	case err == nil:
		result.ExitCode = 0
	case errors.As(err, &exit):
		result.ExitCode = exit.ExitCode()
	}
	switch {
	case runCtx.Err() != nil:
		if !errors.Is(runCtx.Err(), context.DeadlineExceeded) {
			result.Outcome = "failed"
		}
	case err == nil:
		result.Outcome = "ok"
	default:
		result.Outcome = "failed"
	}
	// Whatever the run's end, the report it wrote says what became of each
	// branch it reached.
	result.Branches = readReport(reports, run.Repositories, log)
	fmt.Fprintf(log, "%s %s: %s, exit %d\n", r.Now().UTC().Format(time.RFC3339), run.Owner, result.Outcome, result.ExitCode)
	return result
}

// prepare writes the run's environment file, root's to read, and makes its
// report directory, inside the run's own directory, which nobody but root
// enters. The container's account may make a file in it and never list it
// or remove root's, and root reads the file it makes as any other, since a
// run's unit holds no capability to override a file's mode (01733: sticky,
// writable and searchable by others). A run that names branches
// has Renovate open them in its one repository (checkedBranches, read from
// RENOVATE_CHECKED_BRANCHES as JSON: lib/workers/global/config/parse/env.ts).
func (r *Renovator) prepare(env, reports string, run HandoffRun) error {
	body := "RENOVATE_TOKEN=" + run.Token.Reveal() + "\nRENOVATE_REPOSITORIES=" + strings.Join(run.Repositories, ",") + "\n"
	if len(run.Branches) > 0 {
		branches, err := json.Marshal(run.Branches)
		if err != nil {
			return err
		}
		body += "RENOVATE_CHECKED_BRANCHES=" + string(branches) + "\n"
	}
	if err := os.WriteFile(env, []byte(body), 0o400); err != nil {
		return err
	}
	if err := os.Mkdir(reports, 0o700); err != nil {
		return err
	}
	return os.Chmod(reports, 0o1733) //nolint:gosec // G302: the container's account writes its report here, as the comment above says
}

// readReport is each branch of repositories that the report in reports
// names, as far as each has the shape the record holds; none when there is
// no report. The container wrote it, so it is read as untrusted: a regular
// file with one name, bounded, and only what fits each field's shape is kept.
// An upgrade out of shape is left out alone, and the log names its field.
func readReport(reports string, repositories []string, log io.Writer) []runtime.Branch {
	found := []runtime.Branch{}
	root, err := os.OpenRoot(reports)
	if err != nil {
		return found
	}
	defer root.Close()
	data, err := readUntrusted(root, reportName, reportLimit)
	if err != nil {
		if !errors.Is(err, os.ErrNotExist) {
			fmt.Fprintf(log, "the run's report was not read: %v\n", err)
		}
		return found
	}
	var report renovateReport
	if err := json.Unmarshal(data, &report); err != nil {
		fmt.Fprintln(log, "the run's report is not Renovate's report")
		return found
	}
	for _, repository := range repositories {
		for named, each := range report.Repositories {
			if !strings.EqualFold(named, repository) {
				continue
			}
			for _, branch := range each.Branches {
				if len(found) == branchesKept || !branchShape.MatchString(branch.BranchName) || strings.Contains(branch.BranchName, "..") || !resultShape.MatchString(branch.Result) {
					continue
				}
				kept := runtime.Branch{Repository: repository, Branch: branch.BranchName, Result: branch.Result, Upgrades: []runtime.Upgrade{}}
				if branch.PrNo != nil && *branch.PrNo > 0 {
					kept.PullRequest = branch.PrNo
				}
				// An upgrade of another datasource moves no image.
				for _, upgrade := range branch.Upgrades {
					read := runtime.Upgrade{File: upgrade.PackageFile, Image: upgrade.DepName, Tag: upgrade.NewValue, Digest: upgrade.NewDigest, UpdateType: upgrade.UpdateType}
					if len(kept.Upgrades) == upgradesKept || upgrade.Datasource != dockerDatasource || slices.Contains(kept.Upgrades, read) {
						continue
					}
					if field := unshaped(read); field != "" {
						fmt.Fprintf(log, "an upgrade of %s in %s is left out: its %s is not one HQ holds\n", branch.BranchName, repository, field)
						continue
					}
					kept.Upgrades = append(kept.Upgrades, read)
				}
				found = append(found, kept)
			}
		}
	}
	return found
}

// unshaped is the first field of upgrade out of the shape the record holds, "" for none.
func unshaped(upgrade runtime.Upgrade) string {
	if !fileShape.MatchString(upgrade.File) || strings.Contains(upgrade.File, "..") {
		return "file"
	}
	for _, each := range upgradeShapes {
		if !each.shape.MatchString(each.value(upgrade)) {
			return each.field
		}
	}
	return ""
}

// renovateLimits bound Renovate and the package managers it runs. The smallest
// runner Mend hosts it on has 3 GB beside its disk (docs/usage/mend-hosted/
// overview.md), and the clones and caches in its scratch are memory here.
var renovateLimits = limits{memory: "4g", processes: 512}

// renovate is the container one owner's run is: its own network, from which
// the egress table lets it reach public addresses alone (never the host, the
// LAN, the tailnet or another container), and nothing of the host's but the
// global configuration and the run's own report directory. Its token,
// repositories and branches arrive in the environment file, which docker
// reads.
//
// What it writes is wiped when the run ends, but for the cache. Renovate
// keeps its repositories and cache under baseDir, /tmp/renovate by default;
// containerbase installs a run's tools into /opt/containerbase (ROOT_DIR,
// utils/v2/overrides.sh) and the user's home, and keeps its state in
// /tmp/containerbase. The two tool trees are the container's own volumes, so
// every run starts from the image's own tools and nothing a run installs
// reaches the next.
func (r *Renovator) renovate(image, envFile, reports, owner string, own ownRun) container {
	return container{
		name: "severino-hq-renovate-" + rand.Text(), image: image, label: own.label(),
		user: renovateUser, network: RenovateNetwork, limits: renovateLimits,
		scratch: "4g", scratchRuns: true,
		mounts: []mount{
			volume("", "/opt/containerbase"),
			volume("", "/home/ubuntu"),
			volume(RenovateCacheVolume(owner), renovateCache),
			readOnly(filepath.Join(r.Lib, "deploy", "renovate", "config.json"), renovateConfig),
			writable(reports, renovateReports),
		},
		envFile: envFile,
		env: []string{
			"RENOVATE_CONFIG_FILE=" + renovateConfig,
			"RENOVATE_CACHE_DIR=" + renovateCache,
			"RENOVATE_REPORT_TYPE=file",
			"RENOVATE_REPORT_PATH=" + renovateReports + "/" + reportName,
		},
	}
}

// RenovateCacheVolume is one owner's cache: what Renovate keeps of one
// owner's repositories is never mounted into another's run.
func RenovateCacheVolume(owner string) string {
	return "severino-hq-renovate-cache-" + strings.ToLower(owner)
}

// openLog is Renovate's log, root's alone and kept on the host: it names
// repositories and what changed in them.
func (r *Renovator) openLog() (*os.File, error) {
	if err := os.MkdirAll(r.LogDir, 0o700); err != nil {
		return nil, err
	}
	path := filepath.Join(r.LogDir, "renovate.log")
	if info, err := os.Lstat(path); err == nil && info.Size() > renovateLogLimit {
		// A log that cannot rotate keeps growing; the run still logs.
		_ = os.Rename(path, path+".1")
	}
	return os.OpenFile(path, os.O_WRONLY|os.O_APPEND|os.O_CREATE, 0o600)
}

// record writes the outcome where the next controller pass is given it.
func (r *Renovator) record(outcome DependencyRun) error {
	data, err := json.Marshal(outcome)
	if err != nil {
		return err
	}
	if err := ownDirectory(filepath.Dir(r.Outcome)); err != nil {
		return err
	}
	return atomicfile.WriteFile(r.Outcome, data, 0o600)
}
