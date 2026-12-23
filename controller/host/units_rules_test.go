package host

import (
	"bufio"
	"cmp"
	"fmt"
	"go/ast"
	"go/parser"
	"go/token"
	"io/fs"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"testing"
)

// shippedUnits is the repository's own unit directory.
var shippedUnits = filepath.Join("..", "..", "deploy", "systemd")

// unitValue is the last value key takes in one file, as systemd reads a
// repeated key.
func unitValue(t *testing.T, file, key string) string {
	t.Helper()
	f, err := os.Open(file)
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	var value string
	lines := bufio.NewScanner(f)
	for lines.Scan() {
		if v, ok := strings.CutPrefix(lines.Text(), key+"="); ok {
			value = v
		}
	}
	if err := lines.Err(); err != nil {
		t.Fatal(err)
	}
	return value
}

// unitRuleBreaks is every way the units shipped in dir break the rules a unit
// keeps: its drop-ins, its accounts, who reaches its socket, its failed
// connections, its start limit and what lets the subcommand it runs reach sudo.
func unitRuleBreaks(t *testing.T, dir string) []string {
	t.Helper()
	shipped, err := Shipped(dir)
	if err != nil {
		t.Fatal(err)
	}
	read := func(name, key string) string {
		return unitValue(t, filepath.Join(dir, name), key)
	}
	breaks := append(dropInCommandBreaks(read, shipped), numericAccountBreaks(read, shipped)...)
	breaks = append(breaks, openSocketBreaks(t, dir, shipped)...)
	breaks = append(breaks, uncollectedConnectionBreaks(t, dir, shipped)...)
	breaks = append(breaks, startLimitBreaks(t, dir, shipped)...)
	return append(breaks, sudoUnitBreaks(t, dir, shipped)...)
}

// A Unix socket is every account's unless its SocketMode= says otherwise
// (systemd.socket(5)), so each states it, and is shut to others there or by
// its directory: as tmpfiles makes that, which is before systemd binds in it,
// or as DirectoryMode= does where tmpfiles does not.
func openSocketBreaks(t *testing.T, dir string, shipped []string) []string {
	t.Helper()
	made := map[string]string{}
	for _, rule := range deployLines(t, "tmpfiles/severino-hq.conf") {
		made[rule[1]] = rule[2]
	}
	shut := func(mode string) bool {
		bits, err := strconv.ParseUint(mode, 8, 32)
		return err == nil && bits&0o7 == 0
	}
	var breaks []string
	for _, socket := range shipped {
		if !strings.HasSuffix(socket, ".socket") || strings.Contains(socket, "/") {
			continue
		}
		mode, _ := effective(t, dir, socket, "SocketMode")
		directory, _ := effective(t, dir, socket, "DirectoryMode")
		_, addresses := effective(t, dir, socket, "ListenStream")
		for _, address := range addresses {
			if !strings.HasPrefix(address, "/") {
				continue
			}
			if around := cmp.Or(made[filepath.Dir(address)], directory); mode == "" || !shut(mode) && !shut(around) {
				breaks = append(breaks, fmt.Sprintf("%s binds %s with SocketMode=%q in a directory of mode %q: it must state its mode, and one of the two must shut out others", socket, address, mode, around))
			}
		}
	}
	return breaks
}

// systemd keeps a failed unit loaded until it is reset, unless its
// CollectMode= is inactive-or-failed (systemd.unit(5)). An Accept=yes
// socket starts an instance of its template for each connection, so without
// it every connection that failed counts as a failed unit for good.
func uncollectedConnectionBreaks(t *testing.T, dir string, shipped []string) []string {
	t.Helper()
	var breaks []string
	for _, socket := range shipped {
		if !strings.HasSuffix(socket, ".socket") || strings.Contains(socket, "/") {
			continue
		}
		if accept, _ := effective(t, dir, socket, "Accept"); !systemdTrue(accept) {
			continue
		}
		template := strings.TrimSuffix(socket, ".socket") + "@.service"
		if mode, _ := effective(t, dir, template, "CollectMode"); mode != "inactive-or-failed" {
			breaks = append(breaks, fmt.Sprintf("%s starts %s for each connection, which ends with CollectMode=%q, not inactive-or-failed", socket, template, mode))
		}
	}
	return breaks
}

