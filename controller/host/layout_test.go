package host

import (
	"fmt"
	"net"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
)

// unitSetting is one key of one shipped unit, as systemd would read its span.
func unitSetting(t *testing.T, unit, key string) time.Duration {
	t.Helper()
	value, _ := effective(t, shippedUnits, unit, key)
	if seconds, err := strconv.Atoi(value); err == nil {
		return time.Duration(seconds) * time.Second
	}
	span, err := time.ParseDuration(strings.Replace(value, "min", "m", 1))
	if err != nil {
		t.Fatalf("%s %s=%q is not a span this test reads", unit, key, value)
	}
	return span
}

// declaredSeconds is the bound the Python module at path declares under name.
func declaredSeconds(t *testing.T, path, name string) time.Duration {
	t.Helper()
	source, err := os.ReadFile(filepath.Join("..", "..", filepath.FromSlash(path)))
	if err != nil {
		t.Fatal(err)
	}
	found := regexp.MustCompile(`(?m)^` + name + ` = (\d+)$`).FindSubmatch(source)
	if found == nil {
		t.Fatal(path + " declares no " + name)
	}
	seconds, _ := strconv.Atoi(string(found[1]))
	return time.Duration(seconds) * time.Second
}

// serveSeconds is the bound hq/config/serve.py declares under name.
func serveSeconds(t *testing.T, name string) time.Duration {
	t.Helper()
	return declaredSeconds(t, "hq/config/serve.py", name)
}

// The port systemd holds is the one the image's server binds on its own, and
// only that one: the server says it serves there, and its health asks there.
func TestSystemdHoldsTheAddressTheImageListensAt(t *testing.T) {
	found := regexp.MustCompile(`(?m)^LISTENS_AT = \("([^"]+)", (\d+)\)$`).FindStringSubmatch(text(filepath.Join("..", "..", "hq", "config", "serve.py")))
	if found == nil {
		t.Fatal("hq/config/serve.py declares no LISTENS_AT")
	}
	address := net.JoinHostPort(found[1], found[2])
	if held, _ := effective(t, shippedUnits, WebSocketUnit, "ListenStream"); held != address || !strings.HasPrefix(readyURL, "http://"+address+"/") {
		t.Errorf("systemd holds %q and HQ's health asks %s, and the image serves at %s", held, readyURL, address)
	}
	if needs, _ := effective(t, shippedUnits, hostcore.WebUnit, "Requires"); needs != WebSocketUnit {
		t.Errorf("the web unit requires %q, not the unit that holds its port", needs)
	}
}

