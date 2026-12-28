package providers

import (
	"context"
	"fmt"
	"net/http"
	"net/url"
	"regexp"
	"strings"

	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/edge"
	"github.com/joeseverino/severino-hq/controller/internal/secret"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// Forgejo, as it answers at the version deploy/forgejo runs. Its security
// properties:
//   - HQ asks only for the one repository the connection names, at an https
//     address, and writes there only where the connection manages.
//   - The write token is sent to Forgejo and nowhere else. The read token is
//     what a server fetches with (reading), so the two are never one token.
//   - A token is sent in a header alone, and Forgejo's words for refusing one,
//     which repeat it, are left out, so no address, error or log has one.

func (r *Registry) admitForgejo() {
	read(r, runtime.ResourceKindForgejoRepository, r.forgejoRepositories)
	r.probe(runtime.ConnectionProviderForgejo, r.forgejoProbe)
}

// forgejoRepository is the repository a connection names, asked with token.
type forgejoRepository struct {
	r       *Registry
	kept    connections.GitRepository
	manages bool
	token   secret.Value
}

var forgejoNames = regexp.MustCompile(`^[A-Za-z0-9_-][A-Za-z0-9_.-]*/[A-Za-z0-9_-][A-Za-z0-9_.-]*$`)

// forgejo is the repository the connection ref names, asked with its read token.
func (r *Registry) forgejo(ref string) (*forgejoRepository, error) {
	connection, err := r.Supplied.For(runtime.ConnectionProviderForgejo, ref)
	if err != nil {
		return nil, err
	}
	kept, err := runtime.Need(connection.GitRepository)
	if err != nil {
		return nil, err
	}
	address, err := url.Parse(strings.TrimRight(kept.URL, "/"))
	if err != nil || address.Scheme != "https" || address.Hostname() == "" || address.User != nil || address.RawQuery != "" || address.Fragment != "" {
		return nil, &ProviderError{Message: "Forgejo's address is not one that starts with https://", Failure: runtime.FailureClassAddress}
	}
	if !forgejoNames.MatchString(kept.Repository) {
		return nil, &ProviderError{Message: "the repository is not written as OWNER/NAME", Failure: runtime.FailureClassAddress}
	}
	kept.URL = address.String()
	return &forgejoRepository{r: r, kept: kept, manages: connection.Manages, token: kept.ReadToken}, nil
}

// writing is the repository asked with the token that writes there.
func (f forgejoRepository) writing() *forgejoRepository {
	f.token = f.kept.WriteToken
	return &f
}

// forgejoAsked is what the repository answers at path, the zero value where
// it answers with nothing.
func forgejoAsked[T any](ctx context.Context, f *forgejoRepository, method, path string, payload any) (T, error) {
	answer, err := f.r.HTTP.Request(ctx, f.kept.URL+"/api/v1/repos/"+f.kept.Repository+path, method, map[string]string{"Authorization": "token " + f.token.Reveal()}, payload)
	if refused := refusedBy(err); refused != nil {
		said := messageSaid(refused.Body)
		if refused.Failure == runtime.FailureClassCredential {
			said = ""
		}
		err = refused.Of("Forgejo", "the request", "", said)
	}
	if err != nil {
		var none T
		return none, err
	}
	return decodeAnswer[T](answer, "Forgejo's answer")
}

// forgejoRepositories is each connection's repository at its default branch's head.
func (r *Registry) forgejoRepositories(ctx context.Context) ([]runtime.ForgejoRepositoryRecord, error) {
	return eachConnection(ctx, r.refs(runtime.ConnectionProviderForgejo), func(ref string) ([]runtime.ForgejoRepositoryRecord, error) {
		f, err := r.forgejo(ref)
		if err != nil {
			return nil, err
		}
		held, err := f.head(ctx, edge.ReverseProxy, "")
		return []runtime.ForgejoRepositoryRecord{{
			ConnectionRef: ref, Repository: f.kept.Repository, URL: f.kept.URL + "/" + f.kept.Repository, DefaultBranch: held.Branch,
			Head: runtime.HeadCommit{Sha: held.Commit}, CaddyFolders: new(held.Files.servers()), ReadAt: stamp(r.Now()),
		}}, err
	})
}

// forgejoProbe is whether HQ can publish through the connection: each token
// does what it is for, and the default branch changes only by a merge, which
// HQ's account may make.
func (r *Registry) forgejoProbe(ctx context.Context, ref string) (ProbeResult, error) {
	f, err := r.forgejo(ref)
	if err != nil {
		return ProbeResult{}, err
	}
	if f.kept.ReadToken == f.kept.WriteToken {
		return ProbeResult{}, &ProviderError{Message: "the two tokens are the same one: a server is handed the read token, so it must only read", Failure: runtime.FailureClassPermission}
	}
	if _, err := f.defaultBranch(ctx); err != nil {
		return ProbeResult{}, fmt.Errorf("the read token: %w", err)
	}
	writing := f.writing()
	// It names no branch, so a token that may make one is told that, and makes none.
	_, err = forgejoAsked[struct{}](ctx, writing, "POST", "/branches", struct{}{})
	if err == nil {
		return ProbeResult{}, &ProviderError{Message: "the address does not answer as Forgejo does", Failure: runtime.FailureClassAddress}
	}
	if httpStatus(err) != http.StatusUnprocessableEntity {
		return ProbeResult{}, fmt.Errorf("the write token cannot write to %s: %w", f.kept.Repository, err)
	}
	branch, err := writing.defaultBranch(ctx)
	switch {
	case err != nil:
		return ProbeResult{}, fmt.Errorf("the write token: %w", err)
	case !branch.Protected || branch.UserCanPush:
		return ProbeResult{}, &ProviderError{Message: branch.Name + " is not protected: HQ needs it to change by a pull request alone", Failure: runtime.FailureClassPermission}
	case !branch.UserCanMerge:
		return ProbeResult{}, &ProviderError{Message: "HQ's account may not merge into " + branch.Name + ": add it to the accounts that may", Failure: runtime.FailureClassPermission}
	}
	return ProbeResult{Detail: f.kept.Repository, Reaches: []string{}}, nil
}
