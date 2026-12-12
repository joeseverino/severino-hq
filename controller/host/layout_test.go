package host

import (
	"bufio"
	"fmt"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"
)

// unitSetting is one key of one shipped unit, as systemd would read its span.
func unitSetting(t *testing.T, unit, key string) time.Duration {
	t.Helper()
	file, err := os.Open(filepath.Join("..", "..", "deploy", "systemd", unit))
	if err != nil {
		t.Fatal(err)
	}
	defer file.Close()
	lines := bufio.NewScanner(file)
	for lines.Scan() {
		value, ok := strings.CutPrefix(lines.Text(), key+"=")
		if !ok {
			continue
		}
		if seconds, err := strconv.Atoi(value); err == nil {
			return time.Duration(seconds) * time.Second
		}
		span, err := time.ParseDuration(strings.Replace(value, "min", "m", 1))
		if err != nil {
			t.Fatalf("%s %s=%s is not a span this test reads", unit, key, value)
		}
		return span
	}
	if err := lines.Err(); err != nil {
		t.Fatal(err)
	}
	t.Fatalf("%s sets no %s", unit, key)
	return 0
}

// graceful is how long HQ's servers let a request in flight finish once asked
// to stop, as hq/config/serve.py declares it.
func graceful(t *testing.T) time.Duration {
	t.Helper()
	source, err := os.ReadFile(filepath.Join("..", "..", "hq", "config", "serve.py"))
	if err != nil {
		t.Fatal(err)
	}
	found := regexp.MustCompile(`(?m)^GRACEFUL_SHUTDOWN_SECONDS = (\d+)$`).FindSubmatch(source)
	if found == nil {
		t.Fatal("hq/config/serve.py declares no GRACEFUL_SHUTDOWN_SECONDS")
	}
	seconds, _ := strconv.Atoi(string(found[1]))
	return time.Duration(seconds) * time.Second
}

func TestTheUnitsKeepTheBoundsABootNests(t *testing.T) {
	for _, check := range []struct {
		what      string
		got, want time.Duration
		exact     bool
	}{
		{"the secrets unit's start timeout is one render", unitSetting(t, SecretsUnit, "TimeoutStartSec"), RenderBound, true},
		// A start first stops a container a killed run left behind.
		{"the web unit waits out a stop, a render, the release phase and HQ's start", unitSetting(t, hostcore.WebUnit, "TimeoutStartSec"), StopBound + RenderBound + ReleaseBound + HealthStartPeriod, false},
		{"the web unit lets hq-host's own stop finish", unitSetting(t, hostcore.WebUnit, "TimeoutStopSec"), StopBound, false},
		// Its server's bound, then the bridge's within the lifespan, then a
		// request cut on a thread as the process exits.
		{"HQ is given its three graceful bounds before docker kills it", StopGrace, 3 * graceful(t), true},
	} {
		if check.exact && check.got != check.want || !check.exact && check.got <= check.want {
			t.Errorf("%s: unit says %s, the bound is %s", check.what, check.got, check.want)
		}
	}
}

