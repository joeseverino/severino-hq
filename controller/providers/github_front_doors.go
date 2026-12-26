package providers

import (
	"regexp"

	"github.com/joeseverino/severino-hq/controller/api"
	"github.com/joeseverino/severino-hq/controller/edge"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// frontTree is every file of each server's folder, as part of a commit.
const frontTree = `file(path: "` + edge.FrontDoor + `") { object { ... on Tree { entries { name object { ... on Tree { oid entries { name object { ... on Blob { text isTruncated } } } } } } } } }`

// frontFolders is what frontTree answers.
type frontFolders struct {
	Object githubEntries[githubEntries[githubBlob]] `json:"object"`
}

// caddySnippet is a line of a Caddyfile that opens a snippet, "(app) {", and
// lineSnippet the name of one a site's line may import.
var (
	caddySnippet = regexp.MustCompile(`(?m)^\((\S+)\)\s*\{`)
	lineSnippet  = api.MustPattern("CaddySnippet")
)

// doors is each server whose Caddy takes its sites from the repository, as
// its folder holds them. A server whose files could not be used is left out,
// so nothing is offered there.
func (f frontFolders) doors() []runtime.FrontDoor {
	found := []runtime.FrontDoor{}
	for _, server := range f.Object.Entries {
		texts := map[string]string{}
		for _, file := range server.Object.Entries {
			if text, err := file.Object.whole(file.Name); err == nil {
				texts[file.Name] = text
			}
		}
		text, kept := texts[edge.SitesName]
		sites, err := edge.ReadSites([]byte(text))
		if !kept || err != nil {
			continue
		}
		door := runtime.FrontDoor{Server: server.Name, Tree: server.Object.Oid, Snippets: []string{}, Sites: []runtime.FrontDoorSite{}}
		for _, named := range caddySnippet.FindAllStringSubmatch(texts[edge.CaddyfileName], -1) {
			if lineSnippet.MatchString(named[1]) {
				door.Snippets = append(door.Snippets, named[1])
			}
		}
		for _, site := range sites {
			door.Sites = append(door.Sites, runtime.FrontDoorSite{Name: site.Name, Snippet: site.Snippet, Upstream: site.Upstream, Note: site.Note})
		}
		found = append(found, door)
	}
	return found
}
