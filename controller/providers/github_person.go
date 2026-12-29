package providers

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"net/http"
	"net/url"
	"slices"
	"strconv"
	"time"

	"github.com/joeseverino/severino-hq/controller/internal/mask"
	"github.com/joeseverino/severino-hq/controller/providers/githubapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// A person's own grant of the GitHub App: GitHub's web application flow, whose
// code the web sealed to this controller. The pair of tokens is opened here
// alone, and leaves only sealed. GitHub ends a pair as it renews it, so the new
// one is HQ's (runtime.KeepGrant) before anything uses it, and an operation
// whose grant HQ would not keep goes no further.

const (
	githubGrantURL = "https://github.com/login/oauth/access_token"
	// githubCodeSlot and githubGrantSlot are where each is sealed on the
	// person's record (provider_adapters/github_account.py).
	githubCodeSlot  = "github:code"
	githubGrantSlot = "github:grant"
	// githubGrantSpare is what an access token has left when it is renewed, so
	// one never ends under the work that holds it.
	githubGrantSpare = 10 * time.Minute
)

// githubGrant is a person's pair of tokens, as it is sealed.
type githubGrant struct {
	Access  string    `json:"access"`
	Refresh string    `json:"refresh"`
	Expires time.Time `json:"expires"`
}

// errGrantEnded is GitHub taking a grant no more: its person revoked it, or it
// went unused past its life.
var errGrantEnded = &ProviderError{Message: "Access ended on GitHub."}

// errAppSecret is GitHub taking HQ's App for no one it knows, without which no
// person's grant is renewed or narrowed.
var errAppSecret = &ProviderError{Message: "HQ's GitHub App has no working client secret."}

// asApp is why what a person decided is merged as HQ's App.
type asApp runtime.GitHubAsApp

func (a asApp) Error() string { return "merged as HQ's GitHub App: " + string(a) }

// githubPersonMerge is what a person's token holds: Contents write alone merges
// (docs.github.com/en/rest/authentication/permissions-required-for-github-apps).
var githubPersonMerge = githubapi.AppPermissions{Contents: githubapi.AppPermissionsContentsWrite}

func githubAccountKey(person int) string { return "github-account-" + strconv.Itoa(person) }

// githubAccount connects a person's GitHub account, or ends their grant.
func (r *Registry) githubAccount(ctx context.Context, spec runtime.GitHubAccountSpec, _ Object) (Result, error) {
	asked, err := runtime.AskedFrom(ctx, runtime.Pending_Input.AsAccountInput)
	if err != nil {
		return Result{}, err
	}
	c, err := r.githubConnection("")
	if err != nil {
		return Result{}, err
	}
	switch {
	case asked != nil && asked.Code != nil:
		return r.githubConnect(ctx, c, spec.Person, *asked.Code)
	case asked != nil && asked.Grant != nil:
		return r.githubDisconnect(ctx, c, spec.Person, *asked.Grant)
	}
	return Result{}, &ProviderError{Message: "HQ no longer holds this GitHub sign-in. Connect the account again."}
}

func (r *Registry) githubConnect(ctx context.Context, c githubConnection, person int, sealed string) (Result, error) {
	opened, err := r.Opener.Open(sealed, githubAccountKey(person), githubCodeSlot)
	if err != nil {
		return Result{}, &ProviderError{Message: "GitHub's code could not be opened", Err: err}
	}
	var sent map[string]string
	if err := json.Unmarshal(opened, &sent); err != nil {
		return Result{}, &ProviderError{Message: "GitHub's code could not be read"}
	}
	form := url.Values{}
	for name, value := range sent {
		form.Set(name, value)
	}
	mask.Learn(form.Get("code"))
	mask.Learn(form.Get("code_verifier"))
	grant, err := r.githubGranted(ctx, c, form)
	if err != nil {
		return Result{}, err
	}
	who, err := json200(r.githubClient(grant.Access, false, nil).UsersGetAuthenticatedWithResponse(ctx))
	if err != nil {
		return Result{}, err
	}
	if who.ID == 0 || who.Login == "" {
		return Result{}, &ProviderError{Message: "GitHub named nobody for this grant"}
	}
	kept := runtime.GitHubGrantKept{Person: person, Account: &runtime.GitHubAccount{ID: who.ID, Login: who.Login}}
	if _, err := r.keepGrant(ctx, kept, sealed, grant); err != nil {
		return Result{}, err
	}
	return Result{Changed: true, Message: "Connected as @" + who.Login + "."}, nil
}