// The image makes each directory a volume mounts over, owned by the account
// HQ runs as, so a volume first mounted there takes that owner, and installs
// the controller where a pass runs it.
func TestTheImageMakesWhatTheLayoutNames(t *testing.T) {
	dockerfile, err := os.ReadFile(filepath.Join("..", "..", "Dockerfile"))
	if err != nil {
		t.Fatal(err)
	}
	var made, owned, private string
	for line := range strings.SplitSeq(string(dockerfile), "\n") {
		if after, ok := strings.CutPrefix(line, "RUN mkdir -p "); ok {
			made = " " + after
		}
		if _, after, ok := strings.Cut(line, "chown -R severino:severino "); ok {
			owned = " " + after + " "
		}
		if _, after, ok := strings.Cut(line, "chmod 0700 "); ok {
			private = " " + after + " "
		}
	}
	for _, volume := range Volumes {
		if !strings.Contains(made, " "+volume.Target+" ") {
			t.Errorf("the image does not make %s, where %s is mounted", volume.Target, volume.Name)
		}
	}
	// A bridge socket's directory is the web account's alone from the image
	// on, before any volume is mounted there.
	for _, socket := range []string{BridgeSocket, AutomationBridgeSocket, EventsBridgeSocket} {
		directory := " " + filepath.Dir(socket) + " "
		if !strings.Contains(owned, directory) || !strings.Contains(private, directory) {
			t.Errorf("the image does not give %s to the web account alone", filepath.Dir(socket))
		}
	}
	// A pass runs the controller the image builds, where the launcher says.
	if !strings.Contains(string(dockerfile), "FROM scratch AS programs\nCOPY --from=controller /out/ /\n") ||
		!strings.Contains(string(dockerfile), "\nCOPY --from=programs /hq-controller "+ControllerProgram+"\n") {
		t.Errorf("the image does not install the controller it builds at %s", ControllerProgram)
	}
}

// The socket, its directory's owner and the program it starts are what the
// launcher and hq-host unit are built on, so the shipped files restate them.
// The glance's doorbell starts a glance pass, and still stands when that pass
// ends if it was rung during it: the pass removes it before reading, and a
// path unit looks again at a file that exists, never at a change, when what it
// started stops.
func TestARefreshDuringAGlanceStartsTheNext(t *testing.T) {
	systemd := filepath.Join("..", "..", "deploy", "systemd")
	path := filepath.Join(systemd, "severino-hq-ring@.path")
	doorbell := hostcore.RunDir + "/glance-doorbell"
	if got := strings.ReplaceAll(unitValue(t, path, "PathExists"), "%i", "glance"); got != doorbell {
		t.Errorf("the glance path waits on %q, not %s", got, doorbell)
	}
	if got := unitValue(t, path, "PathChanged"); got != "" {
		t.Errorf("the glance path waits on a change to %s, which a pass under way swallows", got)
	}
	if got := strings.ReplaceAll(unitValue(t, path, "Unit"), "%i", "glance"); got != GlanceUnit {
		t.Errorf("the glance path starts %q", got)
	}
	service := filepath.Join(systemd, GlanceUnit)
	if got := unitValue(t, service, "ExecStartPre"); got != "/bin/rm -f "+doorbell {
		t.Errorf("the glance pass does not remove its doorbell before it reads: %q", got)
	}
	if got := unitValue(t, service, "ExecStart"); got != HostProgram+" controller --glance" {
		t.Errorf("the glance unit runs %q", got)
	}
}

// The resident units, which only these tests name.
const (
	listenerUnit = "severino-hq-listener.service"
	eventsUnit   = "severino-hq-events.service"
)

// The glance and listener units are given no more than the controller unit:
// each setting that confines the controller confines them the same way, and
// they write nowhere the controller cannot.
func TestThePartialPassUnitsAreGivenNoMoreThanTheControllers(t *testing.T) {
	systemd := filepath.Join("..", "..", "deploy", "systemd")
	for _, unit := range []string{GlanceUnit, listenerUnit} {
		for _, key := range []string{"User", "Group", "NoNewPrivileges", "PrivateTmp", "ProtectHome", "ProtectSystem", "WorkingDirectory"} {
			want, _ := effective(t, systemd, ControllerUnit, key)
			if got, _ := effective(t, systemd, unit, key); got != want {
				t.Errorf("%s=%q for %s, %q for the controller", key, got, unit, want)
			}
		}
		// What it may write, hold or reach is what the controller may.
		for _, key := range []string{"ReadWritePaths", "CapabilityBoundingSet", "RestrictAddressFamilies", "SystemCallFilter"} {
			_, wide := effective(t, systemd, ControllerUnit, key)
			_, given := effective(t, systemd, unit, key)
			for _, word := range given {
				if !slices.Contains(wide, word) {
					t.Errorf("%s's %s holds %s, which the controller's does not", unit, key, word)
				}
			}
		}
	}
	// Its container dials out through dockerd's network, never the unit's. The
	// listener's unit is in the host's network only to load its container's
	// egress table, as the controller's is to read the firewall.
	if net, _ := effective(t, systemd, GlanceUnit, "PrivateNetwork"); !systemdTrue(net) {
		t.Errorf("%s reaches the host's network (PrivateNetwork=%q)", GlanceUnit, net)
	}
	if got, bound := unitSetting(t, GlanceUnit, "TimeoutStartSec"), unitSetting(t, ControllerUnit, "TimeoutStartSec"); got >= bound {
		t.Errorf("a glance may run %s, as long as a sweep's %s", got, bound)
	}
}