// Each bound that lies within another leaves it room: a boot's steps, a
// request's, and what a launcher runs before its unit is stopped.
func TestTheUnitsKeepTheBoundsTheirWorkNests(t *testing.T) {
	for _, check := range []struct {
		what      string
		got, want time.Duration
		exact     bool
	}{
		{"the secrets unit's start timeout is one render", unitSetting(t, SecretsUnit, "TimeoutStartSec"), RenderBound, true},
		// A start first stops a container a killed run left behind.
		{"the web unit waits out a stop, a render, the release phase and HQ's start", unitSetting(t, hostcore.WebUnit, "TimeoutStartSec"), StopBound + RenderBound + ReleaseBound + HealthStartPeriod, false},
		{"the web unit lets hq-host's own stop finish", unitSetting(t, hostcore.WebUnit, "TimeoutStopSec"), StopBound, false},
		// sd_watchdog_enabled(3): ping at least every half of the limit.
		{"a healthy HQ's pings keep its watchdog", unitSetting(t, hostcore.WebUnit, "WatchdogSec"), 2*HealthEvery - 1, false},
		// Its server's bound, then the bridge's within the lifespan, then a
		// request cut on a thread as the process exits.
		{"HQ is given its last moment and three graceful bounds before docker kills it", StopGrace, serveSeconds(t, "LAME_DUCK_SECONDS") + 3*serveSeconds(t, "GRACEFUL_SHUTDOWN_SECONDS"), true},
		{"the longest run a playbook may ask for is the one the worker is given room for", LongestRun, declaredSeconds(t, "hq/platform/application/automation_manifest.py", "LONGEST_TIMEOUT_SECONDS"), true},
		// A container past its bound is removed, which has a minute.
		{"the worker's unit waits out its removal", unitSetting(t, AutomationUnit, "TimeoutStartSec"), AutomationBound + time.Minute, false},
		// Every owner's run ends by its token's expiry, which the hand-off
		// holds within one token's life.
		{"Renovate's unit waits out its tokens and a removal", unitSetting(t, RenovateUnit, "TimeoutStartSec"), TokenLife + clockSkew + time.Minute, false},
		{"a reload is answered before systemd ends it", unitSetting(t, hostcore.WebUnit, "TimeoutStartSec"), AskBound + time.Second, false},
		{"a sweep may run longer than a glance", unitSetting(t, ControllerUnit, "TimeoutStartSec"), unitSetting(t, GlanceUnit, "TimeoutStartSec"), false},
		{"a deploy waits out the longest unit request", deployLockWait, unitSetting(t, "severino-hq-unit@.service", "RuntimeMaxSec"), false},
		{"a signer's caller waits no longer than a minute", time.Minute + 1, unitSetting(t, "severino-hq-sign-web@.service", "RuntimeMaxSec"), false},
		{"nor the manager's", time.Minute + 1, unitSetting(t, "severino-hq-sign-controller@.service", "RuntimeMaxSec"), false},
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

// The resident units, which only these tests name.
const (
	listenerUnit = "severino-hq-listener.service"
	eventsUnit   = "severino-hq-events.service"
)

// What the shipped files and the launchers both name is the same in each: the
// path a doorbell or a socket is at, the program a unit starts, and the
// account that alone enters what tmpfiles makes.
func TestTheShippedFilesNameWhatTheLaunchersDo(t *testing.T) {
	rules := map[string]string{}
	for _, name := range []string{"tmpfiles/severino-hq.conf", "sysusers/severino-hq.conf"} {
		for _, rule := range deployLines(t, name) {
			rules[strings.Join(rule[:2], " ")] = strings.Join(rule[2:], " ")
		}
	}
	web := fmt.Sprintf("0700 %d %d -", hostcore.WebUID, hostcore.WebGID)
	handoff := fmt.Sprintf("2710 %d root -", hostcore.WebUID)
	for rule, want := range map[string]string{
		"d " + UnitSocketDir: web, "d " + filepath.Dir(LocalEventsSocket): web, "d " + AutomationState: web,
		"d " + filepath.Dir(WebHandoffs[0]): "0700 root root -", "d " + WebHandoffs[0]: handoff, "d " + WebHandoffs[1]: handoff,
		"d " + DeployLockDir: "0700 root root -", "f " + DeployLock: "0600 root root -", "f " + WebLock: "0600 root root -",
	} {
		if rules[rule] != want {
			t.Errorf("tmpfiles makes %s %q, not %q", rule, rules[rule], want)
		}
	}
	holds := func(unit string, settings map[string]string) {
		t.Helper()
		for key, want := range settings {
			if got, _ := effective(t, shippedUnits, unit, key); got != want {
				t.Errorf("%s sets %s=%q, not %q", unit, key, got, want)
			}
		}
	}
	const instance = "@%i."
	// A doorbell is removed before what it rings for is read, and a path unit
	// looks again at a file that exists when what it started ends, so a ring
	// during a pass starts the next; a change it would swallow.
	holds("severino-hq-ring@.path", map[string]string{"PathExists": hostcore.RunDir + "/%i-doorbell", "Unit": "severino-hq-%i.service", "PathChanged": ""})
	holds(hostcore.WebUnit, map[string]string{"ExecStart": HostProgram + " run-web", "ExecReload": HostProgram + " hand-over"})
	holds(GlanceUnit, map[string]string{"ExecStart": HostProgram + " controller --glance", "ExecStartPre": "/bin/rm -f " + hostcore.RunDir + "/glance-doorbell"})
	holds(AutomationUnit, map[string]string{"ExecStart": HostProgram + " automation", "ExecStartPre": "/bin/rm -f " + AutomationDoorbell})
	holds("severino-hq-automation.timer", map[string]string{"Unit": AutomationUnit})
	// What holds a stream holds it while HQ runs, and starts again with it.
	// The listener with nothing to hold stops, and starts when a render
	// changes the connections.
	holds(listenerUnit, map[string]string{"ExecStart": HostProgram + " controller --events", "Restart": "on-failure", "PartOf": hostcore.WebUnit, "Requires": ""})
	holds("severino-hq-listener.path", map[string]string{"PathChanged": filepath.Join(hostcore.SecretDir, "controller-connections.json")})
	holds(eventsUnit, map[string]string{"ExecStart": HostProgram + " events", "Restart": "always", "PartOf": hostcore.WebUnit, "Requires": ""})
	holds("severino-hq-unit.socket", map[string]string{"ListenStream": UnitSocket})
	// hq-host's own errors go to the journal, never into the answer.
	holds("severino-hq-unit@.service", map[string]string{"ExecStart": HostProgram + " unit --serve", "StandardError": "journal"})
	holds("severino-hq-workerd.socket", map[string]string{"ListenStream": LocalEventsSocket})
	holds("severino-hq-workerd-keys.service", map[string]string{"ExecStart": HostProgram + " mint-keys " + LocalEventsKeys + " " + Lib + "/deploy/workerd/keys"})

	// Each caller's signer is reached by its caller's group alone, at a socket
	// and in a directory that are root's, and owns that caller's key alone. The
	// probe runs under the signer's own sandbox, at boot and whenever a key's
	// directory changes, on no socket, and a host whose keys are in files is a
	// success to it.
	_, booted := effective(t, shippedUnits, "multi-user.target.d/severino-hq-sign-probe.conf", "Wants")
	_, watched := effective(t, shippedUnits, "paths.target.d/severino-hq-sign-probe.conf", "Wants")
	for _, caller := range SignCallers {
		dir, group, account := filepath.Join(SignSocketDir, caller), SignGroupOf(caller), SignerOf(caller)
		holds("severino-hq-sign-"+caller+".socket", map[string]string{
			"ListenStream": filepath.Join(dir, SignSocketName), "SocketUser": "root", "SocketGroup": group, "SocketMode": "0660", "DirectoryMode": "0750",
			// One that calls too often waits, rather than closing its socket
			// for good.
			"TriggerLimitIntervalSec": "0", "PollLimitIntervalSec": "2s", "PollLimitBurst": "20"})
		if few, _ := effective(t, shippedUnits, "severino-hq-sign-"+caller+".socket", "MaxConnections"); !slices.Contains([]string{"1", "2", "3", "4"}, few) {
			t.Errorf("%s holds up to %q signers at once", caller, few)
		}
		holds("severino-hq-sign-"+caller+"@.service", map[string]string{"ExecStart": HostProgram + " sign --serve " + caller,
			"StandardInput": "socket", "StandardOutput": "socket", "StandardError": "journal"})
		for rule, want := range map[string]string{
			"d " + dir: "0750 root " + group + " -", "d " + filepath.Join(SignKeyDir, caller): "0700 " + account + " " + account + " -",
			"g " + group: "-", "m " + account: TPMGroup,
		} {
			if rules[rule] != want {
				t.Errorf("%s is %q, not %q", rule, rules[rule], want)
			}
		}
		if !strings.HasPrefix(rules["u! "+account], "- ") {
			t.Errorf("sysusers declares no locked account %s", account)
		}
		if !slices.Contains(booted, SignProbeOf(caller)) || !slices.Contains(watched, strings.Replace(SignProbePathUnit, "@.", "@"+caller+".", 1)) {
			t.Errorf("nothing probes %s's key at boot, or when its directory changes: %v, %v", caller, booted, watched)
		}
	}
	holds(SignProbeUnit, map[string]string{"ExecStart": HostProgram + " sign --probe %i", "ConditionPathExists": "", "StandardInput": "", "StandardError": "journal",
		"SuccessExitStatus": strconv.Itoa(SignProbeInFile)})
	holds(SignProbePathUnit, map[string]string{"PathChanged": SignKeyDir + "/%i", "Unit": strings.Replace(SignProbeUnit, "@.", instance, 1)})
	// Each of HQ's directories above the keys is declared entered by anyone,
	// so an install opens one a host had made shut.
	for dir := SignKeyDir; dir != filepath.Dir(StateDir); dir = filepath.Dir(dir) {
		if rules["d "+dir] != "0755 root root -" {
			t.Errorf("tmpfiles makes %s %q, which a signer may not enter", dir, rules["d "+dir])
		}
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
