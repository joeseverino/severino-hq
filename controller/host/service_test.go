package host

import (
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
)

// plumbing is each [Service] setting that gives a service nothing: what it
// runs, when, and for how long. Any other is a row of the table below.
var plumbing = []string{"Type", "ExecStart", "ExecStartPre", "Restart", "RestartSec", "NotifyAccess", "WatchdogSec", "SuccessExitStatus", "WorkingDirectory",
	"TimeoutStartSec", "TimeoutStopSec", "RuntimeMaxSec", "StandardInput", "StandardOutput", "StandardError", "SystemCallErrorNumber"}

// settings is what systemd ends with for each [Service] setting of the
// shipped files named, the later over the earlier: a list, since a setting
// given again adds to it and an empty one empties it.
func settings(t *testing.T, files ...string) map[string]string {
	t.Helper()
	ends := map[string]string{}
	for _, name := range files {
		assignments, err := sectionAssignments(filepath.Join(shippedUnits, name), "[Service]")
		if err != nil {
			t.Fatal(err)
		}
		for _, assignment := range assignments {
			key, value, _ := strings.Cut(assignment, "=")
			switch {
			case value == "":
				ends[key] = ""
			case ends[key] == "" || value == "yes" || value == "no" || slices.Contains([]string{"ProtectProc", "ProcSubset", "User", "Group"}, key):
				ends[key] = value
			default:
				ends[key] += " " + value
			}
		}
	}
	return ends
}