// The listener holds the socket for as long as HQ runs: started again
// whenever it fails, started when a render changes the connections, and
// with HQ, so it runs the image HQ runs. With nothing to hold it stops.
func TestThelistenerUnitHoldsTheSocketWhileHQRuns(t *testing.T) {
	service := filepath.Join("..", "..", "deploy", "systemd", listenerUnit)
	if got := unitValue(t, service, "ExecStart"); got != HostProgram+" controller --events" {
		t.Errorf("the listener unit runs %q", got)
	}
	if got := unitValue(t, service, "Restart"); got != "on-failure" {
		t.Errorf("the listener is started again on %q", got)
	}
	if got := unitValue(t, service, "PartOf"); got != hostcore.WebUnit {
		t.Errorf("the listener is part of %q, not HQ's unit", got)
	}
	path := filepath.Join("..", "..", "deploy", "systemd", "severino-hq-listener.path")
	if got := unitValue(t, path, "PathChanged"); got != filepath.Join(hostcore.SecretDir, "controller-connections.json") {
		t.Errorf("the listener is started when %q changes, not the rendered connections", got)
	}
}

// The events watcher holds Docker's socket and the system bus, so it is given the shared
// sandbox and nothing more: no network, no address family but AF_UNIX, no
// capability, nowhere to write and no credential. It holds the stream while
// HQ runs, and restarts with it.
func TestTheEventsWatcherRunsInTheSharedSandboxAlone(t *testing.T) {
	shipped, err := Shipped(shippedUnits)
	if err != nil {
		t.Fatal(err)
	}
	for _, name := range dropInsOf(eventsUnit, shipped) {
		if !strings.HasPrefix(name, "severino-hq-.service.d/") {
			t.Errorf("%s is widened by %s", eventsUnit, name)
		}
	}
	setting := func(key string) (string, []string) { return effective(t, shippedUnits, eventsUnit, key) }
	if net, _ := setting("PrivateNetwork"); !systemdTrue(net) {
		t.Errorf("the watcher reaches the host's network (PrivateNetwork=%q)", net)
	}
	if _, families := setting("RestrictAddressFamilies"); !slices.Equal(families, []string{"AF_UNIX"}) {
		t.Errorf("the watcher may open sockets of %v", families)
	}
	if _, held := setting("CapabilityBoundingSet"); len(held) != 0 {
		t.Errorf("the watcher may hold %v", held)
	}
	for _, key := range []string{"ReadWritePaths", "LoadCredential", "LoadCredentialEncrypted", "SetCredential", "ImportCredential", "EnvironmentFile", "Environment"} {
		if value, _ := setting(key); value != "" {
			t.Errorf("the watcher is given %s=%s", key, value)
		}
	}
	service := filepath.Join(shippedUnits, eventsUnit)
	if got := unitValue(t, service, "ExecStart"); got != HostProgram+" events" {
		t.Errorf("the watcher unit runs %q", got)
	}
	if got := unitValue(t, service, "Restart"); got != "always" {
		t.Errorf("the watcher is started again only on %q", got)
	}
	if got := unitValue(t, service, "PartOf"); got != hostcore.WebUnit {
		t.Errorf("the watcher is part of %q, not HQ's unit", got)
	}
}

