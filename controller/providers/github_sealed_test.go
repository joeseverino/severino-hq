package providers

import (
	"archive/tar"
	"archive/zip"
	"bytes"
	"compress/gzip"
	"maps"
	"net/http"
	"slices"
	"strconv"
	"strings"
	"testing"

	"filippo.io/age"

	"github.com/joeseverino/severino-hq/controller/internal/secret"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// sealedArtifact is a failure-logs artifact as the pipeline uploads it: logs
// tarred, gzipped and sealed to each recipient by age, zipped by GitHub.
func sealedArtifact(t *testing.T, logs map[string]string, to ...age.Recipient) string {
	t.Helper()
	var tarball bytes.Buffer
	zipped := gzip.NewWriter(&tarball)
	archive := tar.NewWriter(zipped)
	for _, name := range slices.Sorted(maps.Keys(logs)) {
		if err := archive.WriteHeader(&tar.Header{Name: "./" + name, Mode: 0o600, Size: int64(len(logs[name])), Typeflag: tar.TypeReg}); err != nil {
			t.Fatal(err)
		}
		_, _ = archive.Write([]byte(logs[name]))
	}
	_ = archive.Close()
	_ = zipped.Close()
	var sealed bytes.Buffer
	writer, err := age.Encrypt(&sealed, to...)
	if err != nil {
		t.Fatal(err)
	}
	_, _ = writer.Write(tarball.Bytes())
	_ = writer.Close()
	var artifact bytes.Buffer
	outer := zip.NewWriter(&artifact)
	file, _ := outer.Create(githubSealedFile)
	_, _ = file.Write(sealed.Bytes())
	_ = outer.Close()
	return artifact.String()
}

// A failed job's sealed failure logs say why it failed: the controller opens
// the artifact with the identity its connection holds, in memory, and keeps
// each log's last lines; one sealed to other keys alone says nothing and
// refuses nothing. Either is read whole and never asked again; a download
// GitHub refuses is a refused part, asked again on the next read.
func TestAFailedJobsSealedLogsSayWhy(t *testing.T) {
	controller, err := age.GenerateHybridIdentity()
	if err != nil {
		t.Fatal(err)
	}
	operator, _ := age.GenerateHybridIdentity()
	var suite strings.Builder
	for i := range githubLogLines * 2 {
		suite.WriteString("test " + strconv.Itoa(i) + " ... ok\n")
	}
	suite.WriteString("\nFAIL: test_composes (example.alpha.tests.CompositionTests)\nAssertionError: example.alpha is not installed\n")
	logs := map[string]string{"composed-suite.log": suite.String(), "image-health.log": "\x1b[31merror\x1b[0m: the container exited\n", "empty.log": "\n"}
	for _, test := range []struct {
		name    string
		to      []age.Recipient
		refused int
		want    []runtime.WithheldLog
	}{
		{"sealed to the controller and the operator", []age.Recipient{operator.Recipient(), controller.Recipient()}, 0, []runtime.WithheldLog{
			{Name: "composed-suite.log", Log: append(
				slices.Collect(func(yield func(string) bool) {
					for i := githubLogLines + 2; i < githubLogLines*2; i++ {
						yield("test " + strconv.Itoa(i) + " ... ok")
					}
				}),
				"FAIL: test_composes (example.alpha.tests.CompositionTests)",
				"AssertionError: example.alpha is not installed",
			)},
			{Name: "image-health.log", Log: []string{"error: the container exited"}},
		}},
		{"sealed to the operator alone", []age.Recipient{operator.Recipient()}, 0, nil},
		{"a download GitHub refuses", []age.Recipient{controller.Recipient()}, http.StatusBadGateway, nil},
	} {
		t.Run(test.name, func(t *testing.T) {
			routes := githubRepositoryRoutes()
			api := func(path string) string { return githubFakeAPI + " /repos/example/app" + path }
			routes[api("/actions/runs?branch=main&per_page=100")] = `{"workflow_runs":[{"id":50,"name":"Compose","workflow_id":11,"check_suite_id":80,"status":"completed","conclusion":"failure","event":"push","head_branch":"main","head_sha":"aaaa000000000000000000000000000000000000","created_at":"2030-01-03T00:00:00Z"}]}`
			routes[api("/commits/aaaa000000000000000000000000000000000000/check-runs?per_page=100")] = `{"check_runs":[{"id":81,"name":"Build HQ","status":"completed","conclusion":"failure","check_suite":{"id":80}}]}`
			routes[api("/actions/jobs/81")] = `{"id":81,"steps":[{"name":"Run the composed suite","status":"completed","conclusion":"failure","number":4}]}`
			// GitHub's answer to a listing by name (docs.github.com, REST actions artifacts, list artifacts for a repository).
			routes[api("/actions/artifacts?name=failure-logs-81&per_page=1")] = `{"total_count":1,"artifacts":[{"id":11,"node_id":"MDg6QXJ0aWZhY3QxMQ==","name":"failure-logs-81","size_in_bytes":2048,"url":"https://api.github.com/repos/example/app/actions/artifacts/11","archive_download_url":"https://api.github.com/repos/example/app/actions/artifacts/11/zip","expired":false,"created_at":"2030-01-03T00:10:00Z","expires_at":"2030-01-17T00:10:00Z","updated_at":"2030-01-03T00:10:00Z","workflow_run":{"id":50,"repository_id":1,"head_repository_id":1,"head_branch":"main","head_sha":"aaaa000000000000000000000000000000000000"}}]}`
			h := newGitHubHarness(t, routes, runtime.Environment{})
			app := githubAppConnection("hq-app", "12345")
			app.GitHubApp.FailureLogIdentity = secret.New(controller.String())
			h.r.Supplied = supplied(app)
			h.stepLog(81, 4, githubLog("##[error]The admitted set does not compose. The reason is in this run's sealed failure logs."))
			h.signed("/repos/example/app/actions/artifacts/11/zip", sealedArtifact(t, logs, test.to...))
			if test.refused != 0 {
				h.refuse(githubLogHost, "/signed/repos/example/app/actions/artifacts/11/zip?sig=example", test.refused)
			}
			record, refused := readRepository(t, h)

			failure := record.Checks.Failures["Build HQ"]
			if !slices.EqualFunc(failure.Withheld, test.want, func(a, b runtime.WithheldLog) bool {
				return a.Name == b.Name && slices.Equal(a.Log, b.Log)
			}) {
				t.Errorf("withheld %q", failure.Withheld)
			}
			if asked := test.refused != 0; (len(refused) != 0) != asked || (failure.Job == 0) != asked {
				t.Errorf("job %d, refused %+v", failure.Job, refused)
			}
			for _, call := range h.recorded() {
				if call.host == githubLogHost && call.auth != "" {
					t.Errorf("the artifact's host was sent %q", call.auth)
				}
			}
		})
	}
}