// systemd resolves each account a unit names through the host's user
// database, a number too, and fails the unit at start for one with no entry
// (get_user_creds), as a container's numeric account has. A directory
// tmpfiles gives such an account is the boundary instead.
func numericAccountBreaks(read func(name, key string) string, shipped []string) []string {
	var breaks []string
	for _, name := range shipped {
		for _, key := range []string{"User", "Group", "SocketUser", "SocketGroup"} {
			if value := read(name, key); value != "" && strings.Trim(value, "0123456789") == "" {
				breaks = append(breaks, fmt.Sprintf("%s names %s=%s, a number systemd must find an account for", name, key, value))
			}
		}
	}
	return breaks
}

// A drop-in wins, so one that replaces ExecStart with anything but what the
// unit runs hides every later change to the unit's command.
func dropInCommandBreaks(read func(name, key string) string, shipped []string) []string {
	var breaks []string
	for _, name := range shipped {
		unit, _, isDropIn := strings.Cut(name, ".d/")
		replaced := read(name, "ExecStart")
		if !isDropIn || replaced == "" {
			continue
		}
		if runs := read(unit, "ExecStart"); replaced != runs {
			breaks = append(breaks, fmt.Sprintf("%s runs %q, but %s runs %q", name, replaced, unit, runs))
		}
	}
	return breaks
}

func TestTheShippedUnitsKeepTheirRules(t *testing.T) {
	for _, broken := range unitRuleBreaks(t, shippedUnits) {
		t.Error(broken)
	}
}

// A service that hits systemd's start limit fails the path unit or timer that
// started it, and a failed path unit watches nothing until started again, so
// no service HQ ships may end with a start limit.
func startLimitBreaks(t *testing.T, dir string, shipped []string) []string {
	t.Helper()
	var breaks []string
	for _, unit := range shipped {
		if !strings.HasSuffix(unit, ".service") {
			continue
		}
		if limit, _ := effective(t, dir, unit, "StartLimitIntervalSec"); limit != "0" {
			breaks = append(breaks, fmt.Sprintf("%s ends with StartLimitIntervalSec=%q, not 0", unit, limit))
		}
	}
	return breaks
}

// execsSudo is each controller file that runs sudo, and the hq-host
// subcommand that reaches it. TestOnlyTheseFilesRunSudo holds the list
// whole, so a new caller of sudo names the subcommand a unit must let run it.
var execsSudo = map[string]string{
	filepath.Join("host", "verify.go"): "verify",
	filepath.Join("host", "check.go"):  "check",
}

// sudoUnitBreaks is each shipped unit that runs a subcommand which execs
// sudo, under a setting that keeps sudo from starting: sudo-rs refuses to run
// with the no-new-privileges flag set, which NoNewPrivileges= sets and
// DynamicUser= implies (systemd.exec(5)). The setting is the one systemd
// ends with, across the unit's file and every drop-in that reaches it.
func sudoUnitBreaks(t *testing.T, dir string, shipped []string) []string {
	t.Helper()
	var breaks []string
	for _, unit := range shipped {
		if strings.Contains(unit, "/") {
			continue
		}
		subcommand := hqHostSubcommand(unitValue(t, filepath.Join(dir, unit), "ExecStart"))
		if !slices.Contains(slices.Collect(maps.Values(execsSudo)), subcommand) {
			continue
		}
		for _, key := range []string{"NoNewPrivileges", "DynamicUser"} {
			value, from := "", ""
			for _, name := range append([]string{unit}, dropInsOf(unit, shipped)...) {
				if v := unitValue(t, filepath.Join(dir, name), key); v != "" {
					value, from = v, name
				}
			}
			if systemdTrue(value) {
				breaks = append(breaks, fmt.Sprintf("%s sets %s=%s, but %s runs hq-host %s, which runs sudo, and sudo-rs refuses to start under no-new-privileges", from, key, value, unit, subcommand))
			}
		}
	}
	return breaks
}

