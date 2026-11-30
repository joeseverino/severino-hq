package providers

import (
	"archive/tar"
	"archive/zip"
	"bufio"
	"bytes"
	"compress/gzip"
	"context"
	"errors"
	"fmt"
	"io"
	"net/url"
	"path"
	"slices"
	"strconv"
	"strings"

	"filippo.io/age"

	"github.com/joeseverino/severino-hq/controller/api"
	"github.com/joeseverino/severino-hq/controller/providers/githubapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// What a failed job withheld from its public log, read from the artifact it
// sealed (tools/pipeline/seal-failure-logs.sh). The pipeline seals to two
// age recipients: the operator's own key, and one whose identity only this
// controller holds, as the GitHub App connection's failure_log_identity.
//
// Security: the identity opens only these artifacts, which the operator's key
// already opens, so its leak exposes failure logs and nothing else. It reaches
// the controller as a secret.Value of the connection, never a setting by name,
// and the artifact is read with the repository's own read token (Actions:
// read). The tarball is opened in memory, never written to disk, and only each
// log's last lines are kept, each bounded and stripped as a step's log is.
// They may name the operator's extensions, which the public log withholds;
// this is the operator's own HQ, so its pages show them to the operator.

// GitHubWithheld is one log a failed job sealed: its file name and its last
// lines.
type GitHubWithheld struct {
	Name string   `json:"name"`
	Log  []string `json:"log"`
}

// githubWithheldKept is the most logs one job's sealed artifact is read for,
// from the record's schema.
var githubWithheldKept = api.MustLimit("GitHubOpenPullRequestJobFailure", "properties", "withheld", "maxItems")

// The bounds of a sealed read: the bytes of the artifact's zip, and the bytes
// of logs read out of its tarball.
const (
	githubSealedArtifact = 8 << 20
	githubSealedRead     = 32 << 20
	// githubSealedFile is the one file a sealed artifact holds.
	githubSealedFile = "failure-logs.tar.age"
)

// githubSealedName is the artifact a job seals its withheld output under, by
// the job's check run id (.github/actions/seal-withheld).
func githubSealedName(job int) string { return "failure-logs-" + strconv.Itoa(job) }

// withheld is what a failed job sealed, opened with the connection's
// identity: none where the connection holds no identity, the job sealed
// nothing, or the artifact was sealed to other keys alone.
func (g *githubRepository) withheld(ctx context.Context, job int) ([]GitHubWithheld, error) {
	if g.c.failureLogs.IsZero() {
		return nil, nil
	}
	identities, err := age.ParseIdentities(strings.NewReader(g.c.failureLogs.Reveal()))
	if err != nil {
		return nil, &ProviderError{Message: "the connection's failure_log_identity is not an age identity"}
	}
	listed, err := json200(g.api.ActionsListArtifactsForRepoWithResponse(ctx, g.owner, g.repo, &githubapi.ActionsListArtifactsForRepoParams{Name: new(githubSealedName(job)), PerPage: new(1)}))
	if err != nil {
		return nil, err
	}
	index := slices.IndexFunc(listed.Artifacts, func(each githubapi.Artifact) bool { return !each.Expired })
	if index < 0 {
		return nil, nil
	}
	artifact := listed.Artifacts[index]
	if artifact.SizeInBytes > githubSealedArtifact {
		return nil, &ProviderError{Message: fmt.Sprintf("the sealed failure logs are over %d MB", githubSealedArtifact>>20)}
	}
	address := fmt.Sprintf("%s/repos/%s/%s/actions/artifacts/%d/zip", githubAPI, url.PathEscape(g.owner), url.PathEscape(g.repo), artifact.ID)
	var zipped []byte
	_, err = g.r.githubSpending(g.token, true, func() (runtime.Answer, error) {
		return g.r.HTTP.Download(ctx, address, githubHeaders(g.token), githubSealedArtifact+1, func(body io.Reader) error {
			var err error
			zipped, err = io.ReadAll(body)
			return err
		})
	})
	if err != nil {
		return nil, err
	}
	if len(zipped) > githubSealedArtifact {
		return nil, &ProviderError{Message: fmt.Sprintf("the sealed failure logs are over %d MB", githubSealedArtifact>>20)}
	}
	return openWithheld(zipped, identities...)
}

// openWithheld is each log of an artifact's sealed tarball, by name, its last
// githubLogLines lines: none where no identity opens it.
func openWithheld(zipped []byte, identities ...age.Identity) ([]GitHubWithheld, error) {
	archive, err := zip.NewReader(bytes.NewReader(zipped), int64(len(zipped)))
	if err != nil {
		return nil, &ProviderError{Message: "the sealed failure logs are not a zip archive"}
	}
	file := slices.IndexFunc(archive.File, func(each *zip.File) bool { return each.Name == githubSealedFile })
	if file < 0 {
		return nil, nil
	}
	sealed, err := archive.File[file].Open()
	if err != nil {
		return nil, &ProviderError{Message: "the sealed failure logs cannot be read"}
	}
	defer sealed.Close()
	opened, err := age.Decrypt(io.LimitReader(sealed, githubSealedArtifact), identities...)
	if _, other := errors.AsType[*age.NoIdentityMatchError](err); other {
		return nil, nil
	}
	if err != nil {
		return nil, &ProviderError{Message: "the sealed failure logs cannot be opened"}
	}
	unzipped, err := gzip.NewReader(opened)
	if err != nil {
		return nil, &ProviderError{Message: "the sealed failure logs are not a tarball"}
	}
	logs := []GitHubWithheld{}
	read := tar.NewReader(io.LimitReader(unzipped, githubSealedRead))
	for len(logs) < githubWithheldKept {
		header, err := read.Next()
		if err != nil {
			// The end, or a tarball cut at its bound: what was read stands.
			break
		}
		if header.Typeflag != tar.TypeReg {
			continue
		}
		lines := githubLogTail(read)
		if len(lines) > 0 {
			logs = append(logs, GitHubWithheld{Name: runtime.Line(githubLogLine(path.Clean(header.Name))), Log: lines})
		}
	}
	slices.SortFunc(logs, func(a, b GitHubWithheld) int { return strings.Compare(a.Name, b.Name) })
	return logs, nil
}

// githubLogTail is a log's last githubLogLines lines that say something, each
// as a step's log line is kept.
func githubLogTail(body io.Reader) []string {
	scanner := bufio.NewScanner(body)
	scanner.Buffer(make([]byte, 0, 64<<10), 1<<20)
	lines := []string{}
	for scanner.Scan() {
		if line := githubLogLine(scanner.Text()); strings.TrimSpace(line) != "" {
			lines = append(lines, runtime.Line(line))
			if len(lines) > githubLogLines {
				lines = lines[1:]
			}
		}
	}
	return lines
}
