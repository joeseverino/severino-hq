package providers

import (
	"errors"
	"maps"
	"reflect"
	"slices"
	"strings"

	"go.yaml.in/yaml/v4"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// A Compose file edited for one service, line by line, so every line the
// edit does not name stays as written, its comments with it. The edited file
// is read back and refused unless it says exactly what was asked: the keys
// set hold their new values, the keys removed are gone, and nothing else in
// the file reads differently.

var (
	errNoService = errors.New("the file declares no such service as a block mapping")
	errUnchanged = errors.New("the edit leaves the file as it is")
)

// composeEdit is file with service's keys in set (a YAML mapping) put in
// place of its own, or added after them, the keys in remove taken out, and
// its mount at each of readOnly made read-only (compose_mounts.go). An edit HQ
// never proposes is refused (compose_powers.go).
func composeEdit(file []byte, service, set string, remove []runtime.GitHubProposalSpecRemove, readOnly []string) ([]byte, error) {
	if err := composeProposed(set, remove); err != nil {
		return nil, err
	}
	var doc yaml.Node
	if err := yaml.Unmarshal(file, &doc); err != nil {
		return nil, err
	}
	root := documentMapping(&doc)
	services, after := blockValue(root, "services", nil)
	block, next := blockValue(services, service, after)
	if block == nil || len(block.Content) == 0 {
		return nil, errNoService
	}
	lines := fileLines(string(file))
	limit := len(lines)
	if next != nil {
		limit = next.Line - 1
	}
	extents := keyExtents(lines, block, limit)
	pieces, wanted, err := setPieces(set, block.Content[0].Column-1)
	if err != nil {
		return nil, err
	}
	edits := []lineEdit{}
	added := []string{}
	for _, key := range sortedKeys(pieces) {
		if at, ok := extents[key]; ok {
			edits = append(edits, lineEdit{at[0], at[1], pieces[key]})
		} else {
			added = append(added, pieces[key]...)
		}
	}
	for _, key := range remove {
		if at, ok := extents[string(key)]; ok {
			edits = append(edits, lineEdit{at[0], at[1], nil})
		}
	}
	if len(readOnly) > 0 {
		mounts, volumes, err := readOnlyMounts(lines, block, readOnly)
		if err != nil {
			return nil, err
		}
		edits, wanted["volumes"] = append(edits, mounts...), volumes
	}
	if len(added) > 0 {
		end := 0
		for _, at := range extents {
			end = max(end, at[1])
		}
		edits = append(edits, lineEdit{end, end, added})
	}
	edited := withLines(string(file), edits)
	return checkedEdit(file, []byte(edited), service, wanted, remove)
}

// lineEdit is the lines [start, end) of a file, and what takes their place.
type lineEdit struct {
	start, end int
	with       []string
}

func fileLines(text string) []string {
	return strings.Split(strings.TrimSuffix(text, "\n"), "\n")
}

// withLines is text with each of edits made, and every other line as written.
func withLines(text string, edits []lineEdit) string {
	lines := fileLines(text)
	slices.SortStableFunc(edits, func(a, b lineEdit) int { return b.start - a.start })
	for _, each := range edits {
		lines = slices.Concat(lines[:each.start], each.with, lines[each.end:])
	}
	edited := strings.Join(lines, "\n")
	if strings.HasSuffix(text, "\n") {
		edited += "\n"
	}
	return edited
}

// documentMapping is a document's top mapping, nil for any other document.
func documentMapping(doc *yaml.Node) *yaml.Node {
	if doc.Kind != yaml.DocumentNode || len(doc.Content) != 1 || doc.Content[0].Kind != yaml.MappingNode {
		return nil
	}
	return doc.Content[0]
}

// blockValue is the block mapping under key in mapping, and the key after it
// there, else after: where the value's lines end. Nil for none, or for a
// value that is not a block mapping.
func blockValue(mapping *yaml.Node, key string, after *yaml.Node) (*yaml.Node, *yaml.Node) {
	if mapping == nil {
		return nil, after
	}
	for i := 0; i+1 < len(mapping.Content); i += 2 {
		if mapping.Content[i].Value != key {
			continue
		}
		next := after
		if i+2 < len(mapping.Content) {
			next = mapping.Content[i+2]
		}
		value := mapping.Content[i+1]
		if value.Kind != yaml.MappingNode || value.Style&yaml.FlowStyle != 0 {
			return nil, next
		}
		return value, next
	}
	return nil, after
}

// keyExtents is the lines each key of mapping spans, [start, end), up to
// limit: from its own line to the next key's, less the blank and comment
// lines before that key, which are the next key's own.
func keyExtents(lines []string, mapping *yaml.Node, limit int) map[string][2]int {
	found := map[string][2]int{}
	for i := 0; i+1 < len(mapping.Content); i += 2 {
		start, end := mapping.Content[i].Line-1, limit
		if i+2 < len(mapping.Content) {
			end = mapping.Content[i+2].Line - 1
		}
		for end > start+1 && idleLine(lines[end-1]) {
			end--
		}
		found[mapping.Content[i].Value] = [2]int{start, end}
	}
	return found
}

func idleLine(line string) bool {
	trimmed := strings.TrimSpace(line)
	return trimmed == "" || strings.HasPrefix(trimmed, "#")
}

// setPieces is each key of set as the lines it is written in, indented to
// indent, and set as decoded.
func setPieces(set string, indent int) (map[string][]string, map[string]any, error) {
	pieces := map[string][]string{}
	wanted := map[string]any{}
	if strings.TrimSpace(set) == "" {
		return pieces, wanted, nil
	}
	var doc yaml.Node
	if err := yaml.Unmarshal([]byte(set), &doc); err != nil {
		return nil, nil, err
	}
	mapping := documentMapping(&doc)
	if mapping == nil || mapping.Style&yaml.FlowStyle != 0 {
		return nil, nil, errors.New("the keys set are not a block mapping")
	}
	if err := yaml.Unmarshal([]byte(set), &wanted); err != nil {
		return nil, nil, err
	}
	lines := strings.Split(strings.TrimSuffix(set, "\n"), "\n")
	margin := mapping.Content[0].Column - 1
	pad := strings.Repeat(" ", indent)
	for key, at := range keyExtents(lines, mapping, len(lines)) {
		for _, line := range lines[at[0]:at[1]] {
			if strings.TrimSpace(line) == "" {
				pieces[key] = append(pieces[key], "")
				continue
			}
			pieces[key] = append(pieces[key], pad+line[min(margin, len(line)-len(strings.TrimLeft(line, " "))):])
		}
	}
	return pieces, wanted, nil
}

// checkedEdit is edited, once it reads as before with service's keys in
// wanted set and those in remove gone, and nothing else changed.
func checkedEdit(before, edited []byte, service string, wanted map[string]any, remove []runtime.GitHubProposalSpecRemove) ([]byte, error) {
	var was, now, want map[string]any
	if err := yaml.Unmarshal(before, &was); err != nil {
		return nil, err
	}
	if err := yaml.Unmarshal(edited, &now); err != nil {
		return nil, errors.New("the edited file is not YAML: " + err.Error())
	}
	_ = yaml.Unmarshal(before, &want)
	declared, _ := want["services"].(map[string]any)
	// A key that is not a string decodes the service as a map HQ cannot compare.
	block, ok := declared[service].(map[string]any)
	if !ok {
		return nil, errNoService
	}
	if err := composePowers(block, wanted, remove); err != nil {
		return nil, err
	}
	maps.Copy(block, wanted)
	for _, key := range remove {
		delete(block, string(key))
	}
	if !reflect.DeepEqual(now, want) {
		return nil, errors.New("the edited file does not read as the edit asked")
	}
	if reflect.DeepEqual(now, was) {
		return nil, errUnchanged
	}
	return edited, nil
}
