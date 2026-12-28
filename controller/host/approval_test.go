package host

import (
	"context"
	"crypto/rand"
	"crypto/rsa"
	"encoding/json"
	"errors"
	"net/http"
	"os"
	"strings"
	"sync"
	"testing"
	"testing/synctest"
	"time"

	jose "github.com/go-jose/go-jose/v4"
	"github.com/go-jose/go-jose/v4/jwt"
)

// The runner of hostJSON, which sudo names as who asks.
const runnerAsks = "deployer"

var signs = sync.OnceValues(func() (*rsa.PrivateKey, error) { return rsa.GenerateKey(rand.Reader, 2048) })

// statement is what GitHub answers a job that asks for its token, as its docs
// give the claims, each changed as said names it (nil leaves it out).
func statement(t *testing.T, key *rsa.PrivateKey, said map[string]any) string {
	t.Helper()
	now := time.Now()
	claims := map[string]any{
		"iss": "https://token.actions.githubusercontent.com", "aud": next,
		"sub": "repo:joeseverino/severino-hq:ref:refs/heads/main", "ref": "refs/heads/main",
		"workflow_ref": "joeseverino/severino-hq/.github/workflows/deploy.yml@refs/heads/main",
		"run_id":       "51991897405", "run_attempt": "1",
		"iat": now.Unix(), "nbf": now.Add(-5 * time.Minute).Unix(), "exp": now.Add(5 * time.Minute).Unix(),
	}
	for name, value := range said {
		claims[name] = value
		if value == nil {
			delete(claims, name)
		}
	}
	signer, err := jose.NewSigner(jose.SigningKey{Algorithm: jose.RS256, Key: jose.JSONWebKey{Key: key, KeyID: "example"}}, nil)
	if err != nil {
		t.Fatal(err)
	}
	token, err := jwt.Signed(signer).Claims(claims).Serialize()
	if err != nil {
		t.Fatal(err)
	}
	answer, _ := json.Marshal(map[string]any{"count": 1, "value": token})
	return string(answer)
}

func signing(t *testing.T) *rsa.PrivateKey {
	t.Helper()
	key, err := signs()
	if err != nil {
		t.Fatal(err)
	}
	return key
}

// github answers at each of its addresses, and nothing is at any other.
type github map[string]answers

func (g github) RoundTrip(request *http.Request) (*http.Response, error) {
	if answer, ok := g[request.URL.String()]; ok {
		return answer.RoundTrip(request)
	}
	return answers(func() (int, []byte) { return http.StatusNotFound, nil }).RoundTrip(request)
}

// transport answers each request itself.
type transport func(*http.Request) (*http.Response, error)

func (t transport) RoundTrip(request *http.Request) (*http.Response, error) { return t(request) }

func says(status int, body string) answers {
	return func() (int, []byte) { return status, []byte(body) }
}

// review is one entry of a run's review history, with the members HQ reads
// of what GitHub answered for a run a person approved.
func review(state, environment, by string) string {
	return `{"state": "` + state + `", "comment": "", "environments": [{"id": 1, "name": "` + environment + `"}], ` +
		`"user": {"login": "example", "id": 1, "type": "` + by + `", "site_admin": false}}`
}

const (
	keysAt      = "https://token.actions.githubusercontent.com/.well-known/jwks"
	approvalsAt = "https://api.github.com/repos/joeseverino/severino-hq/actions/runs/51991897405/approvals"
)

// published answers as GitHub does for its keys, and for a run a person approved.
func published(t *testing.T) *http.Client {
	return reviewed(t, says(http.StatusOK, "["+review("approved", "production", "User")+"]"))
}

// reviewed answers as GitHub does for its keys, and with approvals for the run statement names.
func reviewed(t *testing.T, approvals answers) *http.Client {
	keys, err := json.Marshal(jose.JSONWebKeySet{Keys: []jose.JSONWebKey{{Key: signing(t).Public(), KeyID: "example", Algorithm: "RS256", Use: "sig"}}})
	if err != nil {
		t.Fatal(err)
	}
	return &http.Client{Transport: github{keysAt: says(http.StatusOK, string(keys)), approvalsAt: approvals}}
}

