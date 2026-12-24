package host

import (
	"bufio"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strings"
)

// treeBin is where a unit runs a program the image built.
var treeBin = Lib + "/deploy/bin/"

// unitProgram is the name of the program under the tree an ExecStart line
// runs, or "" for a line that runs another.
func unitProgram(exec string) string {
	for field := range strings.FieldsSeq(exec) {
		if name, ok := strings.CutPrefix(strings.TrimLeft(field, "@-:+!|"), treeBin); ok {
			return name
		}
	}
	return ""
}

// dropInsOf is every shipped drop-in systemd reads for unit, in the order it
// reads them (systemd.unit(5)): from the directory of each name made by
// truncating unit's after a dash, a template's, and unit's own, a file in a
// later one replacing one of the same name in an earlier, all sorted by name.
func dropInsOf(unit string, shipped []string) []string {
	base, suffix := unit[:strings.LastIndex(unit, ".")], unit[strings.LastIndex(unit, "."):]
	var dirs []string
	for i := range len(base) {
		if base[i] == '-' {
			dirs = append(dirs, base[:i+1]+suffix+".d")
		}
	}
	if template, _, instance := strings.Cut(base, "@"); instance {
		dirs = append(dirs, template+"@"+suffix+".d")
	}
	dirs = append(dirs, unit+".d")
	byName := map[string]string{}
	for _, dir := range dirs {
		for _, name := range shipped {
			if file, ok := strings.CutPrefix(name, dir+"/"); ok {
				byName[file] = name
			}
		}
	}
	files := slices.Sorted(maps.Keys(byName))
	for i, file := range files {
		files[i] = byName[file]
	}
	return files
}

// notSandbox are the [Service] keys a dry run leaves out: what the unit runs,
// how systemd waits on and restarts it, where its output goes, and the
// directories it owns, which the live unit may hold while the rehearsal runs.
// Every other key is the sandbox, and is given as the unit gives it.
var notSandbox = []string{
	"Type", "ExecCondition", "ExecStartPre", "ExecStart", "ExecStartPost", "ExecReload", "ExecStop", "ExecStopPost",
	"Restart", "RestartSec", "RemainAfterExit", "TimeoutSec", "TimeoutStartSec", "TimeoutStopSec", "RuntimeMaxSec",
	"WatchdogSec", "NotifyAccess", "StandardInput", "StandardOutput", "StandardError",
	"RuntimeDirectory", "RuntimeDirectoryMode", "StateDirectory", "StateDirectoryMode", "CacheDirectory",
	"CacheDirectoryMode", "LogsDirectory", "LogsDirectoryMode", "ConfigurationDirectory", "ConfigurationDirectoryMode",
}

// sandboxProperties is the sandbox of a unit's settings as systemd-run's
// properties: every [Service] setting in the order systemd reads them. A
// transient unit applies them in that order as a unit file does, an empty one
// resetting a list, so systemd itself resolves what the unit ends with.
func sandboxProperties(settings []setting) []string {
	var properties []string
	for _, set := range settings {
		if set.section == "[Service]" && !slices.Contains(notSandbox, set.key) {
			properties = append(properties, "--property="+set.key+"="+set.value)
		}
	}
	return properties
}

// setting is one Key=value line of a unit, and the section that holds it (as
// "[Service]").
type setting struct{ section, key, value string }

// unitSettings is each setting of unit, one of the shipped files under dir or
// an instance of one, in the order systemd reads them: its file's, then those
// of each drop-in that reaches it. An instance has its template's file, with
// %i and %I put in as systemd puts them in when it reads one: a transient
// unit keeps its specifiers as written (src/core/dbus-util.c,
// UNIT_ESCAPE_SPECIFIERS).
func unitSettings(dir, unit string, shipped []string) ([]setting, error) {
	file, named := unit, strings.NewReplacer()
	if instance(unit) {
		file, named = template(unit), strings.NewReplacer("%i", instanceOf(unit), "%I", instanceOf(unit))
	}
	var settings []setting
	for _, name := range append([]string{file}, dropInsOf(unit, shipped)...) {
		read, err := fileSettings(filepath.Join(dir, name))
		if err != nil {
			return nil, err
		}
		for _, set := range read {
			set.value = named.Replace(set.value)
			settings = append(settings, set)
		}
	}
	return settings, nil
}

// ends is the value settings end with for key of section, "" for none.
func ends(settings []setting, section, key string) string {
	value := ""
	for _, set := range settings {
		if set.section == section && set.key == key {
			value = set.value
		}
	}
	return value
}

// fileSettings is each setting of one unit file or drop-in, in order, a line
// continued with a backslash joined to the next (systemd.syntax(7)).
func fileSettings(file string) ([]setting, error) {
	f, err := os.Open(file)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	var settings []setting
	in, pending := "", ""
	lines := bufio.NewScanner(f)
	for lines.Scan() {
		line := strings.TrimSpace(lines.Text())
		if pending != "" {
			line = pending + " " + line
			pending = ""
		}
		if continued, ok := strings.CutSuffix(line, `\`); ok {
			pending = strings.TrimSpace(continued)
			continue
		}
		switch {
		case line == "" || strings.HasPrefix(line, "#") || strings.HasPrefix(line, ";"):
		case strings.HasPrefix(line, "["):
			in = line
		case strings.Contains(line, "="):
			key, value, _ := strings.Cut(line, "=")
			settings = append(settings, setting{in, strings.TrimSpace(key), strings.TrimSpace(value)})
		}
	}
	return settings, lines.Err()
}