func TestTheControllerUnitMayWriteWhatAPassPrepares(t *testing.T) {
	writable := strings.Fields(unitValue(t, filepath.Join("..", "..", "deploy", "systemd", ControllerUnit), "ReadWritePaths"))
	for _, path := range []string{ACMEDir, SealDir, filepath.Dir(SealPublicKey)} {
		if !slices.Contains(writable, path) {
			t.Errorf("a pass prepares %s, which its unit may not write", path)
		}
	}
}

// sandboxPaths are the [Service] keys whose paths systemd sets up a
// service's namespace or start on, so one that does not exist refuses the
// start (status 226/NAMESPACE, or 200/CHDIR) unless it is prefixed with "-"
// (systemd.exec(5)).
var sandboxPaths = []string{"ReadWritePaths", "ReadOnlyPaths", "InaccessiblePaths", "ExecPaths", "NoExecPaths",
	"BindPaths", "BindReadOnlyPaths", "WorkingDirectory", "RootDirectory"}

// Every directory a service's sandbox names is there before any of HQ's
// units starts, on a host that has just booted as on one the release before
// set up, since a deploy's rehearsal starts each service in its sandbox
// there: the tmpfiles rule declares it (and so each directory above it),
// which the setup and every release's preinstall apply; a shipped mount
// unit mounts it; or it is in the tree the unit's own program is synced
// with. A path that may be absent is prefixed with "-".
func TestEverySandboxNamesOnlyDirectoriesThatAreMadeBeforeItStarts(t *testing.T) {
	made := map[string]bool{}
	for _, rule := range deployLines(t, "tmpfiles/severino-hq.conf") {
		if len(rule) > 1 {
			for dir := filepath.Clean(rule[1]); dir != "/"; dir = filepath.Dir(dir) {
				made[dir] = true
			}
		}
	}
	shipped, err := Shipped(shippedUnits)
	if err != nil {
		t.Fatal(err)
	}
	for _, name := range shipped {
		if strings.HasSuffix(name, ".mount") {
			made[unitValue(t, filepath.Join(shippedUnits, name), "Where")] = true
		}
	}
	services, err := sandboxed(shippedUnits)
	if err != nil {
		t.Fatal(err)
	}
	for _, service := range services {
		named := map[string][]string{}
		for _, property := range service.properties {
			key, value, _ := strings.Cut(strings.TrimPrefix(property, "--property="), "=")
			if !slices.Contains(sandboxPaths, key) {
				continue
			}
			if value == "" {
				delete(named, key)
			}
			named[key] = append(named[key], strings.Fields(value)...)
		}
		for key, paths := range named {
			for _, path := range paths {
				path, _, _ = strings.Cut(strings.TrimPrefix(path, "+"), ":")
				if strings.HasPrefix(path, "-") || path == "~" || made[path] || path == Lib || strings.HasPrefix(path, Lib+"/") {
					continue
				}
				t.Errorf("%s's %s names %s, which nothing makes before it starts: declare it in deploy/tmpfiles/severino-hq.conf, or prefix it with - where it may be absent",
					service.name, key, path)
			}
		}
	}
}

func TestTheUnitSocketIsWhereTheLayoutSays(t *testing.T) {
	systemd := filepath.Join("..", "..", "deploy", "systemd")
	if got := unitValue(t, filepath.Join(systemd, "severino-hq-unit.socket"), "ListenStream"); got != UnitSocket {
		t.Errorf("the socket listens on %s, the controller is told %s", got, UnitSocket)
	}
	service := filepath.Join(systemd, "severino-hq-unit@.service")
	if got := unitValue(t, service, "ExecStart"); got != HostProgram+" unit --serve" {
		t.Errorf("a connection starts %q", got)
	}
	if got := unitValue(t, service, "StandardError"); got != "journal" {
		t.Errorf("hq-host's own errors go to %q, where they would reach the answer", got)
	}
	rules, err := os.ReadFile(filepath.Join("..", "..", "deploy", "tmpfiles", "severino-hq.conf"))
	if err != nil {
		t.Fatal(err)
	}
	want := fmt.Sprintf("d %s 0700 %d %d -", UnitSocketDir, hostcore.WebUID, hostcore.WebGID)
	if !slices.Contains(strings.Split(string(rules), "\n"), want) {
		t.Errorf("no tmpfiles rule %q makes the socket's directory the controller's alone", want)
	}
}

