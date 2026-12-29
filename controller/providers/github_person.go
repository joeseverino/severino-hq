package providers

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"net/http"
	"net/url"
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
	githubExchange = "https://github.com/login/oauth/access_token"
	// githubCodeSlot and githubGrantSlot are where each is sealed on the
	// person's record (provider_adapters.github).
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
var errGrantEnded = &ProviderError{Message: "GitHub ended this connection."}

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
	return Result{}, &ProviderError{Message: "HQ handed over nothing to connect or end"}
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
	if err := r.keepGrant(ctx, kept, sealed, grant); err != nil {
		return Result{}, err
	}
	return Result{Changed: true, Message: "Connected as @" + who.Login + "."}, nil
}

func (r *Registry) githubDisconnect(ctx context.Context, c githubConnection, person int, sealed string) (Result, error) {
	ended := Result{Changed: true, Message: "Disconnected."}
	token, err := r.githubPersonToken(ctx, c, person, sealed)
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

// githubEnd ends the whole grant token is of. One GitHub knows nothing of is
// already ended.
func (r *Registry) githubEnd(ctx context.Context, c githubConnection, token string) error {
	id, err := r.githubClientID(ctx, c)
	headers := githubHeaders("")
	headers["Authorization"] = "Basic " + base64.StdEncoding.EncodeToString([]byte(id+":"+c.clientSecret.Reveal()))
	as := &githubapi.ClientWithResponses{ClientInterface: &githubapi.Client{Server: githubAPI + "/", Client: vendorDoer{r: r, err: err, headers: headers, exchange: r.githubExchange("")}}}
	_, err = replyBody(as.AppsDeleteAuthorizationWithResponse(ctx, id, githubapi.AppsDeleteAuthorizationJSONRequestBody{AccessToken: token}))
	if httpStatus(err) == http.StatusNotFound {
		return nil
	}
	return err
}

// githubPersonToken is a person's access token from the grant HQ handed over,
// renewed where it is due, or errGrantEnded once HQ knows GitHub ended it.
func (r *Registry) githubPersonToken(ctx context.Context, c githubConnection, person int, sealed string) (string, error) {
	opened, err := r.Opener.Open(sealed, githubAccountKey(person), githubGrantSlot)
	if err != nil {
		return "", &ProviderError{Message: "the GitHub grant could not be opened", Err: err}
	}
	var grant githubGrant
	if err := json.Unmarshal(opened, &grant); err != nil {
		return "", &ProviderError{Message: "the GitHub grant could not be read"}
	}
	mask.Learn(grant.Access)
	mask.Learn(grant.Refresh)
	if r.Now().Add(githubGrantSpare).Before(grant.Expires) {
		return grant.Access, nil
	}
	renewed, err := r.githubGranted(ctx, c, url.Values{"grant_type": {"refresh_token"}, "refresh_token": {grant.Refresh}})
	kept := runtime.GitHubGrantKept{Person: person, Was: &sealed}
	if errors.Is(err, errGrantEnded) {
		return "", errors.Join(err, runtime.KeepGrant(ctx, kept))
	}
	if err != nil {
		return "", err
	}
	return renewed.Access, r.keepGrant(ctx, kept, sealed, renewed)
}

// keepGrant hands HQ grant as kept's, sealed to the key under was sealed to.
func (r *Registry) keepGrant(ctx context.Context, kept runtime.GitHubGrantKept, under string, grant githubGrant) error {
	plain, err := json.Marshal(grant)
	if err != nil {
		return err
	}
	sealed, err := r.Opener.Seal(under, plain, githubAccountKey(kept.Person), githubGrantSlot)
	if err != nil {
		return &ProviderError{Message: "the GitHub grant could not be sealed", Err: err}
	}
	kept.Now = &sealed
	return runtime.KeepGrant(ctx, kept)
}

func (r *Registry) githubClientID(ctx context.Context, c githubConnection) (string, error) {
	app, err := r.githubItself(ctx, c)
	if err == nil && (app.ClientID == "" || c.clientSecret.IsZero()) {
		err = &ProviderError{Message: "HQ's GitHub App has no client secret."}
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
	answer, err := r.HTTP.Request(ctx, githubExchange, http.MethodPost, map[string]string{"User-Agent": githubUserAgent}, form)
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
	case given.Error != "":
		return githubGrant{}, &ProviderError{Message: "GitHub refused the connection. Try again.", Err: errors.New(given.Error)}
	case given.Access == "" || given.Refresh == "" || given.Seconds <= 0:
		return githubGrant{}, &ProviderError{Message: "GitHub gave no grant that renews"}
	}
	return githubGrant{Access: given.Access, Refresh: given.Refresh, Expires: asked.Add(time.Duration(given.Seconds) * time.Second)}, nil
}