func (r *Registry) githubDisconnect(ctx context.Context, c githubConnection, person int, sealed string) (Result, error) {
	ended := Result{Changed: true, Message: "Disconnected."}
	token, _, err := r.githubPersonToken(ctx, c, person, sealed)
	if errors.Is(err, errGrantEnded) {
		return ended, nil
	}
	if err == nil {
		err = r.githubEnd(ctx, c, token)
	}
	if err != nil {
		// It ends here whatever GitHub said, so nothing waits to ask again.
		unconfirmed := &ProviderError{}
		if refused, ok := errors.AsType[*ProviderError](err); ok {
			unconfirmed.Failure, unconfirmed.HTTPStatus = refused.Failure, refused.HTTPStatus
		}
		unconfirmed.Message, unconfirmed.Err = "Disconnected here, but GitHub did not confirm it. Revoke HQ's app in your GitHub settings.", err
		return Result{}, unconfirmed
	}
	return ended, nil
}

// personal is the token the person whose decision the claimed change is merges
// it by, for the repository alone, and whom it is merged as: no token and why
// where that is HQ's App. Only what ends their standing there, each
// GitHub's or HQ's own word, is the App's to take over; any other failure is
// the action's, which has written nothing yet.
func (g *githubRepository) personal(ctx context.Context) (string, runtime.GitHubMadeAs, error) {
	author := runtime.AuthorFrom(ctx)
	if author == nil || author.Grant == nil {
		as := runtime.GitHubMadeAs{}
		if author != nil {
			as.Because = author.Withheld
		}
		return "", as, nil
	}
	token, err := g.narrowed(ctx, *author)
	if why, app := errors.AsType[asApp](err); app {
		return "", runtime.GitHubMadeAs{Because: new(runtime.GitHubAsApp(why))}, nil
	}
	return token, runtime.GitHubMadeAs{Login: author.Login}, err
}

// narrowed is the person's token for the repository alone, or asApp.
func (g *githubRepository) narrowed(ctx context.Context, author runtime.GitHubAuthor) (string, error) {
	access, held, err := g.r.githubPersonToken(ctx, g.c, author.Person, *author.Grant)
	g.held = held
	var repository githubapi.FullRepository
	if err == nil {
		repository, err = json200(g.r.githubClient(access, false, nil).ReposGetWithResponse(ctx, g.owner, g.repo))
		if httpStatus(err) == http.StatusUnauthorized {
			// Revoked before it was due, and GitHub's word of it never came.
			err = githubGrantOver(ctx, author.Person, held)
		}
	}
	// Only GitHub's own false is a no. Where it does not say, whether it narrows
	// the token below decides.
	if push := repository.Permissions.Push; err == nil && push != nil && !*push {
		err = asApp(runtime.GitHubAsAppNoAccess)
	}
	var scoped githubapi.Authorization
	if err == nil {
		id, as := g.r.githubAsClient(ctx, g.c)
		scoped, err = json200(as.AppsScopeTokenWithResponse(ctx, id, githubapi.AppsScopeTokenJSONRequestBody{AccessToken: access, Target: g.owner, Repositories: []string{g.repo}, Permissions: githubPersonMerge}))
		mask.Learn(scoped.Token)
		if httpStatus(err) == http.StatusUnauthorized {
			err = errAppSecret
		}
	}
	refused, _ := errors.AsType[*ProviderError](err)
	switch {
	case errors.Is(err, errGrantEnded):
		return "", asApp(runtime.GitHubAsAppEnded)
	case errors.Is(err, errAppSecret):
		return "", asApp(runtime.GitHubAsAppNoSecret)
	case refused != nil && !refused.Limited && slices.Contains([]int{http.StatusForbidden, http.StatusNotFound, http.StatusUnprocessableEntity}, httpStatus(err)):
		return "", asApp(runtime.GitHubAsAppNoAccess)
	case err == nil && scoped.Token == "":
		err = &ProviderError{Message: "GitHub did not narrow the person's token"}
	}
	return scoped.Token, err
}

// githubAsClient is the client authenticated as the App's client, by its
// secret, and the client's id.
func (r *Registry) githubAsClient(ctx context.Context, c githubConnection) (string, *githubapi.ClientWithResponses) {
	id, err := r.githubClientID(ctx, c)
	headers := githubHeaders("")
	headers["Authorization"] = "Basic " + base64.StdEncoding.EncodeToString([]byte(id+":"+c.clientSecret.Reveal()))
	return id, &githubapi.ClientWithResponses{ClientInterface: &githubapi.Client{Server: githubAPI + "/", Client: vendorDoer{r: r, err: err, headers: headers, exchange: r.githubExchange("")}}}
}

// githubEnd ends the whole grant token is of. GitHub refuses one already ended
// with the 422 it answers a caller it slows down with too, so whether it still
// takes the token tells the two apart.
// https://docs.github.com/en/rest/apps/oauth-applications#delete-an-app-authorization
func (r *Registry) githubEnd(ctx context.Context, c githubConnection, token string) error {
	id, as := r.githubAsClient(ctx, c)
	_, err := replyBody(as.AppsDeleteAuthorizationWithResponse(ctx, id, githubapi.AppsDeleteAuthorizationJSONRequestBody{AccessToken: token}))
	if err != nil {
		if _, ended := json200(r.githubClient(token, false, nil).UsersGetAuthenticatedWithResponse(ctx)); httpStatus(ended) == http.StatusUnauthorized {
			return nil
		}
	}
	return err
}