// The listener is lent the socket and the token where the units put them:
// the socket systemd binds in the web account's own directory, and the token
// among the keys the Worker's keys unit mints and its credentials read.
func TestTheLocalEventsWorkerIsWhereTheLayoutSays(t *testing.T) {
	systemd := filepath.Join("..", "..", "deploy", "systemd")
	if got := unitValue(t, filepath.Join(systemd, "severino-hq-workerd.socket"), "ListenStream"); got != LocalEventsSocket {
		t.Errorf("the listener's socket is bound at %s, the listener is lent %s", got, LocalEventsSocket)
	}
	if got := unitValue(t, filepath.Join(systemd, "severino-hq-workerd.socket"), "SocketUser"); got != strconv.Itoa(hostcore.WebUID) {
		t.Errorf("the listener's socket is %s's", got)
	}
	minted := HostProgram + " mint-keys " + LocalEventsKeys + " " + Lib + "/deploy/workerd/keys"
	if got := unitValue(t, filepath.Join(systemd, "severino-hq-workerd-keys.service"), "ExecStart"); got != minted {
		t.Errorf("the keys are minted by %q", got)
	}
	credential := LocalEventsTokenName + ":" + filepath.Join(LocalEventsKeys, LocalEventsTokenName)
	loaded, err := os.ReadFile(filepath.Join(systemd, "severino-hq-workerd.service.d", "10-keys.conf"))
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(loaded), "LoadCredential="+credential+"\n") {
		t.Errorf("the Worker reads no %s, the listener's token", credential)
	}
	want := fmt.Sprintf("d %s 0700 %d %d -", filepath.Dir(LocalEventsSocket), hostcore.WebUID, hostcore.WebGID)
	rules, err := os.ReadFile(filepath.Join("..", "..", "deploy", "tmpfiles", "severino-hq.conf"))
	if err != nil {
		t.Fatal(err)
	}
	if !slices.Contains(strings.Split(string(rules), "\n"), want) {
		t.Errorf("no tmpfiles rule %q makes the socket's directory the web account's alone", want)
	}
}

// deployLines is each line of a file under deploy/ that holds a rule, its
// fields split as tmpfiles.d(5) and sysusers.d(5) split them.
func deployLines(t *testing.T, name string) [][]string {
	t.Helper()
	data, err := os.ReadFile(filepath.Join("..", "..", "deploy", name))
	if err != nil {
		t.Fatal(err)
	}
	var rules [][]string
	for line := range strings.Lines(string(data)) {
		if fields := strings.Fields(line); len(fields) > 0 && !strings.HasPrefix(fields[0], "#") {
			rules = append(rules, fields)
		}
	}
	return rules
}

