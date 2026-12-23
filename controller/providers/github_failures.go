package providers

import (
	"bufio"
	"context"
	"errors"
	"fmt"
	"io"
	"net/url"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"unicode"

	"github.com/joeseverino/severino-hq/controller/api"
	"github.com/joeseverino/severino-hq/controller/providers/githubapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// Why a failing job failed, in GitHub's words and its log's: the failed
// step's log read up to the line GitHub marks as its error, as GitHub's own
// view of a failed job opens it there. Only a job that failed is read, one
// call for its log, and only a cut of it is kept: the text is the job's own
// output, so every line is bounded and stripped of terminal control codes,
// and HQ shows it as text.

// githubAnnotationsKept is the most annotations a failure keeps, from the
// record's schema: one page of them, GitHub's first.
var githubAnnotationsKept = api.MustLimit("JobFailure", "properties", "annotations", "maxItems")

// The bounds of what a failure keeps: lines of output before the error, each
// said as runtime.Line, the bytes of a step's log read to find them, and of
// one line read before the rest of it is skipped.
const (
	githubLogLines = 30
	githubLogRead  = 4 << 20
	githubLineRead = 64 << 10
)

var (
	// githubLogStamp is the time GitHub writes before each line of a log.
	githubLogStamp = regexp.MustCompile(`^\x{FEFF}?\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ?`)
	// githubTerminal is a terminal's escape sequence: a color, a cursor move.
	githubTerminal = regexp.MustCompile(`\x1b\[[0-9;?]*[\x20-\x2f]*[\x40-\x7e]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[\x40-\x5f]`)
)

// githubTimedOut opens the annotation GitHub leaves on a job it stopped for
// running past its timeout-minutes, before the limit itself.
const githubTimedOut = "The job has exceeded the maximum execution time"

// timeLimits reads each job of the default branch's newest completed runs that
// GitHub stopped at its time limit as timed out, and its run too. GitHub
// concludes both cancelled, as it does what a person or a newer push stopped;
// only the job's annotations tell them apart. The conclusion is set on the
// check runs the read holds, so every reader of them says it. A run HQ holds
// is not asked about again: HQ's plan leaves out one that timed out.
func (g *githubRepository) timeLimits(ctx context.Context, head string, newest []githubapi.WorkflowRun) error {
	for i, run := range newest {
		stopped := run.Conclusion == string(githubapi.CheckRunConclusionCancelled) || githubFailed[run.Conclusion]
		if !stopped || run.Status != "completed" || run.CheckSuiteID == 0 || g.holdsRun(run) {
			continue
		}
		var checks []githubapi.CheckRun
		var err error
		if run.HeadSha == head {
			checks, err = g.checkRuns(ctx, head)
		} else {
			checks, err = g.suiteChecks(ctx, run.CheckSuiteID)
		}
		if err != nil {
			return err
		}
		for j, check := range checks {
			if check.CheckSuite.ID != run.CheckSuiteID || check.Conclusion != githubapi.CheckRunConclusionCancelled {
				continue
			}
			over, err := g.timedOut(ctx, check.ID)
			if err != nil {
				return err
			}
			if over {
				checks[j].Conclusion = githubapi.CheckRunConclusionTimedOut
				newest[i].Conclusion = string(githubapi.CheckRunConclusionTimedOut)
			}
		}
	}
	return nil
}

// timedOut is whether GitHub stopped a cancelled job at its time limit: one HQ
// holds the failure of did, and its annotations say of any other.
func (g *githubRepository) timedOut(ctx context.Context, job int) (bool, error) {
	if _, held := g.failed[job]; held {
		return true, nil
	}
	annotations, err := g.annotations(ctx, job)
	return slices.ContainsFunc(annotations, func(each runtime.Annotation) bool {
		return each.Level == "failure" && strings.HasPrefix(each.Message, githubTimedOut)
	}), err
}

// failure is why a workflow run's job failed: the first step that did, or that
// was running at the job's time limit, and the annotations its check run
// carries, which alone say why where no step did.
func (g *githubRepository) failure(ctx context.Context, job int) (runtime.JobFailure, error) {
	answer, err := json200(g.api.ActionsGetJobForWorkflowRunWithResponse(ctx, g.owner, g.repo, strconv.Itoa(job)))
	if err != nil {
		return runtime.JobFailure{}, err
	}
	annotations, err := g.annotations(ctx, job)
	if err != nil {
		return runtime.JobFailure{}, err
	}
	for _, step := range answer.Steps {
		if !githubFailed[step.Conclusion] && step.Conclusion != string(githubapi.CheckRunConclusionCancelled) {
			continue
		}
		found := runtime.JobFailure{Step: step.Name, Log: []string{}, Annotations: annotations}
		said, lines, err := g.stepLog(ctx, job, step.Number)
		if limited, ok := errors.AsType[*ProviderError](err); ok && limited.Limited {
			// A spent allowance ends the read, as on any other call.
			return found, err
		}
		if err != nil {
			refuse(ctx, runtime.PartJobLogs, g.c.ref, g.name, err)
			return found, nil
		}
		found.Error, found.Log = said, lines
		withheld, err := g.withheld(ctx, job)
		if limited, ok := errors.AsType[*ProviderError](err); ok && limited.Limited {
			return found, err
		}
		if err != nil {
			refuse(ctx, runtime.PartJobLogs, g.c.ref, g.name, err)
			return found, nil
		}
		found.Withheld, found.Job = withheld, job
		return found, nil
	}
	return runtime.JobFailure{Log: []string{}, Annotations: annotations, Job: job}, nil
}

// annotations is what a job's check run, the job's own id, says where it
// failed: each annotation's path, line, level and message, one line each,
// GitHub's first page of them, read once in a repository's read.
func (g *githubRepository) annotations(ctx context.Context, job int) ([]runtime.Annotation, error) {
	if found, read := g.annotated[job]; read {
		return found, nil
	}
	listed, err := json200(g.api.ChecksListAnnotationsWithResponse(ctx, g.owner, g.repo, strconv.Itoa(job), &githubapi.ChecksListAnnotationsParams{PerPage: new(githubAnnotationsKept)}))
	if err != nil {
		return nil, err
	}
	found := make([]runtime.Annotation, 0, min(len(listed), githubAnnotationsKept))
	for _, each := range listed[:min(len(listed), githubAnnotationsKept)] {
		found = append(found, runtime.Annotation{
			Path:    runtime.Line(each.Path),
			Line:    each.StartLine,
			Level:   each.AnnotationLevel,
			Message: runtime.Line(githubLogLine(strings.Join(strings.Fields(each.Message), " "))),
		})
	}
	if g.annotated == nil {
		g.annotated = map[int][]runtime.Annotation{}
	}
	g.annotated[job] = found
	return found, nil
}

// stepLog is the error one step's log marks and its output before it, read
// through the signed link GitHub hands out for the step's log.
func (g *githubRepository) stepLog(ctx context.Context, job, step int) (string, []string, error) {
	address := fmt.Sprintf("%s/repos/%s/%s/actions/jobs/%d/steps/%d/logs", githubAPI, url.PathEscape(g.owner), url.PathEscape(g.repo), job, step)
	var said string
	var lines []string
	_, err := g.r.githubSpending(ctx, g.token, true, func() (runtime.Answer, error) {
		return g.r.HTTP.Download(ctx, address, githubHeaders(g.token), githubLogRead, func(body io.Reader) error {
			var err error
			said, lines, err = githubLogError(body)
			return err
		})
	})
	return said, lines, err
}

// githubLogError reads a step's log to the first line GitHub marks as an
// error: that error's words, and the last githubLogLines lines of output
// before it. The command a step runs, which GitHub writes as a group headed
// "Run", and GitHub's own markers are not output.
func githubLogError(body io.Reader) (string, []string, error) {
	said, command := "", false
	lines, err := githubLogTail(body, func(line string) (bool, bool) {
		switch {
		case strings.HasPrefix(line, "##[error]"):
			said = runtime.Line(strings.TrimPrefix(line, "##[error]"))
			return false, true
		case strings.HasPrefix(line, "##[group]"):
			command = strings.HasPrefix(line, "##[group]Run ")
		case strings.HasPrefix(line, "##[endgroup]"):
			command = false
		case command, strings.HasPrefix(line, "##["), strings.TrimSpace(line) == "":
		default:
			return true, false
		}
		return false, false
	})
	if err != nil {
		return "", nil, err
	}
	return said, lines, nil
}

// githubLogTail reads a log line by line, each as githubLogLine says it, to
// its end or the line read says stops it, and is the last githubLogLines
// lines read says to keep, each as runtime.Line. A line longer than the read's
// buffer is cut there and the lines after it are still read, so its last lines
// are the log's own; on an error, what was kept before it.
func githubLogTail(body io.Reader, read func(line string) (keep, stop bool)) ([]string, error) {
	reader := bufio.NewReaderSize(body, githubLineRead)
	lines := []string{}
	for {
		line, cut, err := reader.ReadLine()
		if err != nil {
			return lines, githubLogEnd(err)
		}
		text := githubLogLine(string(line))
		for cut && err == nil {
			_, cut, err = reader.ReadLine()
		}
		keep, stop := read(text)
		if keep {
			lines = append(lines, runtime.Line(text))
			if len(lines) > githubLogLines {
				lines = lines[1:]
			}
		}
		if stop || err != nil {
			return lines, githubLogEnd(err)
		}
	}
}

// githubLogEnd is a log's read error, none for its end.
func githubLogEnd(err error) error {
	if errors.Is(err, io.EOF) {
		return nil
	}
	return err
}

// githubLogLine is a log's line as text: without its time, a terminal's
// escapes or any other control character.
func githubLogLine(line string) string {
	line = githubTerminal.ReplaceAllString(githubLogStamp.ReplaceAllString(line, ""), "")
	return strings.TrimRightFunc(strings.Map(func(r rune) rune {
		if r == '\t' {
			return ' '
		}
		if unicode.IsControl(r) || r == '\uFEFF' {
			return -1
		}
		return r
	}, line), unicode.IsSpace)
}

// githubArtifactProblem is the heading of the comment Renovate leaves on its
// pull request when it could not update a lock file the update moves, and
// edits away once it can: its fenced blocks are each tool's own words.
const githubArtifactProblem = "Artifact update problem"

// artifactProblem is what the newest artifact problem the updater left on
// an update's pull request says, its fenced lines cut as a log's are, or
// none where the updater left none or is not known.
func (g *githubRepository) artifactProblem(ctx context.Context, pull runtime.GitHubOpenPullRequestRecord) ([]string, error) {
	updater, err := g.updater()
	if err != nil || updater == "" || pull.Author != updater {
		return nil, nil
	}
	comments, err := json200(g.api.IssuesListCommentsWithResponse(ctx, g.owner, g.repo, strconv.Itoa(pull.Number), &githubapi.IssuesListCommentsParams{PerPage: new(githubListPage)}))
	if err != nil {
		return nil, err
	}
	for _, comment := range slices.Backward(comments) {
		heading, _, _ := strings.Cut(comment.Body, "\n")
		if comment.User.Login == updater && strings.Contains(heading, githubArtifactProblem) {
			return githubFenced(comment.Body), nil
		}
	}
	return nil, nil
}

// githubFenced is every line inside a markdown body's fenced blocks, the
// last githubLogLines of them.
func githubFenced(body string) []string {
	lines := []string{}
	fenced := false
	for line := range strings.SplitSeq(body, "\n") {
		if strings.HasPrefix(strings.TrimSpace(line), "```") {
			fenced = !fenced
			continue
		}
		if text := githubLogLine(line); fenced && strings.TrimSpace(text) != "" {
			lines = append(lines, runtime.Line(text))
		}
	}
	return lines[max(0, len(lines)-githubLogLines):]
}