// githubPersonToken is a person's access token from the grant HQ handed over,
// renewed where it is due, and the grant as HQ now holds it, or errGrantEnded
// once HQ knows GitHub ended it.
func (r *Registry) githubPersonToken(ctx context.Context, c githubConnection, person int, sealed string) (token, held string, err error) {
	opened, err := r.Opener.Open(sealed, githubAccountKey(person), githubGrantSlot)
	if err != nil {
		return "", "", &ProviderError{Message: "the GitHub grant could not be opened", Err: err}
	}
	var grant githubGrant
	if err := json.Unmarshal(opened, &grant); err != nil {
		return "", "", &ProviderError{Message: "the GitHub grant could not be read"}
	}
	mask.Learn(grant.Access)
	mask.Learn(grant.Refresh)
	if r.Now().Add(githubGrantSpare).Before(grant.Expires) {
		return grant.Access, sealed, nil
	}
	renewed, err := r.githubGranted(ctx, c, url.Values{"grant_type": {"refresh_token"}, "refresh_token": {grant.Refresh}})
	if errors.Is(err, errGrantEnded) {
		return "", "", githubGrantOver(ctx, person, sealed)
	}
	if err != nil {
		return "", "", err
	}
	held, err = r.keepGrant(ctx, runtime.GitHubGrantKept{Person: person, Was: &sealed}, sealed, renewed)
	return renewed.Access, held, err
}

// githubGrantOver is errGrantEnded once HQ is told GitHub ended the grant.
func githubGrantOver(ctx context.Context, person int, sealed string) error {
	return errors.Join(errGrantEnded, runtime.KeepGrant(ctx, runtime.GitHubGrantKept{Person: person, Was: &sealed}))
}

// keepGrant hands HQ grant as kept's, sealed to the key under was sealed to,
// and is what it was sealed as.
func (r *Registry) keepGrant(ctx context.Context, kept runtime.GitHubGrantKept, under string, grant githubGrant) (string, error) {
	plain, err := json.Marshal(grant)
	if err != nil {
		return "", err
	}
	sealed, err := r.Opener.Seal(under, plain, githubAccountKey(kept.Person), githubGrantSlot)
	if err != nil {
		return "", &ProviderError{Message: "the GitHub grant could not be sealed", Err: err}
	}
	kept.Now = &sealed
	return sealed, runtime.KeepGrant(ctx, kept)
}

func (r *Registry) githubClientID(ctx context.Context, c githubConnection) (string, error) {
	app, err := r.githubItself(ctx, c)
	if err == nil && (app.ClientID == "" || c.clientSecret.IsZero()) {
		err = errAppSecret
	}
	return app.ClientID, err
}

// githubGranted is the pair GitHub gives for form, a code or a refresh token.
// GitHub answers a refusal with 200 and its name.
func (r *Registry) githubGranted(ctx context.Context, c githubConnection, form url.Values) (githubGrant, error) {
	id, err := r.githubClientID(ctx, c)
	if err != nil {
		return githubGrant{}, err
	}
	form.Set("client_id", id)
	form.Set("client_secret", c.clientSecret.Reveal())
	asked := r.Now()
	answer, err := r.HTTP.Request(ctx, githubGrantURL, http.MethodPost, map[string]string{"User-Agent": githubUserAgent}, form)
	if refused := refusedBy(err); refused != nil {
		return githubGrant{}, refused.Of("GitHub", "the token request", "", messageSaid(refused.Body))
	}
	if err != nil {
		return githubGrant{}, err
	}
	given, err := decodeAs[struct {
		Access  string `json:"access_token"`
		Refresh string `json:"refresh_token"`
		Seconds int    `json:"expires_in"`
		Error   string `json:"error"`
	}](answer, "GitHub's token answer is unreadable")
	mask.Learn(given.Access)
	mask.Learn(given.Refresh)
	switch {
	case err != nil:
		return githubGrant{}, err
	case given.Error == "bad_refresh_token":
		return githubGrant{}, errGrantEnded
	case given.Error == "incorrect_client_credentials":
		return githubGrant{}, errAppSecret
	case given.Error != "":
		return githubGrant{}, &ProviderError{Message: "GitHub refused the connection. Try again.", Err: errors.New(given.Error)}
	case given.Access == "" || given.Refresh == "" || given.Seconds <= 0:
		return githubGrant{}, &ProviderError{Message: "GitHub gave no grant that renews"}
	}
	return githubGrant{Access: given.Access, Refresh: given.Refresh, Expires: asked.Add(time.Duration(given.Seconds) * time.Second)}, nil
}