// Each caller's signer is an account of its own, never root, that owns that
// caller's key directory alone and reaches the TPM through tss; its socket
// and the socket's directory are root's, entered by the caller's group
// alone, which sysusers declares and lend gives the caller's container. The
// service widens the shared sandbox by the TPM's resource manager and
// nothing more, and sees its key read-only.
func TestEachSignerRunsAsItsCallersOwnAccountBehindItsCallersGroup(t *testing.T) {
	tmpfiles := map[string][]string{}
	for _, rule := range deployLines(t, "tmpfiles/severino-hq.conf") {
		if len(rule) > 1 {
			tmpfiles[rule[1]] = rule
		}
	}
	sysusers := map[string]bool{}
	for _, rule := range deployLines(t, "sysusers/severino-hq.conf") {
		sysusers[strings.Join(rule[:min(3, len(rule))], " ")] = true
	}
	wanted := strings.Fields(unitValue(t, filepath.Join(shippedUnits, "multi-user.target.d", "severino-hq-sign-probe.conf"), "Wants"))
	var services []string
	for _, caller := range SignCallers {
		dir := filepath.Join(SignSocketDir, caller)
		socket, service := "severino-hq-sign-"+caller+".socket", "severino-hq-sign-"+caller+"@.service"
		services = append(services, service, SignProbeUnit)
		if got := unitValue(t, filepath.Join(shippedUnits, socket), "ListenStream"); got != filepath.Join(dir, SignSocketName) {
			t.Errorf("%s listens on %s, not in %s", socket, got, dir)
		}
		// The kernel admits the caller's group alone, to the socket and to
		// the directory that holds it, both root's.
		group := unitValue(t, filepath.Join(shippedUnits, socket), "SocketGroup")
		if group != SignGroupOf(caller) || !sysusers["g "+group+" -"] {
			t.Errorf("%s admits group %q, which sysusers does not declare", socket, group)
		}
		for key, want := range map[string]string{
			"SocketUser": "root", "SocketMode": "0660", "DirectoryMode": "0750",
			"TriggerLimitIntervalSec": "0", "PollLimitIntervalSec": "2s", "PollLimitBurst": "20",
		} {
			if got := unitValue(t, filepath.Join(shippedUnits, socket), key); got != want {
				t.Errorf("%s sets %s=%q, not %q", socket, key, got, want)
			}
		}
		// A caller holds few signers at once, each for a bounded time.
		if most, err := strconv.Atoi(unitValue(t, filepath.Join(shippedUnits, socket), "MaxConnections")); err != nil || most < 1 || most > 8 {
			t.Errorf("%s runs up to %d signers at once (%v)", socket, most, err)
		}
		if bound := unitSetting(t, service, "RuntimeMaxSec"); bound <= 0 || bound > time.Minute {
			t.Errorf("a signer may run for %s", bound)
		}
		if got := tmpfiles[dir]; !slices.Equal(got, []string{"d", dir, "0750", "root", group, "-"}) {
			t.Errorf("tmpfiles makes %s %v, not root's entered by %s alone", dir, got, group)
		}
		// The signer's account owns the caller's key alone, and is tss's.
		account := unitValue(t, filepath.Join(shippedUnits, service), "User")
		if account != SignerOf(caller) {
			t.Errorf("%s runs as %q, not %s", service, account, SignerOf(caller))
		}
		if probe := strings.ReplaceAll(unitValue(t, filepath.Join(shippedUnits, SignProbeUnit), "User"), "%i", caller); probe != account {
			t.Errorf("%s probes %s's key as %q, not as %s", SignProbeUnit, caller, probe, account)
		}
		if !sysusers["u! "+account+" -"] || !sysusers["m "+account+" "+TPMGroup] {
			t.Errorf("sysusers does not declare %s, locked and in tss", account)
		}
		keys := filepath.Join(SignKeyDir, caller)
		if got := tmpfiles[keys]; !slices.Equal(got, []string{"d", keys, "0700", account, account, "-"}) {
			t.Errorf("tmpfiles makes %s %v, not %s's alone", keys, got, account)
		}
		// Each of HQ's directories above it is declared entered by anyone,
		// so an install opens one a host had made shut.
		for dir := filepath.Dir(keys); dir != filepath.Dir(StateDir); dir = filepath.Dir(dir) {
			got := tmpfiles[dir]
			entered := len(got) > 2 && got[0] == "d"
			if entered {
				mode, err := strconv.ParseUint(got[2], 8, 32)
				entered = err == nil && mode&0o001 != 0
			}
			if !entered {
				t.Errorf("tmpfiles makes %s %v, which %s may not enter", dir, got, account)
			}
		}
		if got := unitValue(t, filepath.Join(shippedUnits, service), "ExecStart"); got != HostProgram+" sign --serve "+caller {
			t.Errorf("%s runs %q", service, got)
		}
		for _, key := range []string{"StandardInput", "StandardOutput"} {
			if got, _ := effective(t, shippedUnits, service, key); got != "socket" {
				t.Errorf("%s sets %s=%q, not its connection", service, key, got)
			}
		}
		if !slices.Contains(wanted, SignProbeOf(caller)) {
			t.Errorf("nothing starts %s at boot", SignProbeOf(caller))
		}
	}
	// The probe runs on every host, at boot and whenever a key's directory
	// changes, under the signer's own sandbox, so what it proves is what a
	// request can reach; a host with a TPM and its keys in files is told so
	// by a run its unit counts a success.
	probe := filepath.Join(shippedUnits, SignProbeUnit)
	for key, want := range map[string]string{
		"ExecStart": HostProgram + " sign --probe %i", "ConditionPathExists": "",
		"SuccessExitStatus": strconv.Itoa(SignProbeInFile),
	} {
		if got := unitValue(t, probe, key); got != want {
			t.Errorf("%s sets %s=%q, not %q", SignProbeUnit, key, got, want)
		}
	}
	watched := strings.Fields(unitValue(t, filepath.Join(shippedUnits, "paths.target.d", "severino-hq-sign-probe.conf"), "Wants"))
	watcher := filepath.Join(shippedUnits, SignProbePathUnit)
	for key, want := range map[string]string{"PathChanged": SignKeyDir + "/%i", "Unit": strings.Replace(SignProbeUnit, "@.", "@%i.", 1)} {
		if got := unitValue(t, watcher, key); got != want {
			t.Errorf("%s sets %s=%q, not %q", SignProbePathUnit, key, got, want)
		}
	}
	for _, caller := range SignCallers {
		if path := strings.Replace(SignProbePathUnit, "@.", "@"+caller+".", 1); !slices.Contains(watched, path) {
			t.Errorf("nothing watches %s's key directory: paths.target wants %v", caller, watched)
		}
	}
	if got, _ := effective(t, shippedUnits, SignProbeUnit, "StandardInput"); got == "socket" {
		t.Errorf("%s reads a socket it is never handed, which systemd refuses to start", SignProbeUnit)
	}
	for _, service := range services {
		setting := func(key string) (string, []string) { return effective(t, shippedUnits, service, key) }
		if _, allowed := setting("DeviceAllow"); !slices.Equal(allowed, []string{TPMDevice, "rw"}) {
			t.Errorf("%s may open %v", service, allowed)
		}
		for key, want := range map[string]string{
			"DevicePolicy": "closed", "PrivateDevices": "no", "StandardError": "journal", "NoNewPrivileges": "yes",
			"PrivateNetwork": "yes", "ProtectSystem": "strict", "LoadCredential": ConfigCredential + ":" + ConfigFile,
		} {
			if got, _ := setting(key); got != want {
				t.Errorf("%s sets %s=%q, not %q", service, key, got, want)
			}
		}
		// Nothing a signer runs may write a key, or hold a capability.
		for _, key := range []string{"CapabilityBoundingSet", "AmbientCapabilities", "ReadWritePaths", "StateDirectory", "SupplementaryGroups"} {
			if _, held := setting(key); len(held) != 0 {
				t.Errorf("%s sets %s %v", service, key, held)
			}
		}
	}
}

func TestTheRenovateUnitOutlastsEveryRunItStarts(t *testing.T) {
	// Every owner's run ends by its token's expiry, which the handoff holds
	// within one token's life, and then its container is removed.
	if got, bound := unitSetting(t, RenovateUnit, "TimeoutStartSec"), TokenLife+clockSkew+time.Minute; got <= bound {
		t.Errorf("the unit stops a run at %s, before its tokens' %s", got, bound)
	}
}
