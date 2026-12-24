package host

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"time"

	jose "github.com/go-jose/go-jose/v4"
	"github.com/go-jose/go-jose/v4/jwt"

	"github.com/joeseverino/severino-hq/controller/internal/atomicfile"
)

// The approval of a deploy is held here, by root: whoever comes through the
// runner's sudo rule brings GitHub's signed statement of the run that asks
// (its OIDC token), which only the Deploy job of deployWorkflow on main can
// have GitHub sign for that workflow, and which runs once its release is
// approved.
//
// Its security properties:
//   - Every branch's workflow can name the runner and so reach the sudo rule,
//     and GitHub states the branch in its token: none but main's reads as this
//     workflow at main, where a ruleset holds what the file says.
//   - The statement is for one image by its digest (its audience), and for the
//     minutes GitHub gives it, so one that was read elsewhere deploys nothing
//     else and nothing later.
//   - Who asks is the account sudo ran the command for (SUDO_USER), which sudo
//     sets last: it refuses a caller that sets it for a rule without SETENV
//     (sudo-rs, get_target_environment), and Verify reports a rule with it. An
//     asker nothing tells from the runner is taken for the runner.
//   - Anyone else sudo runs it for, and root, holds the host already, and is
//     asked for nothing.
//   - A statement GitHub cannot be asked about is refused, and no refusal
//     holds any of its text.
const deployWorkflow = ".github/workflows/deploy.yml"

const (
	// githubKeys is where GitHub publishes the keys it signs statements with
	// (jwks_uri of signerIssuer's openid-configuration).
	githubKeys = signerIssuer + "/.well-known/jwks"
	// statementLeeway is how far the host's clock may be from GitHub's.
	statementLeeway = 30 * time.Second
)

// Deploys is the workflow GitHub's statement of an approved deploy names, by
// its repository's full name: the identity Signer goes by too.
func (s Source) Deploys() string { return string(s) + "/" + deployWorkflow + "@" + signerRef }

// approved refuses a deploy of image that asker, the account sudo ran this
// for, may not make: the runner, without GitHub's statement of an approved
// run. answer is what GitHub answered the job that asked it for one.
func (d *Deployer) approved(ctx context.Context, image, asker, answer string) error {
	if asker == "" {
		return nil
	}
	refused := func(why string) error { return fmt.Errorf("refusing to deploy %s: %s", image, why) }
	config, err := LoadConfig(d.HostConfig)
	if err != nil {
		return refused("whether the runner asks is not known, since " + err.Error())
	}
	if runner := config.Runner.User; runner != "" && asker != runner {
		return nil
	}
	var said struct {
		Value string `json:"value"`
	}
	if json.Unmarshal([]byte(answer), &said) != nil || said.Value == "" {
		return refused("the runner brought no statement from GitHub of the run that asks")
	}
	keys, err := d.githubSigns(ctx)
	if err != nil {
		return refused("GitHub's keys were not read, so nothing says which run asks: " + err.Error())
	}
	token, err := jwt.ParseSigned(said.Value, []jose.SignatureAlgorithm{jose.RS256})
	if err != nil {
		return refused("the statement of the run that asks does not read as one")
	}
	var claims jwt.Claims
	var run struct {
		Workflow string `json:"workflow_ref"`
	}
	if err := token.Claims(keys, &claims, &run); err != nil {
		return refused("the statement of the run that asks is not signed by GitHub")
	}
	err = claims.ValidateWithLeeway(jwt.Expected{Issuer: signerIssuer, Time: time.Now()}, statementLeeway)
	switch {
	case errors.Is(err, jwt.ErrInvalidIssuer):
		return refused("the statement of the run that asks is not from GitHub Actions")
	case err != nil || claims.Expiry == nil:
		return refused("the statement of the run that asks is out of its time")
	case len(claims.Audience) != 1 || claims.Audience[0] != image:
		return refused("the statement of the run that asks is for something else")
	case run.Workflow != d.Source.Deploys():
		return refused("the run that asks is not " + d.Source.Deploys() + ", which deploys only what was approved")
	}
	fmt.Fprintln(d.Out, "GitHub says the approved Deploy run asks.")
	return nil
}

// githubSigns is the keys GitHub signs its statements with, read now.
func (d *Deployer) githubSigns(ctx context.Context) (*jose.JSONWebKeySet, error) {
	staged, err := atomicfile.Create(filepath.Join(d.Runtime, "severino-hq-keys"), 0o600)
	if err != nil {
		return nil, err
	}
	defer staged.Discard()
	if err := download(ctx, d.GitHub, githubKeys, staged.File); err != nil {
		return nil, err
	}
	data, err := os.ReadFile(staged.Temporary())
	if err != nil {
		return nil, err
	}
	keys := &jose.JSONWebKeySet{}
	return keys, json.Unmarshal(data, keys)
}
