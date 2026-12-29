package providers

import (
	"archive/tar"
	"archive/zip"
	"bytes"
	"compress/gzip"
	"crypto"
	"crypto/rsa"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"io"
	"maps"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"testing"

	"filippo.io/age"

	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/internal/mask"
	"github.com/joeseverino/severino-hq/controller/internal/secret"
	"github.com/joeseverino/severino-hq/controller/providers/githubapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// The App's JWT verifies against the key the connection names and stands for
// ten minutes, GitHub's most. A key that does not read, a name that leaves the
// key directory, or a key replaced by either is refused without what it holds.
func TestTheAppSignsAsItsConnectionSays(t *testing.T) {
	e := newEstate(t)
	signed := func(r *Registry) (string, error) {
		c, err := r.githubConnection("")
		if err != nil {
			return "", err
		}
		return r.githubJWT(c)
	}
	e.env.SSHDir = t.TempDir()
	if err := os.CopyFS(e.env.SSHDir, os.DirFS(directory(t, appKeys()))); err != nil {
		t.Fatal(err)
	}
	c := e.controller()
	jwt, err := signed(c.Registry)
	if err != nil {
		t.Fatal(err)
	}
	parts := strings.Split(jwt, ".")
	var claims map[string]any
	header, _ := base64.RawURLEncoding.DecodeString(parts[0])
	body, _ := base64.RawURLEncoding.DecodeString(parts[1])
	_ = json.Unmarshal(body, &claims)
	now := float64(estateNow.Unix())
	if !strings.Contains(string(header), `"RS256"`) || !maps.Equal(claims, map[string]any{"iss": "12345", "iat": now - 60, "exp": now + 540}) {
		t.Errorf("header %s claims %v", header, claims)
	}
	signature, _ := base64.RawURLEncoding.DecodeString(parts[2])
	digest := sha256.Sum256([]byte(parts[0] + "." + parts[1]))
	if err := rsa.VerifyPKCS1v15(&githubKey().PublicKey, crypto.SHA256, digest[:], signature); err != nil {
		t.Errorf("the JWT does not verify: %v", err)
	}

	for name, app := range map[string]connections.Connection{
		"an app id that is not a number": githubAppConnection("hq-app", "12a"),
		"no app id":                      githubAppConnection("hq-app", ""),
		"a key outside the directory":    githubAppConnection("../"+filepath.Base(e.env.SSHDir)+"/hq-app", "1"),
		"a key that does not read":       githubAppConnection("other", "1"),
	} {
		e.held = supplied(app)
		if _, err := signed(e.controller().Registry); err == nil || strings.Contains(err.Error(), "not a key") {
			t.Errorf("%s: %v", name, err)
		}
	}
	// The same file unwritten since is not read again: it no longer holds a
	// key, and its time says nothing changed.
	path := filepath.Join(e.env.SSHDir, "hq-app.key")
	file, err := os.Stat(path)
	if err := errors.Join(err, os.Chmod(path, 0o600), os.WriteFile(path, nil, 0o600), os.Chtimes(path, file.ModTime(), file.ModTime())); err != nil {
		t.Fatal(err)
	}
	if _, err := signed(c.Registry); err != nil {
		t.Errorf("a key this controller holds was read again: %v", err)
	}
	if err := os.Rename(filepath.Join(e.env.SSHDir, "other.key"), path); err != nil {
		t.Fatal(err)
	}
	if _, err := signed(c.Registry); err == nil {
		t.Error("a key replaced since it was read still signs")
	}
}

// Every token names its repositories and its permissions, is minted once for
// each in a sweep, and holds no write where HQ only reads. The public reads of
// a profile hold one repository's metadata alone, and nothing outside GitHub
// is sent a credential.
func TestEveryGitHubReadIsUnderATokenForItAlone(t *testing.T) {
	e := newEstate(t)
	e.sweep(e.groups()["github"], nil)
	minted := map[string]bool{}
	repository := regexp.MustCompile(`^GET api\.github\.com/repos/([^/?]+/([^/?]+))`)
	for _, ask := range e.asked {
		if strings.Contains(ask.request, "/access_tokens") {
			if minted[ask.sent] {
				t.Errorf("minted again in one sweep: %s", ask.sent)
			}
			minted[ask.sent] = true
		}
		if !strings.Contains(ask.request, " api.github.com/") && ask.credential != "" {
			t.Errorf("%s was sent a credential", ask.request)
		}
		if ask.holds == "" {
			continue
		}
		var grant githubapi.AppsCreateInstallationAccessTokenJSONBody
		if err := json.Unmarshal([]byte(ask.holds), &grant); err != nil {
			t.Fatal(err)
		}
		if strings.Contains(ask.holds, `"write"`) || grant.Permissions == (githubapi.AppPermissions{}) {
			t.Errorf("%s holds %s", ask.request, ask.holds)
		}
		own := repository.FindStringSubmatch(ask.request)
		if own == nil {
			continue
		}
		public := grant.Permissions == githubapi.AppPermissions{Metadata: "read"} && len(grant.Repositories) <= 1
		if covered := own[1] == "example/app" || own[1] == "example/ext"; covered && !slices.Contains(grant.Repositories, own[2]) || !covered && !public && len(grant.Repositories) != 1 {
			t.Errorf("%s under a token for %v", ask.request, grant.Repositories)
		}
	}
	r := e.controller().Registry
	c, _ := r.githubConnection("")
	asked := len(e.requests())
	for name, mint := range map[string]func() error{
		"two accounts in one token": func() error {
			_, err := r.githubToken(t.Context(), c, []string{"one/a", "two/b"}, githubActionsRead)
			return err
		},
		"no permission, which GitHub would grant every one of": func() error {
			_, err := r.githubToken(t.Context(), c, []string{"example/app"}, githubapi.AppPermissions{})
			return err
		},
	} {
		if err := mint(); err == nil {
			t.Errorf("%s was minted", name)
		}
	}
	if slices.ContainsFunc(e.requests()[asked:], func(request string) bool { return strings.Contains(request, "/access_tokens") }) {
		t.Error("a refused token was asked for")
	}
}

// The app is registered with exactly what the controller's code asks for,
// a dependency update run's grant included, plus the pipeline's: Actions
// write for CI starting a deploy, and Deployments
// write for Deploy recording production's deployment, and the webhook's.
func TestTheAppHoldsExactlyWhatHQAsksFor(t *testing.T) {
	data, err := os.ReadFile("../../deploy/github-apps.json")
	if err != nil {
		t.Fatal(err)
	}
	var registered struct {
		Apps map[string]struct {
			Permissions map[string]string `json:"permissions"`
		} `json:"apps"`
	}
	if err := json.Unmarshal(data, &registered); err != nil {
		t.Fatal(err)
	}
	// No token asks for merge queues, but GitHub sends the webhook's
	// merge_group events only to an App holding them (HQ's INBOUND requires).
	wanted := map[string]string{"merge_queues": "read"}
	for _, grant := range []githubapi.AppPermissions{githubRead, githubPullStatesRead, githubChecksWrite, githubPullsWrite, githubMergeWrite, githubRenovate, {Actions: githubapi.AppPermissionsActionsWrite}, {Deployments: githubapi.AppPermissionsDeploymentsWrite}} {
		for name, level := range asJSON(grant).(map[string]any) {
			if level == "write" || wanted[name] == "" {
				wanted[name] = level.(string)
			}
		}
	}
	if len(registered.Apps) != 1 {
		t.Fatalf("apps %v", registered.Apps)
	}
	for _, app := range registered.Apps {
		if !maps.Equal(app.Permissions, wanted) {
			t.Fatalf("registered %v\nasked for %v", app.Permissions, wanted)
		}
	}
}

// CI composes a push to main and starts Deploy, whose runs wait for approval on
// the production environment, which is what a run's "waiting" status is; and
// the tree pins the extensions where the controller reads it.
func TestDeliveryNamesAgreeWithThePipeline(t *testing.T) {
	for path, says := range map[string]string{
		githubCI:     "gh workflow run deploy.yml ",
		githubDeploy: "environment:\n      name: production\n",
		githubPin:    `"commit": "`,
	} {
		if data, err := os.ReadFile(filepath.Join("..", "..", path)); err != nil || !strings.Contains(string(data), says) {
			t.Errorf("%s does not say %q: %v", path, says, err)
		}
	}
}

func TestADeliveryWithoutASourceRepositoryReadsNothing(t *testing.T) {
	e := newEstate(t)
	e.env.SourceRepository = ""
	if report := e.read(runtime.ResourceKindGitHubDelivery); !report.OK || len(report.Records) != 0 || len(e.requests()) != 0 {
		t.Fatalf("%+v, asked %v", report, e.requests())
	}
}

// One repository that cannot be read is refused alone, by name; the only one
// fails the reading, which never reads as none.
func TestARepositoryThatCannotBeReadIsRefusedAlone(t *testing.T) {
	e := newEstate(t)
	e.covers("example/app", "example/other")
	broken := replies{"GET api.github.com/repos/example/other/commits/main": []byte(`{"$status":502}`)}
	e.say(broken)
	report := e.read(runtime.ResourceKindGitHubRepository)
	if held := heldAfter(report); !report.OK || len(held) != 1 || held[0].Repository != "example/app" {
		t.Errorf("the repository that reads is reported: %+v", report)
	}
	if len(report.RefusedParts) != 1 || report.RefusedParts[0].Part != runtime.PartWhole || report.RefusedParts[0].Scope != "example/other" || report.RefusedParts[0].ConnectionRef != "hq-app" {
		t.Errorf("refused %+v", report.RefusedParts)
	}
	e.covers("example/other")
	e.say(broken)
	if report := e.read(runtime.ResourceKindGitHubRepository); report.OK {
		t.Errorf("read %+v", report)
	}
}

// A failing job's log is kept to its bound however long it runs, with a line
// over any read's buffer left out and every secret the controller learned
// struck.
func TestAFailingJobsLogIsBoundedAndMasked(t *testing.T) {
	mask.Learn("example-learned-secret")
	log := "before\n##[debug]" + strings.Repeat("x", 2<<20) + "\n" + strings.Repeat("line "+strings.Repeat("x", runtime.SaidLimit)+"\n", githubLogLines*3) +
		"token example-learned-secret\n##[error]Process completed with exit code 1.\n"
	e := newEstate(t, replies{"GET logs.example.com/61": []byte(log)})
	report := e.read(runtime.ResourceKindGitHubWorkflowRun)
	failure := report.Records[1].(runtime.GitHubWorkflowRunRecord).Failures["test"]
	if last := failure.Log[len(failure.Log)-1]; last != "token "+mask.Redacted || len(failure.Log) > githubLogLines {
		t.Errorf("kept %d lines, the last %q", len(failure.Log), last)
	}
	for _, line := range failure.Log {
		if len([]rune(line)) > runtime.SaidLimit {
			t.Errorf("kept a line of %d characters", len([]rune(line)))
		}
	}
}

// failingHead is example/app's head failing jobs of one run, each at its step
// Check, with its log.
func failingHead(names ...string) replies {
	checks, said := []map[string]any{}, replies{}
	for i, name := range names {
		job := strconv.Itoa(81 + i)
		checks = append(checks, map[string]any{"id": 81 + i, "name": name, "status": "completed", "conclusion": "failure", "html_url": "https://github.com/example/app/actions/runs/50/job/" + job, "check_suite": map[string]any{"id": 80}})
		said[appAt+"/actions/jobs/"+job] = []byte(`{"id":` + job + `,"steps":[{"name":"Check","status":"completed","conclusion":"failure","number":2}]}`)
		said[appAt+"/actions/jobs/"+job+"/steps/2/logs"] = []byte(`{"$status":302,"$headers":{"Location":"https://logs.example.com/61?sig=example"}}`)
	}
	said[appAt+"/actions/runs?branch=main&per_page=100"] = []byte(`{"workflow_runs":[{"id":50,"name":"CI","workflow_id":11,"check_suite_id":80,"status":"completed","conclusion":"failure","event":"push","head_branch":"main","head_sha":"aaaa000000000000000000000000000000000000","created_at":"2030-01-03T00:00:00Z"}]}`)
	said[appAt+"/commits/aaaa000000000000000000000000000000000000/check-runs?per_page=100"], _ = json.Marshal(map[string]any{"check_runs": checks})
	return said
}

// A commit with more failing jobs than a reading says why of reads only as
// many as it keeps.
func TestFailingJobsReadOnlyTheLogsKept(t *testing.T) {
	names := []string{}
	for i := range githubFailuresKept + 2 {
		names = append(names, "job "+strconv.Itoa(i))
	}
	e := newEstate(t, failingHead(names...))
	record := e.read(runtime.ResourceKindGitHubRepository).Records[0].(runtime.GitHubRepositoryRecord)
	read := 0
	for _, request := range e.requests() {
		if strings.HasPrefix(request, appAt+"/actions/jobs/8") && !strings.HasSuffix(request, "/logs") {
			read++
		}
	}
	if len(record.Failures) != githubFailuresKept || read != githubFailuresKept {
		t.Errorf("kept %d, read %d", len(record.Failures), read)
	}
	// Its page names the run a job is of, whose result says whether the job fails the branch.
	if page := record.CheckRuns[0].URL; !strings.Contains(page, "/actions/runs/50/") {
		t.Errorf("job's page = %q", page)
	}
}

// sealedArtifact is a failure-logs artifact as the pipeline uploads it: logs
// tarred, gzipped and sealed to each recipient by age, zipped by GitHub.
func sealedArtifact(t *testing.T, logs map[string]string, to ...age.Recipient) []byte {
	t.Helper()
	var tarball, sealed, artifact bytes.Buffer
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
	writer, err := age.Encrypt(&sealed, to...)
	if err != nil {
		t.Fatal(err)
	}
	_, _ = writer.Write(tarball.Bytes())
	_ = writer.Close()
	outer := zip.NewWriter(&artifact)
	file, _ := outer.Create(githubSealedFile)
	_, _ = file.Write(sealed.Bytes())
	_ = outer.Close()
	return artifact.Bytes()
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
	suite := []string{}
	for i := range githubLogLines * 2 {
		suite = append(suite, "test "+strconv.Itoa(i)+" ... ok")
	}
	kept := slices.Clone(suite[githubLogLines+1:])
	logs := map[string]string{"composed-suite.log": strings.Join(suite, "\n") + "\n\nAssertionError: example.alpha is not installed\n", "image-health.log": "\x1b[31merror\x1b[0m: the container exited\n", "empty.log": "\n"}
	whole := sealedArtifact(t, logs, operator.Recipient(), controller.Recipient())
	for name, test := range map[string]struct {
		answer []byte
		asked  bool
		want   []runtime.WithheldLog
	}{
		"sealed to the controller and the operator": {whole, false, []runtime.WithheldLog{
			{Name: "composed-suite.log", Log: append(kept, "AssertionError: example.alpha is not installed")},
			{Name: "image-health.log", Log: []string{"error: the container exited"}},
		}},
		"sealed to the operator alone": {sealedArtifact(t, logs, operator.Recipient()), false, nil},
		"a download GitHub refuses":    {[]byte(`{"$status":502}`), true, nil},
	} {
		t.Run(name, func(t *testing.T) {
			e := newEstate(t, failingHead("Build HQ"), replies{
				// GitHub's answer to a listing by name (docs.github.com, REST actions artifacts, list artifacts for a repository).
				appAt + "/actions/artifacts?name=failure-logs-81&per_page=1": []byte(`{"total_count":1,"artifacts":[{"id":11,"name":"failure-logs-81","size_in_bytes":2048,"archive_download_url":"https://api.github.com/repos/example/app/actions/artifacts/11/zip","expired":false,"created_at":"2030-01-03T00:10:00Z","expires_at":"2030-01-17T00:10:00Z","workflow_run":{"id":50,"head_branch":"main","head_sha":"aaaa000000000000000000000000000000000000"}}]}`),
				appAt + "/actions/artifacts?name=failure-logs-61&per_page=1": []byte(`{"artifacts":[]}`),
				appAt + "/actions/artifacts/11/zip":                          []byte(`{"$status":302,"$headers":{"Location":"https://logs.example.com/11?sig=example"}}`),
				"GET logs.example.com/61":                                    []byte("##[error]The admitted set does not compose. The reason is in this run's sealed failure logs.\n"),
				"GET logs.example.com/11":                                    test.answer,
			})
			app := githubAppConnection("hq-app", "12345")
			app.GitHubApp.FailureLogIdentity = secret.New(controller.String())
			e.held = supplied(app)
			report := e.read(runtime.ResourceKindGitHubRepository)
			failure := report.Records[0].(runtime.GitHubRepositoryRecord).Failures["Build HQ"]
			if at := lacks("withheld", asJSON(test.want), asJSON(failure.Withheld)); at != "" {
				t.Error(at)
			}
			if (len(report.RefusedParts) != 0) != test.asked || (failure.Job == 0) != test.asked {
				t.Errorf("job %d, refused %+v", failure.Job, report.RefusedParts)
			}
		})
	}
}

// A profile is read only of a login. With no App
// connected it is read with no credential, within the hour GitHub gives an
// address: a read that hour cannot cover keeps the last, and says until when.
func TestAProfileIsReadWithinItsAllowance(t *testing.T) {
	named := runtime.GitHubProfilePlan{Accounts: []string{"example"}}
	const anonymous = `{"resources":{"core":{"limit":60,"remaining":60,"reset":1900003600}}}`
	low := strings.Replace(anonymous, `"remaining":60`, `"remaining":`+strconv.Itoa(githubProfileCost()-1), 1)
	for name, test := range map[string]struct {
		plan  runtime.GitHubProfilePlan
		hour  string
		app   bool
		asks  int
		read  bool
		why   string
		fails bool
	}{
		"under the App":                 {plan: named, app: true, asks: githubProfileCost() + 4, read: true},
		"with no App":                   {plan: named, hour: anonymous, asks: githubProfileCost(), read: true},
		"no account":                    {},
		"over the address's allowance":  {plan: named, hour: low, asks: 1, why: "until 18:46 UTC"},
		"over the App's":                {plan: named, app: true, hour: low, asks: 5, why: "GitHub allows the app"},
		"a name that is not of a login": {plan: runtime.GitHubProfilePlan{Accounts: []string{"not a login"}}, hour: anonymous, asks: 1, fails: true},
	} {
		t.Run(name, func(t *testing.T) {
			e := newEstate(t)
			e.declared.GithubProfiles = test.plan
			if test.hour != "" {
				e.say(replies{"GET api.github.com/rate_limit": []byte(test.hour)})
			}
			if !test.app {
				e.held = supplied()
			}
			report := e.read(runtime.ResourceKindGitHubProfile)
			if report.OK == test.fails || !test.fails && report.Carried == test.read || (len(report.Records) == 1) != test.read {
				t.Errorf("report %+v", report)
			}
			if why := report.RefusedParts; (len(why) == 1) != (test.why != "") || test.why != "" && (why[0].Part != runtime.PartWhole || !strings.Contains(why[0].Reason, test.why)) {
				t.Errorf("refused %+v", why)
			}
			if asked := len(e.requests()); asked > test.asks {
				t.Errorf("asked %d: %v", asked, e.requests())
			}
			if slices.ContainsFunc(e.asked, func(ask asked) bool { return !test.app && ask.credential != "" }) {
				t.Error("a read with no App carried a credential")
			}
		})
	}
}

func TestAnAvatarIsFetchedOnlyFromGitHubsPictureHost(t *testing.T) {
	r := newEstate(t).controller().Registry
	for _, address := range []string{"http://avatars.githubusercontent.com/u/1", "https://example.com/u/1", "https://avatars.githubusercontent.com.example.com/u/1", "://"} {
		if _, err := r.githubAvatar(t.Context(), address); err == nil {
			t.Errorf("%s was accepted", address)
		}
	}
	if found, err := r.githubAvatar(t.Context(), ""); err != nil || found != "" {
		t.Errorf("an account with no picture: %q %v", found, err)
	}
}

// A picture is what its bytes say it is, small, and at the address asked.
func TestFetchPictureKeepsOnlyASmallImageFromTheAddressAsked(t *testing.T) {
	png := "\x89PNG\r\n\x1a\n" + strings.Repeat("x", 40)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		switch req.URL.Path {
		case "/picture":
			// What the response calls itself is not what is believed.
			w.Header().Set("Content-Type", "text/plain")
			_, _ = io.WriteString(w, png)
		case "/page":
			w.Header().Set("Content-Type", "image/png")
			_, _ = io.WriteString(w, "<html><body>not a picture</body></html>")
		case "/elsewhere":
			http.Redirect(w, req, "/picture", http.StatusFound)
		}
	}))
	t.Cleanup(server.Close)
	kind, data, err := fetchPicture(t.Context(), server.URL+"/picture", len(png))
	if err != nil || kind != "image/png" || string(data) != png {
		t.Fatalf("%q %d bytes %v", kind, len(data), err)
	}
	for name, attempt := range map[string]struct {
		path  string
		limit int
	}{"too large": {"/picture", len(png) - 1}, "not an image": {"/page", 1000}, "a redirect": {"/elsewhere", 1000}} {
		if _, _, err := fetchPicture(t.Context(), server.URL+attempt.path, attempt.limit); err == nil {
			t.Errorf("%s was kept", name)
		}
	}
}

// A list that never ends is refused, not followed.
func TestAListThatNeverEndsIsRefused(t *testing.T) {
	t.Parallel()
	pages := replies{}
	for page := range 101 {
		pages["GET git.example.com/api/v1/repos/operator/servers/branches?limit=50&page="+strconv.Itoa(page+1)] = json.RawMessage(`[{}]`)
	}
	f, err := newEstate(t, pages).controller().forgejo("git")
	if err != nil {
		t.Fatal(err)
	}
	if _, err := forgejoAll[forgejoBranch](t.Context(), f, "/branches?"); err == nil || !strings.Contains(err.Error(), "more than 100 pages") {
		t.Errorf("answered %v", err)
	}
}