// effective is what systemd ends with for key of a shipped unit in dir, read
// across its file and every drop-in that reaches it: the last value, and the
// words of every value since the last empty one, which is what a list setting
// (a capability set, address families) holds.
func effective(t *testing.T, dir, unit, key string) (last string, list []string) {
	t.Helper()
	shipped, err := Shipped(dir)
	if err != nil {
		t.Fatal(err)
	}
	for _, name := range append([]string{unit}, dropInsOf(unit, shipped)...) {
		f, err := os.Open(filepath.Join(dir, name))
		if err != nil {
			t.Fatal(err)
		}
		lines := bufio.NewScanner(f)
		for lines.Scan() {
			if value, ok := strings.CutPrefix(lines.Text(), key+"="); ok {
				last = value
				if value == "" {
					list = nil
				}
				list = append(list, strings.Fields(value)...)
			}
		}
		f.Close()
		if err := lines.Err(); err != nil {
			t.Fatal(err)
		}
	}
	return last, list
}

// hqHostSubcommand is the subcommand an ExecStart line gives hq-host, or ""
// for a line that runs another program.
func hqHostSubcommand(exec string) string {
	fields := strings.Fields(exec)
	for i, field := range fields[:max(len(fields)-1, 0)] {
		if filepath.Base(strings.TrimLeft(field, "@-:+!")) == "hq-host" {
			return fields[i+1]
		}
	}
	return ""
}

