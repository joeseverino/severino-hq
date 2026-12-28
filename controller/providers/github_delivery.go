package providers

import (
	"cmp"
	"context"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"path"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/joeseverino/severino-hq/controller/api"
	"github.com/joeseverino/severino-hq/controller/host"
	"github.com/joeseverino/severino-hq/controller/providers/githubapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// Continuous delivery: the extensions' commit main pins runs in production.
// The running image's lock says which commit of each extension production
// runs; the repository's main says which one it pins, and GitHub which CI or
// Deploy run started after that. Each stage is worded on its own,
// so each new stage is a new reconcile and the same stage is never acted on
// twice. HQ starts nothing here: it reports each stage as a check run on the
// extension's commit, and comments once on the merged pull request once
// production runs it. The token it mints can never start a workflow.

const (
	githubCheckName = "Severino HQ · Production"
	// githubPin is where a tree pins the extensions' commit.
	githubPin = "composition/extensions.json"
	// A merge's way to production: CI composes it, then Deploy rehearses it,
	// waits for approval and hands it to the host.
	githubCI            = ".github/workflows/ci.yml"
	githubDeploy        = ".github/workflows/deploy.yml"
	githubDeliveryMark  = "<!-- severino-hq-delivery:%s -->"
	githubPipelinePage  = 20
	githubWeb           = "https://github.com"
	githubComposedImage = "the composed image"
)

// The declaration a sweep reports when none was written: the contract's
// default, which HQ's own declaration takes from the same text.
var githubMainBranch = api.MustKeyword("GitHubDeliverySpec", "properties", "branch", "default")

// A run that has not finished.
var githubPipelineRunning = map[string]bool{"queued": true, "in_progress": true, "requested": true, "pending": true}

// githubReports is what reporting delivery writes: check runs and one comment.
var (
	githubChecksRead  = githubapi.AppPermissions{Checks: githubapi.AppPermissionsChecksRead}
	githubChecksWrite = githubapi.AppPermissions{Checks: githubapi.AppPermissionsChecksWrite}
	githubPullsRead   = githubapi.AppPermissions{PullRequests: githubapi.AppPermissionsPullRequestsRead}
	githubPullsWrite  = githubapi.AppPermissions{PullRequests: githubapi.AppPermissionsPullRequestsWrite}
	githubActionsRead = githubapi.AppPermissions{Actions: githubapi.AppPermissionsActionsRead}
	githubPinRead     = githubapi.AppPermissions{Contents: githubapi.AppPermissionsContentsRead}
)

// githubRenovate is what a dependency update run's token holds, as its
// grant declares it.
var githubRenovate = func() githubapi.AppPermissions {
	permissions, err := grantPermissions(host.DependencyUpdates.Permissions)
	if err != nil {
		panic("host.DependencyUpdates names a permission GitHub does not")
	}
	return permissions
}()

// Composition is what the running image was composed from: the repository
// that delivers it, the image, and each extension.
type Composition struct {
	Repository string
	Image      string
	Extensions []runtime.AdmittedExtension
}

func (r *Registry) composition() Composition {
	return Composition{
		Repository: r.Env.SourceRepository,
		Image:      r.Env.Image,
		Extensions: r.Extensions,
	}
}

// extensionDelivery is how far one extension's pinned commit is from production.
type extensionDelivery struct {
	plugin, repository, running, pinned string
	// run is the newest CI or Deploy run that started since main pinned it.
	run *githubapi.WorkflowRun
	// unreported is HQ's check run on the running commit while it does not yet
	// say so: still open, or closed as not delivered before the new image.
	unreported *githubapi.CheckRun
}

func (e extensionDelivery) behind() bool { return e.pinned != "" && e.pinned != e.running }

func short(sha string, n int) string { return sha[:min(n, len(sha))] }

// Where a delivery behind production stands, as HQ reads it.
const (
	stageStarting = "not_started"
	stageWaiting  = "waiting"
	stageRunning  = "running"
	stageFailed   = "failed"
	// stageEnded is a Deploy run that ended without deploying: turned down by
	// its reviewer or failed, which only the deployment it recorded tells apart.
	stageEnded = "ended"
)

// stage is where the delivery stands, and in words; the check run and the
// condition follow it. A run that ended in success while production still
// reads behind is between steps: CI has not yet started its deploy, or
// production has not been read since it. One canceled made way for a newer
// merge, whose tree holds its own, so it is no failure either. So only a run
// that ended otherwise has failed, and a next step that never comes stalls in HQ.
func (e extensionDelivery) stage() (state, words string) {
	run := e.run
	if run == nil {
		return stageStarting, "No deploy has started"
	}
	which := cmp.Or(run.Name, "CI") + " run " + strconv.Itoa(run.ID)
	switch {
	case run.Status == "waiting":
		return stageWaiting, which + " is waiting for approval"
	case githubPipelineRunning[run.Status]:
		return stageRunning, which + " is running"
	}
	switch run.Conclusion {
	case "success":
		return stageRunning, which + " finished"
	case "cancelled":
		return stageStarting, which + " made way for a newer one"
	}
	// Deploy alone is dispatched; CI's runs are of a push.
	if run.Event == "workflow_dispatch" {
		return stageEnded, which + " ended without deploying it"
	}
	switch run.Conclusion {
	case "failure":
		return stageFailed, which + " failed"
	case "":
		return stageFailed, which + " ended"
	default:
		return stageFailed, which + " ended (" + strings.ReplaceAll(run.Conclusion, "_", " ") + ")"
	}
}

// says is one plugin's distance from production, as whole sentences.
func (e extensionDelivery) says() string {
	if e.behind() {
		_, words := e.stage()
		return e.plugin + ": " + short(e.pinned, 7) + " is pinned, production still runs " + short(e.running, 7) + ". " + words + "."
	}
	return e.plugin + ": " + short(e.running, 7) + " is live, not yet confirmed on GitHub."
}

func (e extensionDelivery) pending() bool { return e.behind() || e.unreported != nil }

// workflowRuns is a workflow's runs on a branch, by its file name.
func (r *Registry) workflowRuns(ctx context.Context, c githubConnection, repository, workflow string, query githubapi.ActionsListWorkflowRunsParams, scope []string) ([]githubapi.WorkflowRun, error) {
	owner, repo, err := githubRepositoryName(repository)
	if err != nil {
		return nil, err
	}
	answer, err := json200(r.githubAs(ctx, c, scope, githubActionsRead).ActionsListWorkflowRunsWithResponse(ctx, owner, repo, path.Base(workflow), &query))
	return answer.WorkflowRuns, err
}

// checkRun is HQ's latest check run on a commit, or nil.
func (r *Registry) checkRun(ctx context.Context, c githubConnection, repository, sha string) (*githubapi.CheckRun, error) {
	owner, repo, err := githubRepositoryName(repository)
	if err != nil {
		return nil, err
	}
	app, _ := strconv.Atoi(c.appID)
	query := githubapi.ChecksListForRefParams{CheckName: new(githubCheckName), AppID: new(app), Filter: new(githubapi.ChecksListForRefParamsFilterLatest)}
	answer, err := json200(r.githubAs(ctx, c, []string{repository}, githubChecksRead).ChecksListForRefWithResponse(ctx, owner, repo, sha, &query))
	if err != nil || len(answer.CheckRuns) == 0 {
		return nil, err
	}
	return &answer.CheckRuns[0], nil
}

// createdLater is whether a was created after b: by the moment each was
// created, and by run number where the moments are equal or do not read.
func createdLater(a, b *githubapi.WorkflowRun) bool {
	at, errA := time.Parse(time.RFC3339, a.CreatedAt)
	bt, errB := time.Parse(time.RFC3339, b.CreatedAt)
	if errA == nil && errB == nil && !at.Equal(bt) {
		return at.After(bt)
	}
	return a.ID > b.ID
}

// newestRun is the run created last among those keep admits, wherever the
// listing put it: the order of a listing is never read.
func newestRun(runs []githubapi.WorkflowRun, keep func(*githubapi.WorkflowRun) bool) *githubapi.WorkflowRun {
	var newest *githubapi.WorkflowRun
	for i := range runs {
		run := &runs[i]
		if keep != nil && !keep(run) {
			continue
		}
		if newest == nil || createdLater(run, newest) {
			newest = run
		}
	}
	return newest
}

// runAfter is the newest run created at or after since. A run whose time does
// not read is kept; a since that does not read matches none.
func runAfter(runs []githubapi.WorkflowRun, since string) *githubapi.WorkflowRun {
	start, err := time.Parse(time.RFC3339, since)
	if err != nil {
		return nil
	}
	return newestRun(runs, func(run *githubapi.WorkflowRun) bool {
		created, err := time.Parse(time.RFC3339, run.CreatedAt)
		return err != nil || !created.Before(start)
	})
}

// pinned is the extensions' commit the branch pins, "" for none, and when it
// came to: the date of the last commit that moved the pin.
func (r *Registry) pinned(ctx context.Context, c githubConnection, spec runtime.GitHubDeliverySpec) (commit, since string, err error) {
	owner, repo, err := githubRepositoryName(spec.Repository)
	if err != nil {
		return "", "", err
	}
	read := r.githubAs(ctx, c, []string{spec.Repository}, githubPinRead)
	moved, err := json200(read.ReposListCommitsWithResponse(ctx, owner, repo, &githubapi.ReposListCommitsParams{Sha: new(spec.Branch), Path: new(githubPin), PerPage: new(1)}))
	if err != nil || len(moved) == 0 {
		return "", "", err
	}
	file, err := json200(read.ReposGetContentWithResponse(ctx, owner, repo, githubPin, &githubapi.ReposGetContentParams{Ref: &moved[0].Sha}))
	if err != nil {
		return "", "", err
	}
	content, err := base64.StdEncoding.DecodeString(strings.ReplaceAll(file.Content, "\n", ""))
	if err != nil {
		return "", "", err
	}
	var pin struct {
		Commit string `json:"commit"`
	}
	if err := json.Unmarshal(content, &pin); err != nil {
		return "", "", fmt.Errorf("%s does not read as a pin", githubPin)
	}
	return pin.Commit, moved[0].Commit.Committer.Date, nil
}

// delivery is every extension, with how far the pinned commit is from production.
func (r *Registry) delivery(ctx context.Context, c githubConnection, spec runtime.GitHubDeliverySpec) ([]extensionDelivery, error) {
	composed := r.composition()
	if len(composed.Extensions) == 0 {
		return []extensionDelivery{}, nil
	}
	pin, since, err := r.pinned(ctx, c, spec)
	if err != nil {
		return nil, err
	}
	var run *githubapi.WorkflowRun
	if slices.ContainsFunc(composed.Extensions, func(each runtime.AdmittedExtension) bool { return pin != "" && each.SourceCommit != pin }) {
		pipeline, err := r.pipelineRuns(ctx, c, spec)
		if err != nil {
			return nil, err
		}
		run = runAfter(pipeline, since)
	}
	settled := []extensionDelivery{}
	for _, extension := range composed.Extensions {
		found := extensionDelivery{plugin: extension.Plugin, repository: extension.SourceRepository, running: extension.SourceCommit, pinned: pin}
		if found.behind() {
			found.run = run
			settled = append(settled, found)
			continue
		}
		check, err := r.checkRun(ctx, c, found.repository, found.running)
		if err != nil {
			return nil, err
		}
		if check != nil && check.Conclusion != "success" {
			found.unreported = check
		}
		settled = append(settled, found)
	}
	return settled, nil
}

// pipelineRuns is CI's and Deploy's recent runs on the branch: a merge is one
// until it is composed, then the other until it is live.
func (r *Registry) pipelineRuns(ctx context.Context, c githubConnection, spec runtime.GitHubDeliverySpec) ([]githubapi.WorkflowRun, error) {
	found := []githubapi.WorkflowRun{}
	for _, workflow := range []string{githubCI, githubDeploy} {
		runs, err := r.workflowRuns(ctx, c, spec.Repository, workflow,
			githubapi.ActionsListWorkflowRunsParams{Branch: new(spec.Branch), PerPage: new(githubPipelinePage)}, []string{spec.Repository})
		if err != nil {
			return nil, err
		}
		// A fork's pull request may come from a branch of the same name.
		found = append(found, slices.DeleteFunc(runs, func(run githubapi.WorkflowRun) bool { return run.Event == "pull_request" })...)
	}
	return found, nil
}

// production is the contract's word for current, or what stands between
// production and it.
func production(extensions []extensionDelivery) string {
	pending := []string{}
	for _, extension := range extensions {
		if extension.pending() {
			pending = append(pending, extension.says())
		}
	}
	if len(pending) == 0 {
		return string(runtime.GitHubDeliveryProductionCurrent)
	}
	return strings.Join(pending, " ")
}

func deliveryRecord(spec runtime.GitHubDeliverySpec, extensions []extensionDelivery) runtime.GitHubDeliveryRecord {
	record := runtime.GitHubDeliveryRecord{Repository: spec.Repository, Branch: spec.Branch, Production: production(extensions), Extensions: []runtime.DeliveredExtension{}}
	for _, extension := range extensions {
		stage, state := "live", ""
		if extension.behind() {
			state, stage = extension.stage()
		}
		runURL := ""
		if extension.run != nil {
			runURL = extension.run.HTMLURL
		}
		record.Extensions = append(record.Extensions, runtime.DeliveredExtension{
			Plugin: extension.plugin, Running: extension.running, Pinned: extension.pinned, Stage: stage, StageState: said(state), RunURL: runURL,
		})
	}
	return record
}

// githubDeliveryInventory is the host's delivery record, when the image says
// which repository delivers it.
func (r *Registry) githubDeliveryInventory(ctx context.Context) ([]runtime.GitHubDeliveryRecord, error) {
	repository := r.composition().Repository
	if repository == "" {
		return []runtime.GitHubDeliveryRecord{}, nil
	}
	c, err := r.githubConnection("")
	if err != nil {
		return nil, err
	}
	spec := runtime.GitHubDeliverySpec{Repository: repository, Branch: githubMainBranch, Production: runtime.GitHubDeliveryProductionCurrent}
	extensions, err := r.delivery(ctx, c, spec)
	if err != nil {
		return nil, err
	}
	return []runtime.GitHubDeliveryRecord{deliveryRecord(spec, extensions)}, nil
}

// githubCheckReport is the check run for one extension's pinned or live commit.
type githubCheckReport struct {
	Status, Conclusion, Title, Summary, DetailsURL, ExternalID string
}

func checkReport(extension extensionDelivery, spec runtime.GitHubDeliverySpec, image string) githubCheckReport {
	if !extension.behind() {
		return githubCheckReport{Status: "completed", Conclusion: "success", Title: "Live in production",
			Summary: "Production runs `" + short(extension.running, 12) + "` in `" + cmp.Or(image, githubComposedImage) + "`."}
	}
	run := extension.run
	if run == nil {
		return githubCheckReport{Status: "queued", DetailsURL: githubWeb + "/" + spec.Repository + "/actions/workflows/" + path.Base(githubDeploy),
			Title: "Waiting for its deploy", Summary: "The host's main pins it. CI composes it, then its deploy waits for approval."}
	}
	state, words := extension.stage()
	report := githubCheckReport{DetailsURL: run.HTMLURL, ExternalID: strconv.Itoa(run.ID), Summary: words}
	if report.DetailsURL == "" {
		report.DetailsURL = githubWeb + "/" + spec.Repository + "/actions/workflows/" + path.Base(githubDeploy)
	}
	switch state {
	case stageStarting:
		report.Status, report.Title = "queued", "Waiting for its deploy"
	case stageWaiting:
		report.Status, report.Title = "in_progress", "Waiting for deploy approval"
	case stageRunning:
		report.Status, report.Title = "in_progress", "Deploying"
		if run.Status == "queued" {
			report.Status, report.Title = "queued", "Deploy queued"
		}
	default:
		report.Status, report.Conclusion, report.Title = "completed", "failure", "Not deployed"
		report.Summary = words + ". Re-run it from the run page."
	}
	return report
}

func (e extensionDelivery) sha() string {
	if e.behind() {
		return e.pinned
	}
	return e.running
}

// upsertCheck updates HQ's check run on the commit, or creates it.
func (r *Registry) upsertCheck(ctx context.Context, c githubConnection, extension extensionDelivery, report githubCheckReport) error {
	owner, repo, err := githubRepositoryName(extension.repository)
	if err != nil {
		return err
	}
	existing, err := r.checkRun(ctx, c, extension.repository, extension.sha())
	if err != nil {
		return err
	}
	client := r.githubAs(ctx, c, []string{extension.repository}, githubChecksWrite)
	if existing != nil && existing.ID != 0 {
		body := githubapi.ChecksUpdateJSONRequestBody{Status: githubapi.ChecksUpdateJSONBodyStatus(report.Status), Conclusion: githubapi.ChecksUpdateJSONBodyConclusion(report.Conclusion),
			DetailsURL: report.DetailsURL, ExternalID: report.ExternalID}
		body.Output.Title, body.Output.Summary = report.Title, report.Summary
		_, err = client.ChecksUpdateWithResponse(ctx, owner, repo, strconv.Itoa(existing.ID), body)
		return err
	}
	body := githubapi.ChecksCreateJSONRequestBody{Name: githubCheckName, HeadSha: extension.sha(), Status: githubapi.ChecksCreateJSONBodyStatus(report.Status),
		Conclusion: githubapi.ChecksCreateJSONBodyConclusion(report.Conclusion), DetailsURL: report.DetailsURL, ExternalID: report.ExternalID}
	body.Output.Title, body.Output.Summary = report.Title, report.Summary
	_, err = client.ChecksCreateWithResponse(ctx, owner, repo, body)
	return err
}

// announce comments once on the merged pull request the first time its
// commit is live; the marker says a comment was already made.
func (r *Registry) announce(ctx context.Context, c githubConnection, extension extensionDelivery, image string) error {
	owner, repo, err := githubRepositoryName(extension.repository)
	if err != nil {
		return err
	}
	scope := []string{extension.repository}
	read := r.githubAs(ctx, c, scope, githubPullsRead)
	pulls, err := json200(read.ReposListPullRequestsAssociatedWithCommitWithResponse(ctx, owner, repo, extension.running))
	if err != nil {
		return err
	}
	var merged *githubapi.PullRequestSimple
	for i := range pulls {
		if pulls[i].MergedAt != "" {
			merged = &pulls[i]
			break
		}
	}
	if merged == nil {
		return nil
	}
	number := strconv.Itoa(merged.Number)
	marker := fmt.Sprintf(githubDeliveryMark, extension.running)
	existing, err := json200(read.IssuesListCommentsWithResponse(ctx, owner, repo, number, &githubapi.IssuesListCommentsParams{PerPage: new(githubListPage)}))
	if err != nil {
		return err
	}
	for _, comment := range existing {
		if strings.Contains(comment.Body, marker) {
			return nil
		}
	}
	body := githubapi.IssuesCreateCommentJSONRequestBody{Body: marker + "\nLive in production: `" + short(extension.running, 12) + "` in `" + cmp.Or(image, githubComposedImage) + "`."}
	_, err = r.githubAs(ctx, c, scope, githubPullsWrite).IssuesCreateCommentWithResponse(ctx, owner, repo, number, body)
	return err
}

// githubDeliveryReconcile reports each pending extension's stage on its
// commit, and announces a newly live one. A composition that ended without
// deploying is degraded and never retried here.
func (r *Registry) githubDeliveryReconcile(ctx context.Context, spec runtime.GitHubDeliverySpec, _ Object) (Result, error) {
	c, err := r.githubConnection("")
	if err != nil {
		return Result{}, err
	}
	extensions, err := r.delivery(ctx, c, spec)
	if err != nil {
		return Result{}, err
	}
	image := r.composition().Image
	reporting := []extensionDelivery{}
	for _, extension := range extensions {
		if extension.pending() {
			reporting = append(reporting, extension)
		}
	}
	for _, extension := range reporting {
		if err := r.upsertCheck(ctx, c, extension, checkReport(extension, spec, image)); err != nil {
			return Result{}, err
		}
		if !extension.behind() {
			if err := r.announce(ctx, c, extension, image); err != nil {
				return Result{}, err
			}
		}
	}
	status := deliveryRecord(spec, extensions)
	failed := []string{}
	for _, extension := range extensions {
		if state, _ := extension.stage(); extension.behind() && state == stageFailed {
			failed = append(failed, extension.says())
		}
	}
	conditions := []Condition{}
	switch {
	case len(failed) > 0:
		conditions = append(conditions, condition(runtime.ConditionDegraded, "NotDelivered", strings.Join(failed, " ")+" Re-run it on GitHub."))
	case len(reporting) > 0:
		conditions = append(conditions, condition(runtime.ConditionReady, "Delivering", status.Production))
	default:
		conditions = append(conditions, condition(runtime.ConditionReady, "Current", status.Production+"."))
	}
	return Result{Changed: len(reporting) > 0, Status: status, Conditions: conditions, Message: deliveryMessage(len(failed), len(reporting))}, nil
}

// deliveryMessage is one reconcile's result in a line.
func deliveryMessage(failed, reporting int) string {
	switch {
	case failed > 0:
		return "Not deployed."
	case reporting > 0:
		return "Updated its checks on GitHub."
	default:
		return "Up to date."
	}
}