// The runner's account deploys an image only with GitHub's statement, for that
// image and now, that main's Deploy workflow asks. Everything else it could
// bring, or nothing, is refused before the host does a thing, by a line that
// says why and holds none of the token.
func TestTheRunnerDeploysOnlyWhatAnApprovedRunAsksFor(t *testing.T) {
	key := signing(t)
	forged, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	claims := func(claim string, value any) string { return statement(t, key, map[string]any{claim: value}) }
	workflows := "joeseverino/severino-hq/.github/workflows/"
	for name, tc := range map[string]struct{ answer, why string }{
		"an approved run":           {statement(t, key, nil), ""},
		"a clock seconds apart":     {claims("exp", time.Now().Add(-10*time.Second).Unix()), ""},
		"nothing":                   {"", "brought no statement"},
		"an error in its place":     {`{"message": "no"}`, "brought no statement"},
		"not a token":               {`{"value": "example"}`, "does not read as one"},
		"another key's signature":   {statement(t, forged, nil), "not signed by GitHub"},
		"another issuer":            {claims("iss", "https://issuer.example.com"), "not from GitHub Actions"},
		"expired":                   {claims("exp", time.Now().Add(-time.Minute).Unix()), "out of its time"},
		"no expiry":                 {claims("exp", nil), "out of its time"},
		"not yet valid":             {claims("nbf", time.Now().Add(time.Hour).Unix()), "out of its time"},
		"another image":             {claims("aud", next[:len(next)-1]+"1"), "for something else"},
		"this image among others":   {claims("aud", []string{next, "https://github.com/joeseverino"}), "for something else"},
		"a branch's Deploy":         {claims("workflow_ref", workflows+"deploy.yml@refs/heads/example"), "the run that asks is not"},
		"another workflow of main":  {claims("workflow_ref", workflows+"compose.yml@refs/heads/main"), "the run that asks is not"},
		"another repository's":      {claims("workflow_ref", "example/severino-hq/.github/workflows/deploy.yml@refs/heads/main"), "the run that asks is not"},
		"a statement with no claim": {claims("workflow_ref", nil), "the run that asks is not"},
		"no run":                    {claims("run_id", nil), "names no run"},
		"another path for a run":    {claims("run_id", "51991897405/approvals?"), "names no run"},
	} {
		t.Run(name, func(t *testing.T) {
			f := newFakeHost(t)

			err := newDeployer(f).Deploy(t.Context(), next, runnerAsks, strings.NewReader("example\nexample-token\n"+tc.answer+"\n"))

			if tc.why == "" {
				if err != nil || !f.called("/verifier/cosign verify") {
					t.Fatalf("an approved deploy was refused: %v\n%s", err, f.out.String())
				}
				os.RemoveAll(strings.TrimSuffix(f.handed.Path, "/hq-host"))
				return
			}
			if err == nil || !strings.Contains(err.Error(), tc.why) || OutcomeOf(err) != DeployNotDeployed {
				t.Fatalf("ended %v, not saying %q", err, tc.why)
			}
			if strings.Contains(err.Error(), "\n") || strings.Contains(err.Error()+f.out.String(), "eyJ") {
				t.Errorf("not one line without the token: %v", err)
			}
			if len(f.Lines()) != 0 {
				t.Errorf("the host acted on a refused deploy: %q", f.Lines())
			}
		})
	}
}