func TestOnlyTheseFilesRunSudo(t *testing.T) {
	root := ".."
	found := map[string]bool{}
	err := filepath.WalkDir(root, func(path string, entry fs.DirEntry, err error) error {
		if err != nil || entry.IsDir() || !strings.HasSuffix(path, ".go") || strings.HasSuffix(path, "_test.go") {
			return err
		}
		file, err := parser.ParseFile(token.NewFileSet(), path, nil, 0)
		if err != nil {
			return err
		}
		ast.Inspect(file, func(node ast.Node) bool {
			if call, ok := node.(*ast.CallExpr); ok {
				for _, arg := range call.Args {
					if literal, ok := arg.(*ast.BasicLit); ok && literal.Kind == token.STRING && literal.Value == `"sudo"` {
						relative, _ := filepath.Rel(root, path)
						found[relative] = true
					}
				}
			}
			return true
		})
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	for file := range found {
		if _, listed := execsSudo[file]; !listed {
			t.Errorf("%s runs sudo: name it in execsSudo with the hq-host subcommand that reaches it", file)
		}
	}
	for file := range execsSudo {
		if _, runs := found[file]; !runs {
			t.Errorf("%s no longer runs sudo: drop it from execsSudo", file)
		}
	}
}

// copyUnits is the shipped unit directory, copied where a case may break it.
func copyUnits(t *testing.T) string {
	t.Helper()
	dir := t.TempDir()
	if err := os.CopyFS(dir, os.DirFS(shippedUnits)); err != nil {
		t.Fatal(err)
	}
	return dir
}

func TestAUnitThatBreaksARuleIsNamed(t *testing.T) {
	const sudoRuns = "severino-hq-script-drift.service.d/"
	for name, c := range map[string]struct {
		write map[string]string
		named string
	}{
		"a drop-in that replaces the command":      {map[string]string{"severino-hq-web.service.d/20-exec.conf": "[Service]\nExecStart=\nExecStart=/bin/true\n"}, "severino-hq-web.service.d/20-exec.conf"},
		"an account by number":                     {map[string]string{"severino-hq-unit.socket.d/10-owner.conf": "[Socket]\nSocketUser=10001\n"}, "severino-hq-unit.socket.d/10-owner.conf"},
		"a connection's instance kept once failed": {map[string]string{"severino-hq-sign-web@.service.d/10-keep.conf": "[Unit]\nCollectMode=inactive\n"}, "severino-hq-sign-web.socket"},
		"a socket that accepts, never collected": {map[string]string{
			"example.socket":   "[Socket]\nListenStream=/run/example.sock\nSocketMode=0600\nAccept=yes\n",
			"example@.service": "[Unit]\nStartLimitIntervalSec=0\n[Service]\nExecStart=/bin/true\n",
		}, "example.socket"},
		"a socket of no stated mode":         {map[string]string{"example.socket": "[Socket]\nListenStream=/run/example/a.sock\nDirectoryMode=0700\n"}, "example.socket"},
		"a socket open to every account":     {map[string]string{"example.socket": "[Socket]\nListenStream=/run/example/a.sock\nSocketMode=0666\n"}, "example.socket"},
		"a service with a start limit":       {map[string]string{"example.service": "[Service]\nExecStart=/bin/true\n"}, "example.service"},
		"sudo kept from starting":            {map[string]string{sudoRuns + "40-harden.conf": "[Service]\nNoNewPrivileges=yes\n"}, sudoRuns + "40-harden.conf"},
		"sudo kept from starting everywhere": {map[string]string{"severino-hq-.service.d/40-harden.conf": "[Service]\nNoNewPrivileges=true\n"}, "severino-hq-.service.d/40-harden.conf"},
		"sudo under an account of no host":   {map[string]string{sudoRuns + "20-dynamic.conf": "[Service]\nDynamicUser=on\n"}, sudoRuns + "20-dynamic.conf"},
		// Emptied, the unit's own widening leaves the shared sandbox's flag.
		"sudo under the shared sandbox": {map[string]string{sudoRuns + "30-sandbox.conf": ""}, "severino-hq-.service.d/20-sandbox.conf"},
	} {
		t.Run(name, func(t *testing.T) {
			dir := copyUnits(t)
			for name, body := range c.write {
				put(t, filepath.Join(dir, name), body)
			}
			if breaks := unitRuleBreaks(t, dir); len(breaks) != 1 || !strings.HasPrefix(breaks[0], c.named+" ") {
				t.Errorf("named %v, want %s alone", breaks, c.named)
			}
		})
	}
}

// Shipped leaves out what a person copies into place (a template would put
// example values into production) and the strays a checkout grows.
func TestShippedLeavesOutTemplatesAndStrays(t *testing.T) {
	dir := t.TempDir()
	for _, name := range []string{"a.service", "a.timer", "b.path", "a.service.d/10-x.conf",
		"a.service.d/20-y.conf.example", "connect.conf.example", "README", ".DS_Store", "nested/deeper/c.service"} {
		put(t, filepath.Join(dir, name), "")
	}

	shipped, err := Shipped(dir)

	if err != nil {
		t.Fatal(err)
	}
	if want := []string{"a.service", "a.service.d/10-x.conf", "a.timer", "b.path"}; !slices.Equal(shipped, want) {
		t.Errorf("shipped %v, want %v", shipped, want)
	}
	if _, err := Shipped(filepath.Join(dir, "absent")); err == nil {
		t.Error("a directory that is not there ships nothing, and is no error")
	}
}

// The setup keeps running what stays up once started, and runs again what
// ends once it has run: a unit that ends by design is never one it finds
// stopped on every apply. Its unit and drop-ins say which, as systemd reads
// them.
func TestTheSetupRunsWhatEndsByDesignAndKeepsTheRest(t *testing.T) {
	dir := t.TempDir()
	for name, body := range map[string]string{
		"probe@.service":                 "[Service]\nType=oneshot\n",
		"probe@.service.d/10-x.conf":     "[Service]\nUser=example\n",
		"render.service":                 "[Service]\nType=oneshot\n",
		"mark.service":                   "[Service]\nType=oneshot\nRemainAfterExit=yes\n",
		"held.service":                   "[Service]\nType=oneshot\n",
		"held.service.d/10-remain.conf":  "[Service]\nRemainAfterExit=true\n",
		"serve.service":                  "[Service]\nType=exec\n",
		"watch.path":                     "[Path]\nPathExists=/run/example\n",
		"paths.target.d/10-example.conf": "[Unit]\nWants=probe@web.service\n",
	} {
		put(t, filepath.Join(dir, name), body)
	}
	shipped, err := Shipped(dir)
	if err != nil {
		t.Fatal(err)
	}

	once, err := runOnce(dir, shipped, append(slices.Clone(shipped), "probe@web.service"))

	if err != nil {
		t.Fatal(err)
	}
	if want := []string{"render.service", "probe@web.service"}; !slices.Equal(once, want) {
		t.Errorf("runs %v once, want %v", once, want)
	}
}
