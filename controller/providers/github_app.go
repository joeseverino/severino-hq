package providers

import (
	"context"
	"crypto/rsa"
	"crypto/sha256"
	"crypto/x509"
	"encoding/base64"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"time"

	jose "github.com/go-jose/go-jose/v4"
	"github.com/go-jose/go-jose/v4/jwt"
	"golang.org/x/crypto/ssh"

	"github.com/joeseverino/severino-hq/controller/host"
	"github.com/joeseverino/severino-hq/controller/internal/mask"
	"github.com/joeseverino/severino-hq/controller/internal/secret"
	"github.com/joeseverino/severino-hq/controller/providers/githubapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// A GitHub App as a connection. The app's private key is rendered beside the
// SSH identities, root's and readable by this account alone, and read only to
// sign the JWT.
// Every installation token is minted for exactly the repositories and
// permissions a call names, and reused only by calls naming the same ones
// within the same sweep.

const (
	// githubAPI is the server GitHub's REST description names.
	githubAPI        = githubapi.ServerURL
	githubAPIVersion = "2022-11-28"
	// GitHub refuses a JWT that expires more than ten minutes out, or one
	// issued in the future by a skewed clock; backdating absorbs the skew.
	githubJWTBackdate = 60 * time.Second
	githubJWTLifetime = 540 * time.Second
)

// githubConnection is one GitHub App connection: the ref its signing key is
// rendered under, the app it signs for, and where the connection holds them,
// the client secret a person's grant is made with and the identity that opens a
// failed run's sealed failure logs.
type githubConnection struct {
	ref          string
	appID        string
	clientSecret secret.Value
	failureLogs  secret.Value
}

func (r *Registry) admitGitHub() {
	r.probe(runtime.ConnectionProviderGitHubApp, r.githubProbe)
	r.githubPassReaders()
	read(r, runtime.ResourceKindGitHubDelivery, r.githubDeliveryInventory)
	read(r, runtime.ResourceKindGitHubWebhook, r.githubWebhook)
	read(r, runtime.ResourceKindGitHubInstallation, r.githubInstalled)
	read(r, runtime.ResourceKindGitHubAllowance, r.githubAllowances)
	r.tally(runtime.ResourceKindGitHubAllowance)
	act(r, runtime.ActionGitHubDeliveryReconcile, r.githubDeliveryReconcile)
	act(r, runtime.ActionGitHubPullRequestMerge, r.githubMerge)
	act(r, runtime.ActionGitHubProposalPropose, r.githubPropose)
	act(r, runtime.ActionGitHubWorkflowWrite, r.githubWrite)
	act(r, runtime.ActionGitHubDeploymentReconcile, r.githubDeploy)
	act(r, runtime.ActionGitHubFirewallPathSave, r.firewallSave)
	act(r, runtime.ActionGitHubAccountReconcile, r.githubAccount)
}

func (r *Registry) githubConnection(ref string) (githubConnection, error) {
	connection, err := r.Supplied.For(runtime.ConnectionProviderGitHubApp, ref)
	if err != nil {
		return githubConnection{}, err
	}
	app, err := runtime.Need(connection.GitHubApp)
	if err != nil {
		return githubConnection{}, err
	}
	if _, err := strconv.ParseUint(app.AppID, 10, 64); err != nil {
		return githubConnection{}, &ProviderError{Message: "GitHub App app_id is not a number"}
	}
	return githubConnection{ref: connection.Ref, appID: app.AppID, clientSecret: app.ClientSecret, failureLogs: app.FailureLogIdentity}, nil
}

// signingKey is the path a connection's key is rendered at, reachable only
// under the connection's own name.
func (r *Registry) signingKey(ref string, public bool) (string, error) {
	if ref == "" || strings.ContainsAny(ref, `/\`) || strings.HasPrefix(ref, ".") {
		return "", &ProviderError{Message: "invalid signing connection"}
	}
	if _, ok := r.Supplied.Get(ref); !ok {
		return "", &ProviderError{Message: "signing connection " + ref, Err: runtime.ErrNoSuchConnection}
	}
	dir := r.Env.SSHDir
	if dir == "" {
		return "", &ProviderError{Err: runtime.ErrSettingMissing}
	}
	name := ref + ".key"
	if public {
		name += ".pub"
	}
	return filepath.Join(dir, name), nil
}

// GitHubApp is what signs as a GitHub App: its id and its private key.
type GitHubApp struct {
	ID  string
	Key *rsa.PrivateKey
}

// jwt is a short-lived JWT naming the app, signed RS256 with its key.
func (app GitHubApp) jwt(now time.Time) (string, error) {
	signer, err := jose.NewSigner(jose.SigningKey{Algorithm: jose.RS256, Key: app.Key}, (&jose.SignerOptions{}).WithType("JWT"))
	token := ""
	if err == nil {
		token, err = jwt.Signed(signer).Claims(jwt.Claims{
			Issuer:   app.ID,
			IssuedAt: jwt.NewNumericDate(now.Add(-githubJWTBackdate)),
			Expiry:   jwt.NewNumericDate(now.Add(githubJWTLifetime)),
		}).Serialize()
	}
	if err != nil {
		return "", &ProviderError{Message: "the JWT for GitHub App " + app.ID + " could not be signed"}
	}
	return token, nil
}

// githubNoGrant is a permission set naming nothing, as the token request encodes it.
const githubNoGrant = "{}"

// mintGitHubToken is an installation token for exactly these repositories
// (names within the installation's account) and permissions, with the moment
// GitHub says it expires. No repositories is every repository the installation
// covers; no permissions is refused, since GitHub would grant all of the
// installation's.
func (r *Registry) mintGitHubToken(ctx context.Context, app GitHubApp, installation int, repositories []string, permissions githubapi.AppPermissions) (githubapi.InstallationToken, error) {
	if grant, _ := json.Marshal(permissions); string(grant) == githubNoGrant {
		return githubapi.InstallationToken{}, &ProviderError{Message: "a GitHub token names its permissions"}
	}
	bearer, err := app.jwt(r.Now())
	body := githubapi.AppsCreateInstallationAccessTokenJSONRequestBody{Repositories: repositories, Permissions: permissions}
	token, err := json201(r.githubClient(bearer, false, err).AppsCreateInstallationAccessTokenWithResponse(ctx, strconv.Itoa(installation), body))
	if err != nil {
		return githubapi.InstallationToken{}, err
	}
	if token.Token == "" {
		return githubapi.InstallationToken{}, &ProviderError{Message: "GitHub did not issue an installation token"}
	}
	mask.Learn(token.Token)
	return token, nil
}

// githubApp is the app a connection signs as, its key read from where the
// connection's name points.
func (r *Registry) githubApp(c githubConnection) (GitHubApp, error) {
	path, err := r.signingKey(c.ref, false)
	if err != nil {
		return GitHubApp{}, err
	}
	key, err := r.appKey(path)
	if err != nil {
		return GitHubApp{}, &ProviderError{Message: "the signing key for " + c.ref + " cannot be read"}
	}
	return GitHubApp{ID: c.appID, Key: key}, nil
}

// githubJWT is a short-lived JWT naming the connection's app.
func (r *Registry) githubJWT(c githubConnection) (string, error) {
	app, err := r.githubApp(c)
	if err != nil {
		return "", err
	}
	return app.jwt(r.Now())
}

// appKeyFile is a key this controller has read, and the file it was read from.
type appKeyFile struct {
	file os.FileInfo
	key  *rsa.PrivateKey
}

// appKey is the key at path, read again only once the file there is another:
// the renderer replaces it whole, and it is told apart before it is read.
func (r *Registry) appKey(path string) (*rsa.PrivateKey, error) {
	file, err := os.Stat(path)
	if err != nil {
		return nil, err
	}
	held, _ := r.appKeys.Load(path)
	if held, ok := held.(appKeyFile); ok && os.SameFile(held.file, file) && held.file.ModTime().Equal(file.ModTime()) {
		return held.key, nil
	}
	key, err := readSigningKey(path)
	if err == nil {
		r.appKeys.Store(path, appKeyFile{file, key})
	}
	return key, err
}

// readSigningKey is the RSA key a PKCS#8 PEM file holds, as the secrets
// renderer writes it.
func readSigningKey(path string) (*rsa.PrivateKey, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	block, _ := pem.Decode(data)
	if block == nil || block.Type != "PRIVATE KEY" {
		return nil, errors.New("not a PKCS#8 PEM key")
	}
	parsed, err := x509.ParsePKCS8PrivateKey(block.Bytes)
	if err != nil {
		return nil, err
	}
	key, ok := parsed.(*rsa.PrivateKey)
	if !ok {
		return nil, errors.New("not an RSA key")
	}
	return key, nil
}

// githubHeaders is what every request to GitHub's API sends, under a bearer
// when it has one.
func githubHeaders(bearer string) map[string]string {
	headers := map[string]string{
		"Accept":               "application/vnd.github+json",
		"X-GitHub-Api-Version": githubAPIVersion,
		"User-Agent":           githubUserAgent,
	}
	if bearer != "" {
		headers["Authorization"] = "Bearer " + bearer
	}
	return headers
}

// githubClient is GitHub's generated client under one bearer: an
// installation token, the app's JWT, or none for an anonymous read. Every
// call fails with err when there is one. Under a token that spends, each call
// passes the fuse of the installation it spends.
func (r *Registry) githubClient(bearer string, spends bool, err error) *githubapi.ClientWithResponses {
	fuse := ""
	if spends {
		fuse = bearer
	}
	doer := vendorDoer{r: r, err: err, headers: githubHeaders(bearer), exchange: r.githubExchange(fuse)}
	return &githubapi.ClientWithResponses{ClientInterface: &githubapi.Client{Server: githubAPI + "/", Client: doer}}
}

// githubAsApp is the client authenticated as the app itself, on the app's
// own allowance rather than an installation's.
func (r *Registry) githubAsApp(c githubConnection) *githubapi.ClientWithResponses {
	bearer, err := r.githubJWT(c)
	return r.githubClient(bearer, false, err)
}

// githubAs is the client under a token scoped to exactly these repositories
// and permissions.
func (r *Registry) githubAs(ctx context.Context, c githubConnection, repositories []string, permissions githubapi.AppPermissions) *githubapi.ClientWithResponses {
	token, err := r.githubToken(ctx, c, repositories, permissions)
	return r.githubClient(token, true, err)
}

// githubRepositoryName is (owner, repository) from owner/repository.
func githubRepositoryName(name string) (string, string, error) {
	owner, repo, ok := host.RepositoryName(strings.TrimSpace(name))
	if !ok {
		return "", "", &ProviderError{Message: fmt.Sprintf("%q is not an owner/repository name", name)}
	}
	return owner, repo, nil
}

func installationKey(c githubConnection, owner, repo string) string {
	return "github_app.installation|" + c.ref + "|" + owner + "|" + repo
}

// githubInstallation is the installation covering one repository, asked of
// GitHub once per sweep.
func (r *Registry) githubInstallation(ctx context.Context, c githubConnection, owner, repo string) (int, error) {
	return cached(ctx, installationKey(c, owner, repo), func() (int, error) {
		installation, err := json200(r.githubAsApp(c).AppsGetRepoInstallationWithResponse(ctx, owner, repo))
		if err != nil {
			return 0, err
		}
		if installation.ID == 0 {
			return 0, &ProviderError{Message: "the GitHub App is not installed on " + owner + "/" + repo}
		}
		return installation.ID, nil
	})
}

// notInstalled is the name of a repository the App is not installed on.
type notInstalled string

func (n notInstalled) Error() string { return "The GitHub App is not installed on " + string(n) + "." }

// githubInstalledOn is a repository the App is installed on, by its name.
func (r *Registry) githubInstalledOn(ctx context.Context, name string) (*githubRepository, error) {
	c, err := r.githubConnection("")
	if err != nil {
		return nil, err
	}
	owner, repo, err := githubRepositoryName(name)
	if err != nil {
		return nil, err
	}
	if _, err := r.githubInstallation(ctx, c, owner, repo); httpStatus(err) == http.StatusNotFound {
		return nil, notInstalled(name)
	} else if err != nil {
		return nil, err
	}
	return &githubRepository{r: r, c: c, name: name, owner: owner, repo: repo}, nil
}

// writesAs has every request of an action on the repository, its queries too,
// carry one token of the App's that holds permissions, but its merge, which is
// the person's whose decision the action is. Whose is settled here, before
// anything is written, so no pull request is opened that then cannot merge.
func (g *githubRepository) writesAs(ctx context.Context, permissions githubapi.AppPermissions) error {
	token, err := g.r.githubToken(ctx, g.c, []string{g.name}, permissions)
	g.token, g.grant, g.api = token, permissions, g.r.githubClient(token, true, err)
	g.merges = g.api
	if err != nil {
		return err
	}
	token, g.as, err = g.personal(ctx)
	if token != "" {
		g.merges = g.r.githubClient(token, true, err)
	}
	return err
}

// tokenFor is a token for the repository alone that holds permissions: the
// one writesAs minted, or one of its own.
func (g *githubRepository) tokenFor(ctx context.Context, permissions githubapi.AppPermissions) (string, error) {
	if g.token != "" && g.grant == permissions {
		return g.token, nil
	}
	return g.r.githubToken(ctx, g.c, []string{g.name}, permissions)
}

// githubMint is an installation token the connection's app mints for its scope.
func (r *Registry) githubMint(ctx context.Context, c githubConnection, installation int, repositories []string, permissions githubapi.AppPermissions) (string, error) {
	app, err := r.githubApp(c)
	if err != nil {
		return "", err
	}
	token, err := r.mintGitHubToken(ctx, app, installation, repositories, permissions)
	if err == nil {
		r.githubSpend().minted(token.Token, c.ref, installation)
	}
	return token.Token, err
}

// githubToken is a token for exactly these repositories and permissions,
// minted once per sweep for each distinct scope. Every repository shares one
// owner: a token spanning two installations is two accounts' authority.
func (r *Registry) githubToken(ctx context.Context, c githubConnection, repositories []string, permissions githubapi.AppPermissions) (string, error) {
	names := slices.Compact(slices.Sorted(slices.Values(repositories)))
	grant, _ := json.Marshal(permissions)
	if len(names) == 0 || string(grant) == githubNoGrant {
		return "", &ProviderError{Message: "a GitHub token names its repositories and its permissions"}
	}
	owner, repos := "", make([]string, len(names))
	for i, name := range names {
		named, repo, err := githubRepositoryName(name)
		if err != nil {
			return "", err
		}
		if i > 0 && named != owner {
			return "", &ProviderError{Message: "one GitHub token covers one account's repositories"}
		}
		owner, repos[i] = named, repo
	}
	key := "github_app.token|" + c.ref + "|" + strings.Join(names, ",") + "|" + string(grant)
	return cached(ctx, key, func() (string, error) {
		installation, err := r.githubInstallation(ctx, c, owner, repos[0])
		if err != nil {
			return "", err
		}
		return r.githubMint(ctx, c, installation, repos, permissions)
	})
}

// githubCover is one installation of the app and the repositories it lets
// the app reach, as owner/name.
type githubCover struct {
	installation githubapi.Installation
	account      string
	repositories []string
}

// githubCovers is each installation of the app with the repositories it
// covers, listed once per sweep: choosing repositories on GitHub decides what
// HQ reads. Each installation is listed under a token that can read metadata
// only, and the installation found for each repository is kept for the sweep.
func (r *Registry) githubCovers(ctx context.Context, c githubConnection) ([]githubCover, error) {
	return cached(ctx, "github_app.covers|"+c.ref, func() ([]githubCover, error) {
		installations, err := r.githubInstallations(ctx, c)
		if err != nil {
			return nil, err
		}
		covers := []githubCover{}
		for _, installation := range installations {
			if installation.ID == 0 {
				continue
			}
			cover := githubCover{installation: installation, repositories: []string{}}
			account, err := githubNamed(installation.Account)
			if err != nil {
				return nil, err
			}
			cover.account = account.Login
			r.githubSpend().named(installation.ID, account.Login)
			token, err := r.githubMint(ctx, c, installation.ID, nil, githubapi.AppPermissions{Metadata: githubapi.AppPermissionsMetadataRead})
			if err != nil {
				return nil, err
			}
			client := r.githubClient(token, true, nil)
			repositories, err := paged("GitHub", githubListPage, func(page int) ([]string, error) {
				listed, err := json200(client.AppsListReposAccessibleToInstallationWithResponse(ctx, &githubapi.AppsListReposAccessibleToInstallationParams{PerPage: new(githubListPage), Page: new(page)}))
				names := make([]string, len(listed.Repositories))
				for i, repository := range listed.Repositories {
					names[i] = repository.FullName
				}
				return names, err
			})
			if err != nil {
				return nil, err
			}
			for _, name := range repositories {
				owner, repo, err := githubRepositoryName(name)
				if err != nil {
					continue
				}
				cover.repositories = append(cover.repositories, name)
				_, _ = cached(ctx, installationKey(c, owner, repo), func() (int, error) { return installation.ID, nil })
			}
			slices.Sort(cover.repositories)
			covers = append(covers, cover)
		}
		return covers, nil
	})
}

// githubInstallationRepositories is every repository the app's installations
// cover, as owner/name.
func (r *Registry) githubInstallationRepositories(ctx context.Context, c githubConnection) ([]string, error) {
	covers, err := r.githubCovers(ctx, c)
	if err != nil {
		return nil, err
	}
	found := []string{}
	for _, cover := range covers {
		found = append(found, cover.repositories...)
	}
	return slices.Compact(slices.Sorted(slices.Values(found))), nil
}

// githubInstalled is each installation of the app: the account it is on, the
// repositories it lets the app reach and the permissions it grants. Every
// call is one the repository read already makes, so a sweep reading both
// lists each installation once.
func (r *Registry) githubInstalled(ctx context.Context) ([]runtime.GitHubInstallationRecord, error) {
	c, err := r.githubConnection("")
	if err != nil {
		return nil, err
	}
	covers, err := r.githubCovers(ctx, c)
	if err != nil {
		return nil, err
	}
	records := make([]runtime.GitHubInstallationRecord, len(covers))
	for i, cover := range covers {
		records[i] = runtime.GitHubInstallationRecord{
			ConnectionRef: c.ref,
			Installation:  cover.installation.ID,
			Account:       cover.account,
			App:           cover.installation.AppSlug,
			URL:           cover.installation.HTMLURL,
			Selection:     runtime.GitHubInstallationRecordSelection(cover.installation.RepositorySelection),
			Repositories:  cover.repositories,
			Permissions:   cover.installation.Permissions,
		}
	}
	return records, nil
}

// githubInstallations is every installation of the connection's app, listed
// once a sweep.
func (r *Registry) githubInstallations(ctx context.Context, c githubConnection) ([]githubapi.Installation, error) {
	return cached(ctx, "github_app.installations|"+c.ref, func() ([]githubapi.Installation, error) {
		client := r.githubAsApp(c)
		return paged("GitHub", githubListPage, func(page int) ([]githubapi.Installation, error) {
			return json200(client.AppsListInstallationsWithResponse(ctx, &githubapi.AppsListInstallationsParams{PerPage: new(githubListPage), Page: new(page)}))
		})
	})
}

// githubItself is the connection's app as GitHub describes it, asked for once
// a sweep.
func (r *Registry) githubItself(ctx context.Context, c githubConnection) (githubapi.Integration, error) {
	return cached(ctx, "github_app.app|"+c.ref, func() (githubapi.Integration, error) {
		return json200(r.githubAsApp(c).AppsGetAuthenticatedWithResponse(ctx))
	})
}

// pageLimit bounds a paged list: a list that never comes back short is
// refused rather than followed.
const pageLimit = 100

// paged is every item of a list provider pages, read until a page holds fewer than
// full. read takes the page's number.
func paged[T any](provider string, full int, read func(page int) ([]T, error)) ([]T, error) {
	found := []T{}
	for page := 1; page <= pageLimit; page++ {
		items, err := read(page)
		if err != nil {
			return nil, err
		}
		found = append(found, items...)
		if len(items) < full {
			return found, nil
		}
	}
	return nil, &ProviderError{Message: fmt.Sprintf("%s listed more than %d pages", provider, pageLimit)}
}

// sshKeyFingerprint is a public key's fingerprint as GitHub lists an app's
// keys: SHA256 of the DER public key, base64.
func sshKeyFingerprint(authorized string) (string, error) {
	key, _, _, _, err := ssh.ParseAuthorizedKey([]byte(strings.TrimSpace(authorized)))
	if err != nil {
		return "", &ProviderError{Message: "GitHub App public key could not be read", Err: err}
	}
	public, ok := key.(ssh.CryptoPublicKey)
	if !ok {
		return "", &ProviderError{Message: "GitHub App public key could not be read"}
	}
	der, err := x509.MarshalPKIXPublicKey(public.CryptoPublicKey())
	if err != nil {
		return "", &ProviderError{Message: "GitHub App public key could not be read", Err: err}
	}
	digest := sha256.Sum256(der)
	return "SHA256:" + base64.StdEncoding.EncodeToString(digest[:]), nil
}

// githubNames is who a member of an answer names: an account by its login and
// type, a team by its name.
type githubNames struct {
	Login string `json:"login"`
	Name  string `json:"name"`
	Type  string `json:"type"`
}

// githubNamed is who a member GitHub describes as one of several shapes
// names, empty where it names nobody. One of no shape it describes is an
// error, never nobody.
func githubNamed(member any) (githubNames, error) {
	named, err := recast[githubNames](member)
	if err != nil {
		return named, &ProviderError{Message: "decode GitHub account", Err: err}
	}
	return named, nil
}

// githubBot is the login GitHub gives the app's bot user, whose name its
// installation tokens act under: its slug with "[bot]" appended, as
// Renovate's GitHub platform documents its username.
func (r *Registry) githubBot(ctx context.Context, c githubConnection) (string, error) {
	app, err := r.githubItself(ctx, c)
	if err != nil {
		return "", err
	}
	if app.Slug == "" {
		return "", &ProviderError{Message: "GitHub named no slug for the app"}
	}
	return app.Slug + "[bot]", nil
}

// githubProbe is whether the key still signs for the app, and which accounts
// it is installed on.
func (r *Registry) githubProbe(ctx context.Context, ref string) (ProbeResult, error) {
	c, err := r.githubConnection(ref)
	if err != nil {
		return ProbeResult{}, err
	}
	app, err := r.githubItself(ctx, c)
	if err != nil {
		return ProbeResult{}, err
	}
	if app.Slug == "" {
		return ProbeResult{}, &ProviderError{Message: "GitHub did not accept the app's signature", Failure: runtime.FailureClassCredential}
	}
	installations, err := r.githubInstallations(ctx, c)
	if err != nil {
		return ProbeResult{}, err
	}
	accounts := []string{}
	for _, installation := range installations {
		account, err := githubNamed(installation.Account)
		if err != nil {
			return ProbeResult{}, err
		}
		if account.Login != "" {
			accounts = append(accounts, account.Login)
		}
	}
	slices.Sort(accounts)
	path, err := r.signingKey(c.ref, true)
	if err != nil {
		return ProbeResult{}, err
	}
	public, err := os.ReadFile(path)
	if err != nil {
		return ProbeResult{}, &ProviderError{Message: "no signing key was written for " + c.ref, Err: err}
	}
	fingerprint, err := sshKeyFingerprint(string(public))
	if err != nil {
		return ProbeResult{}, err
	}
	return ProbeResult{Detail: "GitHub App " + app.Slug + ", key " + fingerprint, Reaches: accounts}, nil
}