// Whoever holds the host already brings no statement: root, and an account
// sudo names that is not the runner. One it cannot tell from the runner does,
// but with none named or known to systemd nobody can be it, so a person at a
// terminal there is one.
func TestOnlyTheRunnerIsAskedForAnApproval(t *testing.T) {
	for name, tc := range map[string]struct {
		asker, config string
		allowed       bool
		terminal      bool
		units         Units
	}{
		"root":                              {"", hostJSON, true, false, nil},
		"root, with no configuration":       {"", "", true, false, nil},
		"a person through sudo":             {"operator", hostJSON, true, false, nil},
		"the runner":                        {runnerAsks, hostJSON, false, false, nil},
		"the runner at a terminal":          {runnerAsks, hostJSON, false, true, nil},
		"anyone, with one that is broken":   {"operator", "{", false, true, statedUnits{}},
		"unattended, with no runner":        {"operator", "", false, false, statedUnits{}},
		"a terminal, with no runner":        {"operator", "", true, true, statedUnits{}},
		"a terminal, beside a runner found": {"operator", "", true, true, nil},
		"a runner found, at a terminal":     {runnerAsks, "", false, true, nil},
		"beside a runner given by a number": {"operator", "", false, true, statedUnits{"actions.runner.example.service": {LoadState: "loaded", User: "1001"}}},
		"a terminal, with systemd mute":     {"operator", "", false, true, muteUnits{}},
		"a terminal, by its address alone":  {"operator", `{"address": "https://hq.example.com"}`, true, true, statedUnits{}},
		"unattended, by its address alone":  {"operator", `{"address": "https://hq.example.com"}`, false, false, statedUnits{}},
	} {
		t.Run(name, func(t *testing.T) {
			f := newFakeHost(t)
			os.Remove(f.machine.HostConfig)
			if tc.config != "" {
				put(t, f.machine.HostConfig, tc.config)
			}
			if tc.units != nil {
				f.machine.Units = tc.units
			}
			if proven, err := newDeployer(f).approved(t.Context(), next, tc.asker, given{terminal: tc.terminal}); (err == nil) != tc.allowed || proven {
				t.Errorf("answered %t, %v", proven, err)
			}
		})
	}
}

// GitHub not answering for its keys, or for who approved the run, refuses the
// deploy, once it was asked again.
func TestADeployGitHubCannotVouchForIsRefused(t *testing.T) {
	for name, tc := range map[string]struct {
		at     string
		status int
		why    string
	}{
		"its keys":                {keysAt, http.StatusBadGateway, "GitHub's keys were not read"},
		"who approved":            {approvalsAt, http.StatusBadGateway, "api.github.com answered 502"},
		"who approved, no answer": {approvalsAt, 0, "was not read, so nothing says a person did: example outage"},
	} {
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				f := released(t)
				d := newDeployer(f)
				asked, answering := 0, d.GitHub.Transport
				d.GitHub.Transport = transport(func(request *http.Request) (*http.Response, error) {
					if request.URL.String() != tc.at {
						return answering.RoundTrip(request)
					}
					asked++
					if tc.status == 0 {
						return nil, errors.New("example outage")
					}
					return says(tc.status, `{"message": "no"}`).RoundTrip(request)
				})

				err := d.Deploy(context.Background(), next, runnerAsks, strings.NewReader("\n\n"+statement(t, signing(t), nil)+"\n"))

				if err == nil || !strings.Contains(err.Error(), tc.why) || asked < 2 || len(f.Lines()) != 0 {
					t.Fatalf("asked %d times, then %v: %q", asked, err, f.Lines())
				}
				if strings.Contains(err.Error(), "51991897405") {
					t.Errorf("the refusal holds what the statement says: %v", err)
				}
			})
		})
	}
}

// A statement GitHub signed for main's Deploy workflow deploys nothing unless
// GitHub's own record says a person approved that run for production.
func TestARunNoPersonApprovedIsRefused(t *testing.T) {
	approved, unapproved := review("approved", "production", "User"), "no person approved"
	for name, tc := range map[string]struct{ reviews, why string }{
		"a person":                         {approved, ""},
		"a person, for two environments":   {review("approved", "example", "User") + "," + approved, ""},
		"nobody":                           {"", unapproved},
		"an app":                           {review("approved", "production", "Bot"), unapproved},
		"a person, another environment":    {review("approved", "example", "User"), unapproved},
		"still waiting":                    {review("pending", "production", "User"), unapproved},
		"a person who rejected it":         {review("rejected", "production", "User"), "was rejected"},
		"one approval beside a rejection":  {approved + "," + review("rejected", "production", "User"), "was rejected"},
		"an answer that is not the record": {`"example"`, "was not read"},
	} {
		t.Run(name, func(t *testing.T) {
			f := newFakeHost(t)
			d := newDeployer(f)
			d.GitHub = reviewed(t, says(http.StatusOK, "["+tc.reviews+"]"))

			_, err := d.approved(t.Context(), next, runnerAsks, given{statement: statement(t, signing(t), nil)})

			if (err == nil) != (tc.why == "") || err != nil && !strings.Contains(err.Error(), tc.why) {
				t.Errorf("answered %v, not %q", err, tc.why)
			}
		})
	}
}
