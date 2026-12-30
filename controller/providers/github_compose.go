package providers

import (
	"cmp"
	"context"
	"errors"
	"fmt"
	"net"
	"net/url"
	"path"
	"regexp"
	"slices"
	"strings"

	"github.com/compose-spec/compose-go/v2/cli"
	"github.com/compose-spec/compose-go/v2/loader"
	"github.com/compose-spec/compose-go/v2/template"
	"github.com/compose-spec/compose-go/v2/types"

	"github.com/joeseverino/severino-hq/controller/api"
	"github.com/joeseverino/severino-hq/controller/edge"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// What a repository a project opts in to updates holds of its apps: each
// app's Compose files on the default branch, and for each update's pull
// request every service's image before and after, as Docker Compose itself
// loads the app's files.

// githubApps is the directory each app's Compose files sit under, one
// directory per app.
const githubApps = "compose"

var (
	githubComposeKept = api.MustLimit("GitHubRepositoryRecord", "properties", "compose", "maxItems")
	githubHistoryKept = api.MustLimit("GitHubRepositoryRecord", "properties", "history", "maxItems")
	githubMovesKept   = api.MustLimit("GitHubRepositoryRecord", "properties", "moves", "maxItems")
)

// optedIn is whether a project opts the repository in to dependency updates,
// as HQ says with the sweep or the claimed change that ctx is of.
func optedIn(ctx context.Context, repository string) bool {
	named := runtime.OptedInFrom(ctx)
	if sweeping(ctx) {
		named = planOf(ctx).OptedIn
	}
	return slices.ContainsFunc(named, func(name string) bool { return strings.EqualFold(name, repository) })
}

// githubLayout is the apps part: the Compose files, the images they pin and
// the commits that changed them.
type githubLayout struct {
	compose []string
	images  []runtime.ComposeImage
	folders []runtime.CaddyFolder
	walls   []runtime.FirewallList
	history []runtime.MainCommit
	updater string
}

// apps is the layout at head, with the login of the App's bot, which no
// commit fixes and so is always read.
func (g *githubRepository) apps(ctx context.Context, head string) (githubLayout, error) {
	layout, err := g.laidOutAt(ctx, head)
	if err != nil {
		return githubLayout{}, err
	}
	layout.updater, err = g.r.githubBot(ctx, g.c)
	return layout, err
}

// laidOutAt is the layout at head: as HQ holds it where it was read at the
// same head, which fixes every file it reads, else read. A read fails whole
// unless each app loaded or failed on its own files, so a layout HQ holds is
// never one a transient failure cut short.
// A commit is in its own history, so an empty one was never read.
func (g *githubRepository) laidOutAt(ctx context.Context, head string) (githubLayout, error) {
	if held := g.laidOut; held != nil && held.Head == head && len(held.History) > 0 {
		return githubLayout{compose: held.Compose, images: held.ComposeImages, folders: held.CaddyFolders, walls: held.Firewalls, history: held.History}, nil
	}
	at, err := g.appFiles(ctx, head)
	if err != nil {
		return githubLayout{}, err
	}
	compose := composeFiles(at)
	files := map[string][]string{}
	for _, file := range compose {
		app, _ := composeApp(file)
		files[app] = append(files[app], file)
	}
	layout := githubLayout{compose: compose, images: []runtime.ComposeImage{}}
	for _, app := range sortedKeys(files) {
		// An app whose files do not load pins nothing HQ can say.
		services, err := composedServices(ctx, app, files[app], at.folder(app))
		if errors.Is(err, errComposeUnloaded) {
			continue
		}
		if err != nil {
			return githubLayout{}, err
		}
		for _, name := range sortedKeys(services) {
			service := services[name]
			layout.images = append(layout.images, runtime.ComposeImage{
				Path: files[app][0], Service: name, Image: service.image, Build: service.build,
				Health: service.health, SignInClient: service.signInClient,
			})
		}
	}
	if layout.history, layout.folders, layout.walls, err = g.history(ctx, head, sortedKeys(files)); err != nil {
		return githubLayout{}, err
	}
	return layout, nil
}

// githubHistory is a commit's newest history as the query answers it.
type githubHistory struct {
	Nodes []struct {
		Oid             string `json:"oid"`
		MessageHeadline string `json:"messageHeadline"`
		Parents         struct {
			Nodes []githubOid `json:"nodes"`
		} `json:"parents"`
		AssociatedPullRequests struct {
			Nodes []struct {
				Number      int       `json:"number"`
				URL         string    `json:"url"`
				Title       string    `json:"title"`
				MergedAt    string    `json:"mergedAt"`
				MergeCommit githubOid `json:"mergeCommit"`
			} `json:"nodes"`
		} `json:"associatedPullRequests"`
	} `json:"nodes"`
}

// history is head's newest commits, each with the apps whose directory it
// changed, and the front folders and firewalls it holds: one GraphQL query with an alias for
// each app's directory, which costs one point of GraphQL's hour for up to 99 apps.
func (g *githubRepository) history(ctx context.Context, head string, apps []string) ([]runtime.MainCommit, []runtime.CaddyFolder, []runtime.FirewallList, error) {
	var declares, asks strings.Builder
	variables := map[string]any{"head": head, "kept": githubHistoryKept, "front": head + ":" + edge.ReverseProxy, "firewall": head + ":" + firewallFolder}
	for i, app := range apps {
		fmt.Fprintf(&declares, ", $p%d: String!", i)
		fmt.Fprintf(&asks, " a%d: history(first: $kept, path: $p%d) { nodes { oid } }", i, i)
		variables[fmt.Sprintf("p%d", i)] = githubApps + "/" + app
	}
	query := `query($owner: String!, $name: String!, $head: String!, $kept: Int!, $front: String!, $firewall: String!` + declares.String() + `) {
  repository(owner: $owner, name: $name) { object(expression: $head) { ... on Commit {
    all: history(first: $kept) { nodes { oid messageHeadline parents(first: 10) { nodes { oid } } } }` + asks.String() + ` } } front: ` + githubFiles("$front") + ` firewall: ` + githubFiles("$firewall") + ` }
}`
	answer, err := queried[struct {
		Object   map[string]githubHistory `json:"object"`
		Front    gitEntries[gitFolder]    `json:"front"`
		Firewall gitEntries[gitFolder]    `json:"firewall"`
	}](ctx, g, githubRead, query, variables, "commit history")
	found, at := []runtime.MainCommit{}, map[string]int{}
	for i, node := range answer.Object["all"].Nodes {
		commit := runtime.MainCommit{Sha: node.Oid, Subject: node.MessageHeadline, Parents: []string{}, Apps: []string{}}
		for _, parent := range node.Parents.Nodes {
			commit.Parents = append(commit.Parents, parent.Oid)
		}
		found, at[node.Oid] = append(found, commit), i
	}
	for i, app := range apps {
		for _, node := range answer.Object[fmt.Sprintf("a%d", i)].Nodes {
			if place, kept := at[node.Oid]; kept {
				found[place].Apps = append(found[place].Apps, app)
			}
		}
	}
	return found, serverFolders{answer.Front}.servers(), serverFolders{answer.Firewall}.firewalls(), err
}

// composeApp is the app a path's Compose file belongs to: a file directly in
// compose/<app>/ under a name Docker Compose finds in a directory, written
// as its clean path, so no segment walks out of the app's directory.
func composeApp(file string) (string, bool) {
	dir, name := path.Split(file)
	parent, app := path.Split(strings.TrimSuffix(dir, "/"))
	found := path.Clean(file) == file && parent == githubApps+"/" && app != "" &&
		(slices.Contains(cli.DefaultFileNames, name) || slices.Contains(cli.DefaultOverrideFileNames, name))
	return app, found
}

// appFiles is every app's files at a commit, with their texts.
func (g *githubRepository) appFiles(ctx context.Context, commit string) (serverFolders, error) {
	answer, err := queried[struct {
		Compose gitEntries[gitFolder] `json:"compose"`
	}](ctx, g, githubRead, `query($owner: String!, $name: String!, $compose: String!) { repository(owner: $owner, name: $name) { compose: `+githubFiles("$compose")+` } }`,
		map[string]any{"compose": commit + ":" + githubApps}, "Compose files")
	return serverFolders{answer.Compose}, err
}

// appSides is the files of each app a pull request's update changes, by
// commit, at its base and at its head, from one query.
func (g *githubRepository) appSides(ctx context.Context, pull runtime.GitHubOpenPullRequestRecord, files map[string][]string) (map[string]map[string]serverFolder, error) {
	sides := map[string]map[string]serverFolder{pull.Base: {}, pull.Head: {}}
	named := []string{}
	for _, app := range sortedKeys(files) {
		for _, commit := range []string{pull.Base, pull.Head} {
			sides[commit][app] = serverFolder{}
			for _, file := range files[app] {
				named = append(named, commit+":"+file)
			}
		}
	}
	if len(named) == 0 {
		return sides, nil
	}
	held, err := g.blobs(ctx, githubRead, named...)
	for name, blob := range held {
		commit, file, _ := strings.Cut(name, ":")
		app, _ := composeApp(file)
		sides[commit][app][path.Base(file)] = blob
	}
	return sides, err
}

// composeFiles is every app's Compose files, sorted.
func composeFiles(at serverFolders) []string {
	found := []string{}
	for _, app := range at.Object.Entries {
		for _, entry := range app.Object.Entries {
			file := githubApps + "/" + app.Name + "/" + entry.Name
			if _, ok := composeApp(file); ok && entry.Object.Oid != "" {
				found = append(found, file)
			}
		}
	}
	slices.Sort(found)
	return found[:min(len(found), githubComposeKept)]
}

// appDirectory is the app whose directory, compose/<app>/, holds a path at
// any depth, or "" and false for a path outside every app's.
func appDirectory(file string) (string, bool) {
	app, rest, nested := strings.Cut(strings.TrimPrefix(file, githubApps+"/"), "/")
	if !strings.HasPrefix(file, githubApps+"/") || !nested || app == "" || rest == "" {
		return "", false
	}
	return app, true
}

// appChanges is each app whose directory an update's pull request changes,
// with every service whose image differs between its base and head: a change
// to an app's build inputs alone (its Dockerfile, its lock file) moves no
// image and is still that app's change. layout is the default branch's
// Compose files, which name the files an app keeps unchanged.
func (g *githubRepository) appChanges(ctx context.Context, pull runtime.GitHubOpenPullRequestRecord, layout []string) []runtime.AppChange {
	files := map[string][]string{}
	for _, file := range *pull.Files {
		if app, ok := appDirectory(file.Path); ok && files[app] == nil {
			files[app] = []string{}
		}
		if app, ok := composeApp(file.Path); ok {
			files[app] = append(files[app], file.Path)
		}
	}
	for _, file := range layout {
		if app, ok := composeApp(file); ok && files[app] != nil && !slices.Contains(files[app], file) {
			files[app] = append(files[app], file)
		}
	}
	found := []runtime.AppChange{}
	sides, err := g.appSides(ctx, pull, files)
	for _, app := range sortedKeys(files) {
		before, errBefore := composedServices(ctx, app, files[app], sides[pull.Base][app])
		after, errAfter := composedServices(ctx, app, files[app], sides[pull.Head][app])
		change := runtime.AppChange{App: app, Read: cmp.Or(err, errBefore, errAfter) == nil, Images: []runtime.ImageMove{}}
		for _, service := range sortedKeys(after) {
			if change.Read && after[service].image != "" && after[service].image != before[service].image {
				change.Images = append(change.Images, runtime.ImageMove{Service: service, Before: before[service].image, After: after[service].image})
			}
		}
		found = append(found, change)
	}
	return found
}

// errComposeUnloaded marks an app whose Compose files do not load, or name an
// image only the host's environment fills: a fault of the files at that
// commit, which reading again does not change.
var errComposeUnloaded = errors.New("the app's Compose files do not load")

// composedService is one service as an app's Compose files declare it: the
// image it names, "" for none, whether it builds that image, the address its
// health is asked at, "" where it says none, and the client a sign-in proxy
// signs people in as (composeSignInClient).
type composedService struct {
	image        string
	build        bool
	health       string
	signInClient string
}

var composeURL = regexp.MustCompile(`https?://[^\s"'\\,|)]+`)

// composeAddresses is the scheme, host and port of each web address in a text
// a Compose file holds: never its path or query, which may hold a token. One
// only the host's environment completes is left out.
func composeAddresses(written ...string) []string {
	found := []string{}
	for _, address := range composeURL.FindAllString(strings.Join(written, " "), -1) {
		resolved, err := template.SubstituteWithOptions(address, composeUnset, template.WithoutLogging, template.WithReplacementFunction(composeResolved))
		if err != nil {
			continue
		}
		if parsed, err := url.Parse(resolved); err == nil && parsed.Hostname() != "" {
			port := cmp.Or(parsed.Port(), map[string]string{"http": "80", "https": "443"}[parsed.Scheme])
			found = append(found, parsed.Scheme+"://"+net.JoinHostPort(parsed.Hostname(), port))
		}
	}
	return found
}

// composeWords is a Compose value written as a string, a list, or a map, whose
// entries read "key=value", as the list form of an environment writes them.
func composeWords(value any) []string {
	switch held := value.(type) {
	case string:
		return []string{held}
	case []any:
		words := []string{}
		for _, each := range held {
			words = append(words, fmt.Sprint(each))
		}
		return words
	case map[string]any:
		words := []string{}
		for _, key := range sortedKeys(held) {
			words = append(words, fmt.Sprintf("%s=%v", key, held[key]))
		}
		return words
	}
	return nil
}

// composeHealth is where a service's health is asked: by its own check, else,
// for the one service of an app, where the app's release asks it.
func composeHealth(declared, release map[string]any, alone bool) string {
	check, _ := declared["healthcheck"].(map[string]any)
	asked := composeAddresses(composeWords(check["test"])...)
	if len(asked) == 0 && alone {
		asked = composeAddresses(composeWords(release["health"])...)
	}
	if len(asked) == 0 {
		return ""
	}
	return asked[0]
}

// composeSignInClient is the client OAuth2 Proxy signs people in as, the one
// environment value read of a Compose file, whose others may be private: ""
// where the file leaves it to the host, or has people come back to another
// address than each site's own /oauth2/callback.
func composeSignInClient(declared map[string]any) string {
	client := ""
	written := append(composeWords(declared["environment"]), composeWords(declared["command"])...)
	for entry := range strings.FieldsSeq(strings.Join(written, " ")) {
		name, value, _ := strings.Cut(entry, "=")
		switch name {
		case "OAUTH2_PROXY_CLIENT_ID":
			client = value
		case "OAUTH2_PROXY_REDIRECT_URL", "OAUTH2_PROXY_PROXY_PREFIX", "--redirect-url", "--proxy-prefix":
			return ""
		}
	}
	if strings.Contains(client, "$") {
		return ""
	}
	return client
}

// composedServices is each service that names an image or builds one in an
// app's Compose files at a commit, loaded as Docker Compose loads a
// directory: its first file of the default names, then its first override. A file absent at the commit is
// left out, and an app with none there has no services.
func composedServices(ctx context.Context, app string, files []string, at serverFolder) (map[string]composedService, error) {
	present := map[string]types.ConfigFile{}
	for _, file := range files {
		name := path.Base(file)
		held, there := at[name]
		if !there || held.Oid == "" {
			continue
		}
		content, err := held.whole(file)
		if err != nil {
			return nil, err
		}
		// The name stays the same at every commit: the loader warns once per name.
		present[name] = types.ConfigFile{Filename: file, Content: []byte(content)}
	}
	chosen := []types.ConfigFile{}
	for _, names := range [][]string{cli.DefaultFileNames, cli.DefaultOverrideFileNames} {
		if at := slices.IndexFunc(names, func(name string) bool { _, ok := present[name]; return ok }); at >= 0 {
			chosen = append(chosen, present[names[at]])
		}
	}
	found := map[string]composedService{}
	if len(chosen) == 0 {
		return found, nil
	}
	model, err := loader.LoadModelWithContext(ctx, types.ConfigDetails{WorkingDir: "/" + app, ConfigFiles: chosen, Environment: types.Mapping{}}, composeOptions(app))
	if err != nil {
		return nil, errors.Join(errComposeUnloaded, err)
	}
	services, _ := model["services"].(map[string]any)
	release, _ := model["x-release"].(map[string]any)
	for name, service := range services {
		declared, _ := service.(map[string]any)
		written, named := declared["image"].(string)
		_, build := declared["build"]
		if !named && !build {
			continue
		}
		image := ""
		if named {
			if image, err = template.SubstituteWithOptions(written, composeUnset, template.WithoutLogging, template.WithReplacementFunction(composeResolved)); err != nil {
				return nil, errors.Join(errComposeUnloaded, err)
			}
		}
		found[name] = composedService{
			image: image, build: build,
			health: composeHealth(declared, release, len(services) == 1), signInClient: composeSignInClient(declared),
		}
	}
	return found, nil
}

// composeOptions loads a repository's files merged as Compose merges them,
// and nothing beyond them: no include, extends or env_file reaches the
// controller's disk. Nothing is interpolated in the load, so only an image
// is, by composeResolved; every service counts, whatever its profile.
func composeOptions(app string) func(*loader.Options) {
	return func(o *loader.Options) {
		o.SetProjectName(loader.NormalizeProjectName(app), true)
		o.SkipInclude, o.SkipExtends, o.SkipInterpolation, o.SkipNormalization = true, true, true, true
		o.SkipConsistencyCheck, o.SkipDefaultValues, o.ResolvePaths = true, true, false
	}
}

// composeUnset is the environment an image is read in: none, since the
// variables a host sets are not in the repository.
func composeUnset(string) (string, bool) { return "", false }

// composeResolved interpolates one variable of an image as Compose does, and
// refuses one only the host's environment could fill: an image with a blank
// in its place would be a guess.
func composeResolved(substring string, mapping template.Mapping, cfg *template.Config) (string, error) {
	value, applied, err := template.DefaultReplacementAppliedFunc(substring, mapping, cfg)
	if err == nil && !applied {
		err = errors.New(substring + " is set only where the app runs")
	}
	return value, err
}
