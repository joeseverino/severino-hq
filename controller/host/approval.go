package host

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"time"

	jose "github.com/go-jose/go-jose/v4"
	"github.com/go-jose/go-jose/v4/jwt"

	"github.com/joeseverino/severino-hq/controller/internal/atomicfile"
)

// The approval of a deploy is held here, by root: whoever comes through the
// runner's sudo rule brings GitHub's signed statement of the run that asks
// (its OIDC token), and root reads who approved that run in GitHub's own
// record of it.
//
// Its security properties:
//   - A person approved the run for approvalEnvironment, or nothing is
//     deployed, whatever the workflow's file says: the record is GitHub's, and
//     a run whose file asks nobody has an empty one. An approval counts from a
//     User alone, so no app and no workflow's token gives one, and one
//     rejection refuses the run.
//   - The run is the one GitHub signed the statement for. Nothing the caller
//     says beside the statement chooses whose approvals are read.
//   - GitHub's record holds the approvals of a run's latest attempt alone, so
//     each attempt that deploys was approved itself: one that re-ran only the
//     failed jobs asked nobody, and is refused.
//   - Every branch's workflow can name the runner and so reach the sudo rule,
//     and GitHub states the branch in its token: none but main's reads as this
//     workflow at main, so an approval given to another workflow's run, for
//     what else the environment guards, deploys nothing.
//   - The statement is for one image by its digest (its audience), and for the
//     minutes GitHub gives it, so one that was read elsewhere deploys nothing
//     else and nothing later.
//   - Who asks is the account sudo ran the command for (SUDO_USER), which sudo
//     sets last: it refuses a caller that sets it for a rule without SETENV
//     (sudo-rs, get_target_environment), and Verify reports a rule with it. An
//     asker nothing tells from the runner is taken for the runner
//     (mayBeRunner).
//   - Anyone else sudo runs it for, and root, holds the host already, and is
//     asked for nothing.
//   - A statement or a run GitHub does not answer for (no answer, a refusal,
//     a rate limit) is refused, and no refusal holds any of the statement's
//     text. Both reads are of what GitHub shows anyone, the repository being
//     public, so root holds no GitHub credential.
const deployWorkflow = ".github/workflows/deploy.yml"

const (
	// approvalEnvironment is the environment a person approves a deploy for
	// (the Approve job of deployWorkflow).
	approvalEnvironment = "production"
	// githubApprovals is GitHub's record of who approved a run, by the
	// repository's full name and the run's id ("Get the review history for a
	// workflow run", GitHub's REST API).
	githubApprovals = "https://api.github.com/repos/%s/actions/runs/%d/approvals"
	// githubKeys is where GitHub publishes the keys it signs statements with
	// (jwks_uri of signerIssuer's openid-configuration).
	githubKeys = signerIssuer + "/.well-known/jwks"
	// runnerUnits is every Actions runner's unit, as its installer names them.
	runnerUnits = "actions.runner.*.service"
	// statementLeeway is how far the host's clock may be from GitHub's.
	statementLeeway = 30 * time.Second
)

// Deploys is the workflow GitHub's statement of an approved deploy names, by
// its repository's full name: the identity Signer goes by too.
func (s Source) Deploys() string { return string(s) + "/" + deployWorkflow + "@" + signerRef }

