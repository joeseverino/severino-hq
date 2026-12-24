package host

import (
	"context"
	"crypto/rand"
	"crypto/rsa"
	"encoding/json"
	"io"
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
		"iat":          now.Unix(), "nbf": now.Add(-5 * time.Minute).Unix(), "exp": now.Add(5 * time.Minute).Unix(),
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

// published answers as GitHub's key address does.
func published(t *testing.T) *http.Client {
	keys, err := json.Marshal(jose.JSONWebKeySet{Keys: []jose.JSONWebKey{{Key: signing(t).Public(), KeyID: "example", Algorithm: "RS256", Use: "sig"}}})
	if err != nil {
		t.Fatal(err)
	}
	return &http.Client{Transport: answers(func() (int, []byte) { return http.StatusOK, keys })}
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
	says := func(claim string, value any) string { return statement(t, key, map[string]any{claim: value}) }
	workflows := "joeseverino/severino-hq/.github/workflows/"
	for name, tc := range map[string]struct{ answer, why string }{
		"an approved run":           {statement(t, key, nil), ""},
		"a clock seconds apart":     {says("exp", time.Now().Add(-10*time.Second).Unix()), ""},
		"nothing":                   {"", "brought no statement"},
		"an error in its place":     {`{"message": "no"}`, "brought no statement"},
		"not a token":               {`{"value": "example"}`, "does not read as one"},
		"another key's signature":   {statement(t, forged, nil), "not signed by GitHub"},
		"another issuer":            {says("iss", "https://issuer.example.com"), "not from GitHub Actions"},
		"expired":                   {says("exp", time.Now().Add(-time.Minute).Unix()), "out of its time"},
		"no expiry":                 {says("exp", nil), "out of its time"},
		"not yet valid":             {says("nbf", time.Now().Add(time.Hour).Unix()), "out of its time"},
		"another image":             {says("aud", next[:len(next)-1]+"1"), "for something else"},
		"this image among others":   {says("aud", []string{next, "https://github.com/joeseverino"}), "for something else"},
		"a branch's Deploy":         {says("workflow_ref", workflows+"deploy.yml@refs/heads/example"), "the run that asks is not"},
		"another workflow of main":  {says("workflow_ref", workflows+"compose.yml@refs/heads/main"), "the run that asks is not"},
		"another repository's":      {says("workflow_ref", "example/severino-hq/.github/workflows/deploy.yml@refs/heads/main"), "the run that asks is not"},
		"a statement with no claim": {says("workflow_ref", nil), "the run that asks is not"},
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
// sudo names that is not the runner. One it cannot tell from the runner does.
func TestOnlyTheRunnerIsAskedForAnApproval(t *testing.T) {
	for name, tc := range map[string]struct {
		asker, config string
		allowed       bool
	}{
		"root":                            {"", hostJSON, true},
		"root, with no configuration":     {"", "", true},
		"a person through sudo":           {"operator", hostJSON, true},
		"the runner":                      {runnerAsks, hostJSON, false},
		"anyone, with no configuration":   {"operator", "", false},
		"anyone, with one that is broken": {"operator", "{", false},
	} {
		t.Run(name, func(t *testing.T) {
			f := newFakeHost(t)
			os.Remove(f.machine.HostConfig)
			if tc.config != "" {
				put(t, f.machine.HostConfig, tc.config)
			}
			if err := newDeployer(f).approved(t.Context(), next, tc.asker, ""); (err == nil) != tc.allowed {
				t.Errorf("answered %v", err)
			}
		})
	}
}

// GitHub not answering for its keys refuses the deploy, once it was asked again.
func TestADeployGitHubCannotVouchForIsRefused(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		f := released(t)
		d := newDeployer(f)
		asked := 0
		d.GitHub = &http.Client{Transport: answers(func() (int, []byte) { asked++; return http.StatusBadGateway, nil })}

		err := d.Deploy(context.Background(), next, runnerAsks, io.MultiReader(strings.NewReader("\n\n"), strings.NewReader(`{"value": "example"}`)))

		if err == nil || !strings.Contains(err.Error(), "GitHub's keys were not read") || asked < 2 || len(f.Lines()) != 0 {
			t.Errorf("asked %d times, then %v: %q", asked, err, f.Lines())
		}
	})
}
