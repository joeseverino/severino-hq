package providers

import (
	"regexp"
	"strings"

	"github.com/joeseverino/severino-hq/controller/edge"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// frontTree is every file of each server's folder, as part of a commit.
const frontTree = `file(path: "` + frontDoor + `") { object { ... on Tree { entries { name object { ... on Tree { oid entries { name object { ... on Blob { text isTruncated } } } } } } } } }`

// frontFolders is what frontTree answers.
type frontFolders struct {
	Object githubEntries[githubEntries[githubBlob]] `json:"object"`
}

// caddySnippet is a line of a Caddyfile that opens a snippet, "(app) {".
var caddySnippet = regexp.MustCompile(`(?m)^\(([a-z_]+)\)\s*\{`)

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
			door.Snippets = append(door.Snippets, named[1])
		}
		lines := siteLines(text)
		for _, site := range sites {
			words := strings.Fields(site.Line)
			held := runtime.FrontDoorSite{Name: site.Name, Snippet: words[1], Upstream: words[3]}
			if start, end, _ := siteAt(lines, site.Name); end-start == 2 {
				held.Note = strings.TrimSpace(strings.TrimPrefix(lines[start], "#"))
			}
			door.Sites = append(door.Sites, held)
		}
		found = append(found, door)
	}
	return found
}
