package providers

import (
	"cmp"
	"context"
	"fmt"
	"reflect"
	"slices"
	"strings"

	"go.yaml.in/yaml/v4"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// One path of a server's firewall added, changed or taken out in the list git keeps. What it may
// touch is fixed here, whatever HQ asks, since a pull request from HQ's own
// branch waits for no check of the repository's:
//
//   - only a repository HQ's update plan names;
//   - only the list of a server that has one there, and in it the one path it
//     was asked for, while git holds that as whoever asked saw it, or holds
//     none of its name;
//   - never a path marked fixed, and never one into fixed;
//   - only a path judged admits, in a list that then reads as before but for it;
//   - only from a branch under firewallBranch, onto the head it read.
//
// The servers take it from git by a playbook of their own, which a preview
// says first, so nothing this action tells reaches a firewall.

const firewallBranch = "hq/firewall/"

func (r *Registry) firewallSave(ctx context.Context, spec runtime.GitHubFirewallPathSpec, _ Object) (Result, error) {
	asked, err := runtime.AskedFrom(ctx, runtime.Pending_Input.AsSaveInput)
	if err != nil {
		return Result{}, err
	}
	names := func(entry *runtime.FirewallEntry) bool { return entry == nil || entry.Name == spec.Name }
	if asked == nil || (asked.Was == nil && asked.Now == nil) || !names(asked.Was) || !names(asked.Now) {
		return Result{}, refusedChange("No change of %s was asked.", spec.Name)
	}
	if !(&githubRepository{r: r, name: spec.Repository}).optedIn() {
		return Result{}, refusedChange("HQ's update plan does not name %s.", spec.Repository)
	}
	g, err := r.githubInstalledOn(ctx, spec.Repository)
	if err != nil {
		return Result{}, err
	}
	if err := g.writesAs(ctx, githubMergeWrite); err != nil {
		return Result{}, err
	}
	merged, at, err := landing{
		g: g, tree: firewallTree, path: firewallFolder + "/" + spec.Server + "/" + firewallPathsFile,
		branch: firewallBranch + spec.Server + "/change/" + spec.Name,
		title:  saveTitle(asked) + " " + spec.Server + "'s firewall",
		edited: func(files serverFolders) (*string, error) {
			return files.firewallList(spec.Server).changed(asked.Was, asked.Now)
		},
	}.land(ctx)
	if err != nil {
		return Result{}, err
	}
	return Result{Changed: merged != nil, Status: runtime.GitHubFirewallPathStatus{Merged: merged, Commit: at}, Message: "Git holds " + spec.Name + " at " + short(at, 7) + "."}, nil
}

func saveTitle(asked *runtime.SaveInput) string {
	switch {
	case asked.Was == nil:
		return "Add " + asked.Now.Name + " to"
	case asked.Now == nil:
		return "Remove " + asked.Was.Name + " from"
	default:
		return "Change " + asked.Now.Name + " in"
	}
}

// asListed is a path HQ asks for as the list would write it.
func asListed(asked runtime.FirewallEntry) firewallEntry {
	entry := firewallEntry{Name: asked.Name, From: asked.Source, To: asked.Target, Protocol: asked.Protocols, Reason: asked.Reason}
	entry.Port = firewallPorts{any: entry.through(), ports: asked.Ports}
	return entry
}

// through is whether a path is a device's way out to the internet through the
// server, the one path that opens any port.
func (e firewallEntry) through() bool { return e.From == firewallTailnet && e.To == firewallInternet }

// judged is why the list may not hold a path HQ asks for, by what its files
// say of names and its schema of an end no path leads to.
func (e firewallEntry) judged(names map[string]firewallFacts) error {
	from, to := names[e.From], names[e.To]
	switch {
	case !firewallReason.MatchString(e.Reason):
		return refusedChange("The reason of %s is no sentence that ends with a full stop.", e.Name)
	case !from.asks(e.From):
		return refusedChange("No path leads from %s.", e.From)
	case !to.opens(e.To):
		return refusedChange("No path leads to %s.", e.To)
	case e.through() && len(e.Port.ports)+len(e.Protocol) > 0:
		return refusedChange("%s opens every port.", e.Name)
	}
	_, err := e.path(names)
	if err != nil {
		return refusedChange("%v.", err)
	}
	return nil
}

// saw is whether path is as entry says it, each of its ports said.
func saw(path runtime.FirewallPath, entry runtime.FirewallEntry) bool {
	return path.Source.Name == entry.Source && path.Target.Name == entry.Target && slices.Equal(path.Ports, each(entry.Ports)) &&
		slices.Equal(path.Protocols, each(entry.Protocols)) && path.Reason == entry.Reason
}

// changed is the list with the path as now in place of was, nil for none on
// either side, and its other lines as written; nil where it says that already.
// A path git holds another way is someone's change whoever asked has not seen.
func (l firewallFiles) changed(was, now *runtime.FirewallEntry) (*string, error) {
	names, err := l.said()
	if err != nil {
		return nil, refusedChange("%v.", err)
	}
	before, err := l.paths.firewall(names)
	if err != nil {
		return nil, refusedChange("%v.", err)
	}
	name := cmp.Or(was, now).Name
	at := slices.IndexFunc(before, func(path runtime.FirewallPath) bool { return path.Name == name })
	switch {
	case at < 0 && now == nil:
		return nil, nil
	case at < 0 && was != nil:
		return nil, refusedChange("%s holds no path named %s.", l.paths.path, name)
	case at >= 0 && before[at].Fixed:
		return nil, refusedChange("HQ needs %s, so it stays as it is.", name)
	}
	var entry firewallEntry
	after := slices.Clone(before)
	if now == nil {
		after = slices.Delete(after, at, at+1)
	} else {
		entry = asListed(*now)
		if err := entry.judged(names); err != nil {
			return nil, err
		}
		path, err := entry.path(names)
		if err != nil {
			return nil, refusedChange("%v.", err)
		}
		if at < 0 {
			after = slices.Insert(after, beside(before, path), path)
		} else {
			after[at] = path
		}
	}
	switch {
	case reflect.DeepEqual(after, before):
		return nil, nil
	case at >= 0 && was == nil:
		return nil, refusedChange("%s already holds a path named %s.", l.paths.path, name)
	case at >= 0 && !saw(before[at], *was):
		return nil, refusedChange("%s holds %s another way than this change replaces. Look at it again, then ask for the change once more.", l.paths.path, name)
	}
	list, err := l.paths.list()
	if err != nil {
		return nil, refusedChange("%v.", err)
	}
	var edits []lineEdit
	switch {
	case now == nil:
		edits = list.without(at)
	case at < 0:
		edits, err = list.with(slices.IndexFunc(after, func(path runtime.FirewallPath) bool { return path.Name == name }), entry, names)
	default:
		edits, err = list.rewritten(at, entry, names)
	}
	if err != nil {
		return nil, refusedChange("%s could not be changed: %v.", l.paths.path, err)
	}
	// Whatever the lines looked like, they say this change and no other.
	text, edited := withLines(list.text, edits), l.paths
	edited.blob.Text = &text
	if read, err := edited.firewall(names); err != nil || !reflect.DeepEqual(read, after) {
		return nil, refusedChange("%s would not read as this change says it.", l.paths.path)
	}
	return &text, nil
}

// beside is where a new path goes: after the last that leads the way it does,
// which the list keeps together, else at its end.
func beside(paths []runtime.FirewallPath, path runtime.FirewallPath) int {
	for at, each := range slices.Backward(paths) {
		if each.Leads == path.Leads {
			return at + 1
		}
	}
	return len(paths)
}

// firewallLines is a list by the lines its entries are written on.
type firewallLines struct {
	text  string
	lines []string
	items []*yaml.Node
	held  []firewallEntry
}

func (f firewallFile) list() (firewallLines, error) {
	text, err := f.blob.whole(f.path)
	if err != nil {
		return firewallLines{}, err
	}
	var doc yaml.Node
	list := firewallLines{text: text, lines: fileLines(text)}
	if err := yaml.Load([]byte(text), &doc); err != nil {
		return list, err
	}
	if err := yaml.Load([]byte(text), &list.held); err != nil {
		return list, err
	}
	if len(list.held) == 0 {
		return list, fmt.Errorf("%s has no path to write beside", f.path)
	}
	list.items = doc.Content[0].Content
	for at, item := range list.items {
		if (doc.Content[0].Style|item.Style)&yaml.FlowStyle != 0 || item.Kind != yaml.MappingNode {
			return list, fmt.Errorf("path %d of %s is not written a key to a line", at+1, f.path)
		}
	}
	return list, nil
}

// extents is the lines each key of the entry at spans, and the entry [start, end).
func (l firewallLines) extents(at int) (keys map[string][2]int, start, end int) {
	item, limit := l.items[at], len(l.lines)
	if at+1 < len(l.items) {
		limit = l.items[at+1].Line - 1
	}
	keys = keyExtents(l.lines, item, limit)
	for _, span := range keys {
		end = max(end, span[1])
	}
	return keys, item.Line - 1, end
}

// without takes the entry at out with the comments that are its own, those
// right above it and those as deep as its keys, and one of the gaps around it.
func (l firewallLines) without(at int) []lineEdit {
	_, start, end := l.extents(at)
	depth := l.items[at].Column - 1
	comment := func(line int) bool { return strings.HasPrefix(strings.TrimSpace(l.lines[line]), "#") }
	for start > 0 && comment(start-1) {
		start--
	}
	for end < len(l.lines) && comment(end) && len(l.lines[end])-len(strings.TrimLeft(l.lines[end], " ")) >= depth {
		end++
	}
	blank := func(line int) bool { return strings.TrimSpace(l.lines[line]) == "" }
	if start == 0 || blank(start-1) {
		for end < len(l.lines) && blank(end) {
			end++
		}
	}
	for end == len(l.lines) && start > 0 && blank(start-1) {
		start--
	}
	return []lineEdit{{start, end, nil}}
}

// with writes entry after the one before at, set apart as that one is from its own.
func (l firewallLines) with(at int, entry firewallEntry, names map[string]firewallFacts) ([]lineEdit, error) {
	_, start, end := l.extents(at - 1)
	path, err := entry.path(names)
	if err != nil {
		return nil, err
	}
	dash := l.lines[start][:l.items[at-1].Column-1]
	lines, pad := []string{}, dash
	for _, key := range []struct {
		name  string
		value any
	}{
		{"name", entry.Name}, {"from", entry.From}, {"to", entry.To}, {"port", entry.Port.written()},
		{"protocol", protocolsWritten(path.Protocols)}, {"reason", entry.Reason},
	} {
		if key.value == nil {
			continue
		}
		line, err := written(key.name, key.value, &yaml.Node{})
		if err != nil {
			return nil, err
		}
		lines, pad = append(lines, pad+line), strings.Repeat(" ", len(dash))
	}
	if at == 1 || strings.TrimSpace(l.lines[start-1]) == "" || strings.HasPrefix(strings.TrimSpace(l.lines[start-1]), "#") {
		lines = append([]string{""}, lines...)
	}
	return []lineEdit{{end, end, lines}}, nil
}

// rewritten writes each key of the entry at that wants another value on a line that says it.
func (l firewallLines) rewritten(at int, now firewallEntry, names map[string]firewallFacts) ([]lineEdit, error) {
	item, held := l.items[at], l.held[at]
	extents, _, _ := l.extents(at)
	pad := strings.Repeat(" ", item.Column-1)
	// What its lines for ports and protocols would say between the ends it is to have.
	stays := held
	stays.From, stays.To = now.From, now.To
	said, _ := stays.path(names)
	wants, err := now.path(names)
	if err != nil {
		return nil, err
	}
	edits, end := []lineEdit{}, extents["name"][1]
	for _, key := range []struct {
		name  string
		moves bool
		value any
	}{
		{"from", held.From != now.From, now.From},
		{"to", held.To != now.To, now.To},
		{"port", stays.Port.any != now.Port.any || !slices.Equal(said.Ports, wants.Ports), now.Port.written()},
		{"protocol", !slices.Equal(said.Protocols, wants.Protocols), protocolsWritten(wants.Protocols)},
		{"reason", held.Reason != now.Reason, now.Reason},
	} {
		spans, stands := extents[key.name]
		if stands {
			end = spans[1]
		} else {
			spans = [2]int{end, end}
		}
		if !key.moves {
			continue
		}
		edit := lineEdit{spans[0], spans[1], nil}
		if key.value != nil {
			line, err := written(key.name, key.value, item)
			if err != nil {
				return nil, err
			}
			edit.with = []string{pad + line}
		}
		if last := len(edits) - 1; !stands && last >= 0 && edits[last].start == end && edits[last].end == end {
			edits[last].with = append(edits[last].with, edit.with...)
			continue
		}
		edits = append(edits, edit)
	}
	return edits, nil
}

// written is a key and its value on one line, with the comment its line has now.
func written(key string, value any, item *yaml.Node) (string, error) {
	node := &yaml.Node{}
	if err := node.Encode(value); err != nil {
		return "", err
	}
	node.Style |= yaml.FlowStyle
	line, err := yaml.Dump(&yaml.Node{Kind: yaml.MappingNode, Content: []*yaml.Node{{Kind: yaml.ScalarNode, Value: key}, node}}, yaml.WithLineWidth(-1))
	if err != nil {
		return "", err
	}
	var text strings.Builder
	text.WriteString(strings.TrimSuffix(string(line), "\n"))
	for i := 0; i+1 < len(item.Content); i += 2 {
		if item.Content[i].Value == key {
			if comment := cmp.Or(item.Content[i+1].LineComment, item.Content[i].LineComment); comment != "" {
				text.WriteString(" " + comment)
			}
		}
	}
	if strings.Contains(text.String(), "\n") {
		return "", fmt.Errorf("%s takes more than a line", key)
	}
	return text.String(), nil
}

// written is the ports as a line says them, nil for none, which leaves them to the target.
func (p firewallPorts) written() any {
	switch ports := each(p.ports); {
	case p.any:
		return "any"
	case len(ports) == 0:
		return nil
	case len(ports) == 1:
		return ports[0]
	default:
		return ports
	}
}

// protocolsWritten is the protocols as a line says them, nil for TCP alone,
// which the list means where it says none, and for a path that takes none.
func protocolsWritten(protocols []string) any {
	switch {
	case len(protocols) == 0 || slices.Equal(protocols, []string{"tcp"}):
		return nil
	case len(protocols) == 1:
		return protocols[0]
	default:
		return protocols
	}
}