// Each service runs in the sandbox every service of HQ's shares, but for what
// is written here: an account that is not root, what it may write, hold, open or
// reach, and each protection it goes without.
func TestEachServiceIsConfinedButForWhatItIsGiven(t *testing.T) {
	with := func(shared []string, more ...string) []string { return append(slices.Clone(shared), more...) }
	// What prepares a container's files gives them to its account, and what
	// confines its network loads an nftables table.
	owns := []string{"CapabilityBoundingSet=CAP_CHOWN CAP_DAC_OVERRIDE", "SystemCallFilter=@system-service ~@privileged @resources @chown"}
	netfilter := []string{"PrivateNetwork=no", "RestrictAddressFamilies=AF_UNIX AF_NETLINK"}
	confines := with(netfilter, "CapabilityBoundingSet=CAP_CHOWN CAP_DAC_OVERRIDE CAP_NET_ADMIN", owns[1])
	// Each caller's signer is an account of its own, given the TPM's resource
	// manager and nothing more: it writes nothing, its key least of all.
	signs := func(account string) []string {
		return []string{"User=" + account, "DeviceAllow=" + TPMDevice + " rw", "DevicePolicy=closed", "PrivateDevices=no", "LoadCredential=" + ConfigCredential + ":" + ConfigFile}
	}
	key := func(name, path string) string { return name + ":" + path }
	want := map[string][]string{
		AutomationUnit: with(confines, "ReadWritePaths="+hostcore.SecretDir+" "+hostcore.RunDir+" "+RunsDir),
		ControllerUnit: with(confines, "ReadWritePaths=/run "+ACMEDir+" "+SealDir+" "+filepath.Dir(SealPublicKey)),
		listenerUnit:   with(confines, "ReadWritePaths=/run"),
		// A glance's container dials out through docker's network, never the
		// unit's own.
		GlanceUnit: with(owns, "ReadWritePaths=/run"),
		"severino-hq-backup.service": with(owns, "ReadWritePaths="+BackupDir+" -/var/lib/docker/volumes/severino-hq_severino_data/_data", "UMask=0077",
			"Environment=SEVERINO_BACKUP_RETENTION_DAYS=30", "EnvironmentFile=-/etc/severino-hq/backup.env"),
		RenovateUnit: with(netfilter, "CapabilityBoundingSet=CAP_NET_ADMIN", "ReadWritePaths=/run/severino-hq-renovate "+RunsDir,
			"LogsDirectory=severino-hq", "LogsDirectoryMode=0700", "StateDirectory=severino-hq/renovate", "StateDirectoryMode=0700", "UMask=0077"),
		// It reads Connect on this host's loopback, and the port floor.
		SecretsUnit: {"CapabilityBoundingSet=CAP_CHOWN CAP_FOWNER CAP_DAC_OVERRIDE", owns[1], "PrivateNetwork=no", "RestrictAddressFamilies=AF_UNIX AF_INET",
			"IPAddressAllow=127.0.0.1", "ProcSubset=all", "ReadWritePaths=" + hostcore.SecretDir + " " + filepath.Dir(ACMEDir),
			"LimitCORE=0", "MemoryMax=512M", "MemorySwapMax=0", "TasksMax=128", "UMask=0077"},
		// sudo starts under no no-new-privileges.
		"severino-hq-script-drift.service": {"NoNewPrivileges=no", "RuntimeDirectory=severino-hq-verify"},
		"severino-hq-sign-web@.service":    signs(SignerOf(SignWeb)), "severino-hq-sign-controller@.service": signs(SignerOf(SignController)),
		SignProbeUnit:                      signs(SignerOf("%i")),
		"severino-hq-workerd-keys.service": {"ReadWritePaths=" + LocalEventsKeys},
		"severino-hq-workerd-tls.service": {"LogsDirectory=severino-hq", "LogsDirectoryMode=0700", "RuntimeDirectory=severino-hq-workerd-tls",
			"ReadWritePaths=" + RunsDir + " /var/lib/severino-hq/started"},
		"severino-hq-workerd.service": {"User=severino-hq-workerd", "IPAddressDeny=", "MemoryDenyWriteExecute=no", "StateDirectory=severino-hq-workerd", "StateDirectoryMode=0700",
			"LoadCredential=" + strings.Join([]string{key("POCKET_ID_WEBHOOK_SECRET", LocalEventsKeys+"/POCKET_ID_WEBHOOK_SECRET"),
				key(LocalEventsTokenName, LocalEventsKeys+"/"+LocalEventsTokenName), key("TLS_KEY", LocalEventsKeys+"-tls/key.pem"), key("TLS_CHAIN", LocalEventsKeys+"-tls/chain.pem")}, " ")},
		// The events watcher holds Docker's socket and the system bus.
		eventsUnit:                             nil,
		"severino-hq-listener-restart.service": nil,
		"severino-hq-unit@.service":            nil,
		hostcore.WebUnit:                       nil,
	}
	shipped, err := Shipped(shippedUnits)
	if err != nil {
		t.Fatal(err)
	}
	shared := settings(t, "severino-hq-.service.d/10-start-limit.conf", "severino-hq-.service.d/20-sandbox.conf")
	for key, want := range map[string]string{"NoNewPrivileges": "yes", "CapabilityBoundingSet": "", "PrivateNetwork": "yes", "RestrictAddressFamilies": "AF_UNIX",
		"ProtectSystem": "strict", "ProtectHome": "tmpfs", "PrivateDevices": "yes", "PrivateTmp": "yes"} {
		if got, set := shared[key]; !set || got != want {
			t.Errorf("the shared sandbox sets %s=%q, not %q", key, got, want)
		}
	}
	for _, unit := range shipped {
		if strings.Contains(unit, "/") || !strings.HasSuffix(unit, ".service") {
			continue
		}
		var given []string
		for key, value := range settings(t, append([]string{unit}, dropInsOf(unit, shipped)...)...) {
			if value != shared[key] && value != "root" && !strings.HasPrefix(key, "X-") && !slices.Contains(plumbing, key) {
				given = append(given, key+"="+value)
			}
		}
		slices.Sort(given)
		if expected := slices.Sorted(slices.Values(want[unit])); !slices.Equal(given, expected) {
			t.Errorf("%s is given\n%s\nwant\n%s", unit, strings.Join(given, "\n"), strings.Join(expected, "\n"))
		}
		delete(want, unit)
	}
	for unit := range want {
		t.Errorf("%s is not shipped", unit)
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
