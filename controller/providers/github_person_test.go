package providers

import (
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/joeseverino/severino-hq/controller/internal/sealing"
	"github.com/joeseverino/severino-hq/controller/internal/secret"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// person is one person's connecting against a GitHub that takes only the
// newest pair it gave, and an HQ that keeps what it is handed.
type person struct {
	*estate
	key    sealing.Key
	held   *string
	pair   int
	ended  bool
	down   bool
	refuse string
	did    []string
	now    time.Time
}

func newPerson(t *testing.T) *person {
	seed := []byte(strings.Repeat("s", sealing.SeedSize))
	key, err := sealing.NewKey(seed)
	if err != nil {
		t.Fatal(err)
	}
	p := &person{estate: newEstate(t), key: key, now: estateNow}
	app := githubAppConnection("hq-app", "12345")
	app.GitHubApp.ClientSecret = secret.New("example-client-secret")
	p.estate.held = supplied(app)
	p.live = p.github
	return p
}

func (p *person) github(ask asked) (answered, bool, error) {
	say := func(status int, body string) (answered, bool, error) {
		return answered{Status: status, Body: json.RawMessage(body)}, true, nil
	}
	pair := func(kind string) string { return fmt.Sprintf("%s_%030d", kind, p.pair) }
	switch ask.request {
	case "GET api.github.com/app":
		return say(http.StatusOK, `{"slug": "example-app", "client_id": "Iv23example", "owner": {"login": "example-owner", "type": "User"}, "events": []}`)
	case "POST github.com/login/oauth/access_token":
		form, _ := url.ParseQuery(ask.sent)
		if form.Get("client_id") != "Iv23example" || form.Get("client_secret") != "example-client-secret" {
			return say(http.StatusOK, `{"error": "incorrect_client_credentials"}`)
		}
		if form.Get("grant_type") == "refresh_token" {
			if p.ended || form.Get("refresh_token") != pair("ghr") {
				return say(http.StatusOK, `{"error": "bad_refresh_token"}`)
			}
		} else if form.Get("code") != "example-code" || form.Get("code_verifier") != "example-verifier" {
			return say(http.StatusOK, `{"error": "bad_verification_code"}`)
		}
		p.pair++
		p.did = append(p.did, "gave")
		return say(http.StatusOK, fmt.Sprintf(`{"access_token": %q, "refresh_token": %q, "expires_in": 28800, "refresh_token_expires_in": 15897600, "token_type": "bearer", "scope": ""}`, pair("ghu"), pair("ghr")))
	case "GET api.github.com/user":
		if ask.credential != "Bearer "+pair("ghu") {
			return say(http.StatusUnauthorized, `{"message": "Bad credentials"}`)
		}
		return say(http.StatusOK, `{"id": 4242, "login": "example-person"}`)
	case "DELETE api.github.com/applications/Iv23example/grant":
		p.did = append(p.did, "end")
		if p.down {
			return say(http.StatusBadGateway, `{}`)
		}
		if ask.credential != "Basic "+base64.StdEncoding.EncodeToString([]byte("Iv23example:example-client-secret")) || !strings.Contains(ask.sent, pair("ghu")) {
			return say(http.StatusUnprocessableEntity, `{"message": "Validation Failed"}`)
		}
		p.ended = true
		return say(http.StatusNoContent, ``)
	}
	return answered{}, false, nil
}

func (p *person) runs(input runtime.AccountInput) (Result, error) {
	p.t.Helper()
	seeds := p.t.TempDir()
	if err := os.WriteFile(filepath.Join(seeds, p.key.ID+".seed"), []byte(strings.Repeat("s", sealing.SeedSize)), 0o600); err != nil {
		p.t.Fatal(err)
	}
	opener, err := runtime.NewOpener(seeds)
	if err != nil {
		p.t.Fatal(err)
	}
	c := p.controller()
	c.Opener, c.Now = opener, func() time.Time { return p.now }
	var asked runtime.Pending_Input
	if err := asked.FromAccountInput(input); err != nil {
		p.t.Fatal(err)
	}
	ctx := runtime.WithPending(p.t.Context(), runtime.Pending{Operation: &runtime.Operation{ID: "asked"}, Input: &asked})
	ctx = runtime.WithKeeping(ctx, func(kept runtime.GitHubGrantKept) error {
		if p.refuse != "" {
			return &ProviderError{Message: p.refuse}
		}
		p.held = kept.Now
		p.did = append(p.did, "kept")
		return nil
	})
	return c.githubAccount(ctx, runtime.GitHubAccountSpec{Person: 7}, nil)
}

func (p *person) connects() (Result, error) {
	code, err := p.key.Seal([]byte(`{"code": "example-code", "code_verifier": "example-verifier", "redirect_uri": "https://hq.example.com/github/callback/"}`), "github-account-7", "github:code")
	if err != nil {
		p.t.Fatal(err)
	}
	return p.runs(runtime.AccountInput{Code: &code})
}

func (p *person) connected() {
	p.t.Helper()
	if _, err := p.connects(); err != nil || p.held == nil {
		p.t.Fatalf("not connected: %v", err)
	}
	p.did = nil
}

func (p *person) order(want ...string) {
	p.t.Helper()
	if got := strings.Join(p.did, " "); got != strings.Join(want, " ") {
		p.t.Errorf("did %q, not %q", got, want)
	}
}

// A renewed pair is HQ's before anything uses it, and the one it replaced,
// which GitHub ended, is used no more.
func TestAGrantDueIsRenewedAndKeptBeforeItIsUsed(t *testing.T) {
	p := newPerson(t)
	p.connected()
	first := *p.held
	if strings.Contains(first, "ghu_") {
		t.Error("the grant left the controller open")
	}
	p.now = p.now.Add(8 * time.Hour)
	if _, err := p.runs(runtime.AccountInput{Grant: &first}); err != nil {
		t.Fatal(err)
	}
	p.order("gave", "kept", "end")
	if !p.ended || *p.held == first {
		t.Error("the renewed grant was not the one kept and ended")
	}
}

func TestAGrantThatIsNotDueIsNotRenewed(t *testing.T) {
	p := newPerson(t)
	p.connected()
	if _, err := p.runs(runtime.AccountInput{Grant: p.held}); err != nil {
		t.Fatal(err)
	}
	p.order("end")
}

// HQ keeps no grant of an account another person holds, nor one renewed from
// a pair another took the place of.
func TestAGrantHQDoesNotKeepIsNotUsed(t *testing.T) {
	p := newPerson(t)
	p.refuse = "That GitHub account is connected to another person in HQ."
	if _, err := p.connects(); err == nil || err.Error() != p.refuse {
		t.Errorf("connected: %v", err)
	}
	p.refuse = ""
	p.connected()
	p.refuse = "Another grant took this one's place."
	p.now = p.now.Add(8 * time.Hour)
	if _, err := p.runs(runtime.AccountInput{Grant: p.held}); err == nil {
		t.Error("used a grant HQ would not keep")
	}
	p.order("gave")
}

func TestAGrantGitHubEndedIsSaidToHQ(t *testing.T) {
	p := newPerson(t)
	p.connected()
	p.ended = true
	p.now = p.now.Add(8 * time.Hour)
	if _, err := p.runs(runtime.AccountInput{Grant: p.held}); err != nil {
		t.Errorf("ending what GitHub ended: %v", err)
	}
	if p.held != nil {
		t.Error("HQ was not told GitHub ended the grant")
	}
}

func TestAnEndGitHubDoesNotConfirmIsSaid(t *testing.T) {
	p := newPerson(t)
	p.connected()
	p.down = true
	_, err := p.runs(runtime.AccountInput{Grant: p.held})
	if refused, ok := errors.AsType[*ProviderError](err); !ok || !strings.Contains(refused.Message, "Revoke") {
		t.Errorf("said %v", err)
	}
}
