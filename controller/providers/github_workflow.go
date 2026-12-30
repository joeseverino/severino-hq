package providers

import (
	"cmp"
	"context"
	"net/http"
	"path"
	"slices"
	"strconv"
	"strings"

	"go.yaml.in/yaml/v4"

	"github.com/joeseverino/severino-hq/controller/providers/githubapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// A change a repository's own workflow writes: started on a branch of HQ's
// own from the default branch's head, and its one commit then opened as a pull
// request. What it may start and take, whatever HQ asks:
//
//   - only in a repository HQ's update plan names, a workflow whose file's name
//     ends .hq.yml;
//   - only on a new branch under GitHubWorkflowBranchWritten, so what runs is
//     the workflow as the default branch holds it;
//   - the start under a token that holds Actions write alone;
//   - only the commit of a run that passed, the one commit its branch holds over
//     the default branch, on the commit the run ran at, and never one that
//     changes a file under .github/ or more files than GitHub lists whole.

const (
	// githubFormEnds ends the name of a workflow HQ offers as a form.
	githubFormEnds = ".hq.yml"
	// githubCommitFiles is the most files GitHub lists on one page of a commit.
	githubCommitFiles = 300
)

var githubDispatchWrite = githubapi.AppPermissions{Actions: githubapi.AppPermissionsActionsWrite}

// workflowForms is each form files offer, one per workflow HQ may start. A
// file that is no workflow asking for inputs offers none.
func workflowForms(files [][2]string) []runtime.WorkflowForm {
	forms := []runtime.WorkflowForm{}
	for _, file := range files {
		form, offered := strings.CutSuffix(path.Base(file[0]), githubFormEnds)
		var said struct {
			Name string `yaml:"name"`
			On   struct {
				Dispatch struct {
					Inputs yaml.Node `yaml:"inputs"`
				} `yaml:"workflow_dispatch"`
			} `yaml:"on"`
		}
		if !offered || yaml.Unmarshal([]byte(file[1]), &said) != nil {
			continue
		}
		if inputs, ok := workflowInputs(said.On.Dispatch.Inputs.Content); ok {
			forms = append(forms, runtime.WorkflowForm{Form: form, Name: cmp.Or(said.Name, form), Inputs: inputs})
		}
	}
	return forms
}

// workflowInputs is each input, in the order its file names them.
func workflowInputs(pairs []*yaml.Node) ([]runtime.WorkflowInput, bool) {
	inputs := []runtime.WorkflowInput{}
	for i := 0; i+1 < len(pairs); i += 2 {
		var said struct {
			Description string   `yaml:"description"`
			Type        string   `yaml:"type"`
			Required    bool     `yaml:"required"`
			Default     string   `yaml:"default"`
			Options     []string `yaml:"options"`
		}
		if pairs[i+1].Decode(&said) != nil {
			return nil, false
		}
		inputs = append(inputs, runtime.WorkflowInput{
			Name: pairs[i].Value, Description: said.Description, Type: cmp.Or(said.Type, "string"),
			Required: said.Required, Default: said.Default, Options: append([]string{}, said.Options...),
		})
	}
	return inputs, len(inputs) > 0
}

// githubWrite starts the workflow a form names, or, handed the run that
// passed, opens what it wrote as a pull request.
func (r *Registry) githubWrite(ctx context.Context, spec runtime.GitHubWorkflowSpec, _ Object) (Result, error) {
	asked, err := runtime.AskedFrom(ctx, runtime.Pending_Input.AsWriteInput)
	if err != nil {
		return Result{}, err
	}
	if asked == nil || asked.Body == "" {
		return Result{}, &ProviderError{Message: "HQ said nothing of this change, so nothing was started"}
	}
	if err := ownBranch(spec.Branch, string(runtime.GitHubWorkflowBranchWritten)); err != nil {
		return Result{}, err
	}
	if spec.Form == "" || strings.ContainsAny(spec.Form, `/\`) {
		return Result{}, &ProviderError{Message: strconv.Quote(spec.Form) + " names no workflow"}
	}
	g, err := r.githubPlanned(ctx, spec.Repository)
	if err != nil {
		return Result{}, err
	}
	if asked.Run == 0 {
		if asked.Drops != "" {
			if err := ownBranch(asked.Drops, string(runtime.GitHubWorkflowBranchWritten)); err != nil {
				return Result{}, err
			}
			g.leaves(ctx, asked.Drops)
		}
		return g.start(ctx, spec, asked.Values)
	}
	return g.take(ctx, spec, asked.Run, asked.Body)
}

// githubPlanned is a repository of GitHub's that HQ may write to.
func (r *Registry) githubPlanned(ctx context.Context, repository string) (*githubRepository, error) {
	git, err := r.gitHostOf(ctx, repository)
	g, github := git.(*githubRepository)
	if err == nil && !github {
		err = notPlanned(repository) // Another host's is not in the plan.
	}
	return g, err
}

// ownBranch refuses a branch that is not one of HQ's own under prefix.
func ownBranch(branch, prefix string) error {
	if !strings.HasPrefix(branch, prefix) || len(branch) == len(prefix) || strings.Contains(branch, "..") {
		return &ProviderError{Message: "a proposed change's branch is one of HQ's own, under " + prefix}
	}
	return nil
}

func (g *githubRepository) start(ctx context.Context, spec runtime.GitHubWorkflowSpec, values map[string]string) (Result, error) {
	file := spec.Form + githubFormEnds
	started := func(changed bool, run int, url string) Result {
		return Result{Changed: changed, Status: runtime.GitHubWorkflowStatus{Run: run, RunURL: url}, Message: "Started " + file + " in " + g.name + "."}
	}
	// The branch is this start's alone, so a run on it is an earlier try's.
	runs, err := g.runsOn(ctx, file, spec.Branch)
	if err != nil {
		return Result{}, err
	}
	if len(runs) > 0 {
		return started(false, runs[0].ID, runs[0].HTMLURL), nil
	}
	head, err := json200(g.api.ReposGetCommitWithResponse(ctx, g.owner, g.repo, "HEAD"))
	if err != nil {
		return Result{}, err
	}
	if err := g.branch(ctx, spec.Branch, head.Sha); err != nil && httpStatus(err) != http.StatusUnprocessableEntity {
		return Result{}, err
	}
	inputs := map[string]any{}
	for name, value := range values {
		inputs[name] = value
	}
	run, err := json200(g.r.githubAs(ctx, g.c, []string{g.name}, githubDispatchWrite).ActionsCreateWorkflowDispatchWithResponse(ctx, g.owner, g.repo, file,
		githubapi.ActionsCreateWorkflowDispatchJSONRequestBody{Ref: spec.Branch, Inputs: inputs, ReturnRunDetails: true}))
	if refused := httpStatus(err); refused >= http.StatusBadRequest && refused < http.StatusInternalServerError {
		// Nothing runs on it.
		g.leaves(ctx, spec.Branch)
	}
	if refused := refusedBy(err); refused != nil && refused.HTTPStatus == http.StatusUnprocessableEntity {
		// Its file no longer takes what the form was drawn to send.
		return Result{}, &ProviderError{Message: "GitHub refused the form: " + messageSaid(refused.Body), HTTPStatus: refused.HTTPStatus}
	}
	if err != nil {
		return Result{}, err
	}
	return started(true, run.WorkflowRunID, run.HTMLURL), nil
}

// leaves deletes a branch nothing more is taken from, which closes what is open from it.
func (g *githubRepository) leaves(ctx context.Context, branch string) {
	_ = g.drop(ctx, gitProposal{Branch: branch, Merged: true})
}

func (g *githubRepository) runsOn(ctx context.Context, file, branch string) ([]githubapi.WorkflowRun, error) {
	page, err := json200(g.r.githubAs(ctx, g.c, []string{g.name}, githubRead).ActionsListWorkflowRunsWithResponse(ctx, g.owner, g.repo, file, &githubapi.ActionsListWorkflowRunsParams{Branch: &branch, PerPage: new(githubListPage)}))
	return page.WorkflowRuns, err
}

// githubWrittenQuery asks what a branch holds over the default branch.
const githubWrittenQuery = `query($owner: String!, $name: String!, $branch: String!) {
  repository(owner: $owner, name: $name) { defaultBranchRef { name compare(headRef: $branch) { aheadBy headTarget { oid } } } }
}`

func (g *githubRepository) take(ctx context.Context, spec runtime.GitHubWorkflowSpec, id int, body string) (Result, error) {
	runs, err := g.runsOn(ctx, spec.Form+githubFormEnds, spec.Branch)
	if err != nil {
		return Result{}, err
	}
	at := slices.IndexFunc(runs, func(run githubapi.WorkflowRun) bool { return run.ID == id && run.Conclusion != "" })
	if at < 0 {
		return Result{}, &ProviderError{Message: "The workflow has not ended."}
	}
	if runs[at].Conclusion != "success" {
		g.leaves(ctx, spec.Branch)
		return Result{Changed: true, Status: runtime.GitHubWorkflowStatus{Run: id, RunURL: runs[at].HTMLURL}, Message: "The workflow failed, so nothing is taken from it."}, nil
	}
	found, err := queried[struct {
		DefaultBranchRef struct {
			Name    string `json:"name"`
			Compare struct {
				AheadBy    int       `json:"aheadBy"`
				HeadTarget githubOid `json:"headTarget"`
			} `json:"compare"`
		} `json:"defaultBranchRef"`
	}](ctx, g, githubMergeWrite, githubWrittenQuery, map[string]any{"branch": spec.Branch}, "written change")
	if err != nil {
		return Result{}, err
	}
	onto := found.DefaultBranchRef
	if onto.Compare.AheadBy == 0 {
		g.leaves(ctx, spec.Branch)
		return Result{}, &ProviderError{Message: "The workflow passed and changed nothing."}
	}
	commit, err := json200(g.api.ReposGetCommitWithResponse(ctx, g.owner, g.repo, onto.Compare.HeadTarget.Oid))
	if err != nil {
		return Result{}, err
	}
	if err := takes(commit, onto.Compare.AheadBy, runs[at].HeadSha); err != nil {
		g.leaves(ctx, spec.Branch)
		return Result{}, err
	}
	open, err := g.open(ctx, spec.Branch)
	if err != nil {
		return Result{}, err
	}
	fresh := open == nil
	if fresh {
		made, err := g.opened(ctx, gitChange{On: gitHead{Branch: onto.Name}, Branch: spec.Branch, Title: spec.Title, Body: body}, commit.Sha)
		if err != nil {
			return Result{}, err
		}
		open = &made
	}
	status := runtime.GitHubWorkflowStatus{Number: open.Number, Committed: commit.Sha, URL: open.URL, Files: len(commit.Files)}
	return Result{Changed: fresh, Status: status, Message: "Proposed as " + spec.Repository + "#" + strconv.Itoa(open.Number) + "."}, nil
}

// takes is why HQ takes no pull request of commit, the head of a branch that
// holds ahead commits over the default one, from a run at base.
func takes(commit githubapi.Commit, ahead int, base string) error {
	if ahead != 1 || len(commit.Parents) != 1 || commit.Parents[0].Sha != base {
		return &ProviderError{Message: "The workflow's branch holds more than its one commit."}
	}
	if len(commit.Files) == 0 || len(commit.Files) >= githubCommitFiles {
		return &ProviderError{Message: "GitHub does not list every file the workflow changed."}
	}
	for _, file := range commit.Files {
		for _, name := range []string{file.Filename, file.PreviousFilename} {
			if strings.HasPrefix(strings.ToLower(name), ".github/") {
				return &ProviderError{Message: "The workflow changed " + name + ", and a form never changes .github/."}
			}
		}
	}
	return nil
}