// approved refuses a deploy of image that asker, the account sudo ran this
// for, may not make: the runner, without GitHub's statement of an approved
// run, which is in what it brought. proven is that GitHub's statement and
// record prove a person approved image, which only the runner is asked for.
func (d *Deployer) approved(ctx context.Context, image, asker string, brought given) (proven bool, err error) {
	if asker == "" {
		return false, nil
	}
	refused := func(why string) (bool, error) {
		return false, fmt.Errorf("refusing to deploy %s: %s", image, why)
	}
	config, err := LoadConfig(d.HostConfig)
	if err != nil {
		return refused("whether the runner asks is not known, since " + err.Error())
	}
	if runner, err := d.mayBeRunner(ctx, config, asker, brought.terminal); err != nil {
		return refused("whether the runner asks is not known, since " + err.Error())
	} else if !runner {
		return false, nil
	}
	var said struct {
		Value string `json:"value"`
	}
	if json.Unmarshal([]byte(brought.statement), &said) != nil || said.Value == "" {
		return refused("the runner brought no statement from GitHub of the run that asks")
	}
	keys := &jose.JSONWebKeySet{}
	if err := d.githubSays(ctx, githubKeys, keys); err != nil {
		return refused("GitHub's keys were not read, so nothing says which run asks: " + err.Error())
	}
	token, err := jwt.ParseSigned(said.Value, []jose.SignatureAlgorithm{jose.RS256})
	if err != nil {
		return refused("the statement of the run that asks does not read as one")
	}
	var claims jwt.Claims
	var run struct {
		Workflow string `json:"workflow_ref"`
		ID       string `json:"run_id"`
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
		return refused("the run that asks is not " + d.Source.Deploys())
	}
	if err := d.personApproved(ctx, run.ID); err != nil {
		return refused(err.Error())
	}
	fmt.Fprintln(d.Out, "GitHub says a person approved the Deploy run that asks.")
	return true, nil
}

// mayBeRunner is whether asker is the runner, or cannot be told from it. Where
// the host names no runner, it is whom any runner systemd holds runs as: a
// person at a terminal is another account, and a runner whose account systemd
// gives by no name could be anyone's. What asks unattended there is still held
// to the runner's proof.
func (d *Deployer) mayBeRunner(ctx context.Context, config Config, asker string, terminal bool) (bool, error) {
	if runner := config.Runner.User; runner != "" {
		return asker == runner, nil
	}
	if !terminal {
		return true, nil
	}
	runners, err := d.runners(ctx)
	return slices.ContainsFunc(runners, func(runner RunnerConfig) bool {
		return runner.User == asker || !userNamed.MatchString(runner.User)
	}), err
}

// personApproved is nil when GitHub's record says a person approved run, the
// id its signed statement gives, for approvalEnvironment and nobody rejected it.
func (d *Deployer) personApproved(ctx context.Context, run string) error {
	id, err := strconv.ParseUint(run, 10, 64)
	if err != nil {
		return errors.New("the statement of the run that asks names no run")
	}
	var reviews []struct {
		State string `json:"state"`
		User  struct {
			Type string `json:"type"`
		} `json:"user"`
		Environments []struct {
			Name string `json:"name"`
		} `json:"environments"`
	}
	if err := d.githubSays(ctx, fmt.Sprintf(githubApprovals, d.Source, id), &reviews); err != nil {
		return fmt.Errorf("GitHub's record of who approved the run that asks was not read, so nothing says a person did: %w", err)
	}
	approved := false
	for _, review := range reviews {
		for _, environment := range review.Environments {
			switch {
			case environment.Name != approvalEnvironment:
			case review.State == "rejected":
				return errors.New("the run that asks was rejected")
			case review.State == "approved" && review.User.Type == "User":
				approved = true
			}
		}
	}
	if !approved {
		return errors.New("no person approved this attempt of the run that asks for " + approvalEnvironment +
			"; run Deploy on main again, or re-run all of its jobs, and approve it")
	}
	return nil
}

// githubSays reads into answer what GitHub answers at address now. Its error
// leaves the address out, which may hold what a statement says.
func (d *Deployer) githubSays(ctx context.Context, address string, answer any) error {
	staged, err := atomicfile.Create(filepath.Join(d.Runtime, "severino-hq-github"), 0o600)
	if err != nil {
		return err
	}
	defer staged.Discard()
	if err := download(ctx, d.GitHub, address, staged.File); err != nil {
		if unanswered, ok := errors.AsType[*url.Error](err); ok {
			return unanswered.Err
		}
		return err
	}
	data, err := os.ReadFile(staged.Temporary())
	if err != nil {
		return err
	}
	return json.Unmarshal(data, answer)
}
