package providers

import (
	"encoding/json"
	"errors"
	"path"
	"reflect"
	"slices"
	"strings"

	"github.com/compose-spec/compose-go/v2/format"
	"github.com/compose-spec/compose-go/v2/types"
	"go.yaml.in/yaml/v4"
)

// A mount made read-only where the file writes it: HQ names its target alone,
// so its source, type and options stay the file's, as does every other mount.

// readOnlyMounts is the edits that make the mount at each of targets
// read-only among a service's volumes, and those volumes as they then read.
func readOnlyMounts(lines []string, service *yaml.Node, targets []string) ([]lineEdit, []any, error) {
	volumes := []*yaml.Node{}
	if at := slices.IndexFunc(service.Content, func(key *yaml.Node) bool { return key.Value == "volumes" }); at >= 0 && at%2 == 0 {
		volumes = service.Content[at+1].Content
	}
	left := slices.Clone(targets)
	mounts := make([]any, len(volumes))
	rows := map[int][]string{}
	// The last first, so an edit moves nothing still to be found on its line.
	for i, item := range slices.Backward(volumes) {
		if err := item.Decode(&mounts[i]); err != nil {
			return nil, nil, err
		}
		own := composeMount(mounts[i])
		named := func(target string) bool { return path.Clean(target) == path.Clean(own.Target) }
		if own.Target == "" || !slices.ContainsFunc(targets, named) {
			continue
		}
		left = slices.DeleteFunc(left, named)
		if own.ReadOnly {
			continue
		}
		made, err := readOnlyMount(lines, rows, item, mounts[i])
		if err != nil {
			return nil, nil, err
		}
		own.ReadOnly = true
		if !reflect.DeepEqual(composeMount(made), own) {
			return nil, nil, errors.New("the mount at " + own.Target + " is written in a form HQ cannot make read-only")
		}
		mounts[i] = made
	}
	if len(left) > 0 {
		return nil, nil, errors.New("the service has no mount at " + strings.Join(left, ", "))
	}
	edits := []lineEdit{}
	for row, with := range rows {
		edits = append(edits, lineEdit{row, row + 1, with})
	}
	return edits, mounts, nil
}

// readOnlyMount edits in rows the lines of one mount, and is the mount as it then reads.
func readOnlyMount(lines []string, rows map[int][]string, item *yaml.Node, value any) (any, error) {
	if short, ok := value.(string); ok {
		made := short + ":ro"
		// A third part is its options, which rw would contradict.
		if mount, err := format.ParseVolume(made); err != nil || !mount.ReadOnly {
			at := strings.LastIndex(short, ":")
			options := slices.DeleteFunc(strings.Split(short[at+1:], ","), func(option string) bool { return option == "rw" })
			made = short[:at+1] + strings.Join(append(options, "ro"), ",")
		}
		return made, rewriteScalar(lines, rows, item, made, "")
	}
	long, ok := value.(map[string]any)
	if !ok {
		return nil, errors.New("a mount is written in a form HQ cannot read")
	}
	var target, column = (*yaml.Node)(nil), 0
	for i := 0; i+1 < len(item.Content); i += 2 {
		switch key, held := item.Content[i], item.Content[i+1]; key.Value {
		case "read_only":
			long["read_only"] = true
			return long, rewriteScalar(lines, rows, held, "true", "")
		case "target":
			target, column = held, key.Column-1
		}
	}
	if target == nil {
		return nil, errors.New("a mount names its target in a form HQ cannot read")
	}
	long["read_only"] = true
	if item.Style&yaml.FlowStyle != 0 {
		return long, rewriteScalar(lines, rows, target, target.Value, ", read_only: true")
	}
	if err := rewriteScalar(lines, rows, target, target.Value, ""); err != nil {
		return nil, err
	}
	row := target.Line - 1
	rows[row] = append(rows[row], strings.Repeat(" ", column)+"read_only: true")
	return long, nil
}

// rewriteScalar puts value, quoted as node is, in node's place on its line, and more after it.
func rewriteScalar(lines []string, rows map[int][]string, node *yaml.Node, value, more string) error {
	quote := ""
	switch {
	case node.Style&yaml.DoubleQuotedStyle != 0:
		quote = `"`
	case node.Style&yaml.SingleQuotedStyle != 0:
		quote = "'"
	}
	row, start, written := node.Line-1, node.Column-1, quote+node.Value+quote
	if rows[row] == nil {
		rows[row] = []string{lines[row]}
	}
	line := rows[row][0]
	if start > len(line) || !strings.HasPrefix(line[start:], written) {
		return errors.New("a mount is written in a form HQ cannot edit")
	}
	rows[row][0] = line[:start] + quote + value + quote + more + line[start+len(written):]
	return nil
}

// composeMount is one of a service's volumes, in either form Compose reads.
func composeMount(value any) types.ServiceVolumeConfig {
	mount := types.ServiceVolumeConfig{}
	if short, ok := value.(string); ok {
		// One that does not parse has no target, and so is never the one named.
		mount, _ = format.ParseVolume(short)
	} else if long, err := json.Marshal(value); err == nil {
		_ = json.Unmarshal(long, &mount)
	}
	return mount
}
