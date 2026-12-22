package host

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"github.com/joeseverino/severino-hq/controller/runtime"
	"github.com/joeseverino/severino-hq/controller/secretstatus"
)

// lentHeld is a document's records as the controller reads them from the
// directory the launch lent.
func lentHeld[T any, N ~string](t *testing.T, l *launch, kind N) ([]T, error) {
	t.Helper()
	dir := t.TempDir()
	if data, given := l.mounted[heldPath(heldTarget, string(kind))]; given {
		if err := os.WriteFile(heldPath(dir, string(kind)), data, 0o400); err != nil {
			t.Fatal(err)
		}
	}
	return ReadHeld[T](dir, string(kind))
}

// Only the whole document root writes is read: any other is refused aloud,
// and never read as nothing.
func TestOnlyRootsOwnDocumentIsRead(t *testing.T) {
	const kind, whole = "host.firewall", `{"records":[{"record":"interface-binding","accept_requires_interface":true}],"refused":""}`
	elsewhere := filepath.Join(t.TempDir(), "elsewhere.json")
	if err := os.WriteFile(elsewhere, []byte(whole), 0o600); err != nil {
		t.Fatal(err)
	}
	write := func(body string) func(string) error {
		return func(path string) error { return os.WriteFile(path, []byte(body), 0o600) }
	}
	if err := write(whole)(heldPath(filepath.Dir(elsewhere), kind)); err != nil {
		t.Fatal(err)
	}
	if found, err := ReadHeld[runtime.HostFirewallRecord](filepath.Dir(elsewhere), kind); err != nil || len(found) != 1 || !found[0].AcceptRequiresInterface {
		t.Fatalf("read %+v (%v)", found, err)
	}
	for name, make := range map[string]func(path string) error{
		"none":                 func(string) error { return nil },
		"an empty file":        write(""),
		"no records":           write(`{}`),
		"a member not its own": write(`{"records":[{"record":"interface-binding","tailnet_only":true}],"refused":""}`),
		"a wrong type":         write(`{"records":[{"accept_requires_interface":"yes"}],"refused":""}`),
		"a member twice":       write(`{"records":[],"records":[],"refused":""}`),
		"another case":         write(`{"Records":[],"refused":""}`),
		"trailing data":        write(whole + "]"),
		"more than its bound":  write(whole + strings.Repeat(" ", heldMaxBytes)),
		"root's own refusal":   write(`{"records":[],"refused":"nft did not run"}`),
		"a link":               func(path string) error { return os.Symlink(elsewhere, path) },
		"a directory":          func(path string) error { return os.Mkdir(path, 0o700) },
	} {
		t.Run(name, func(t *testing.T) {
			dir := t.TempDir()
			if err := make(heldPath(dir, kind)); err != nil {
				t.Fatal(err)
			}
			if found, err := ReadHeld[runtime.HostFirewallRecord](dir, kind); err == nil {
				t.Errorf("read as %+v", found)
			}
		})
	}
}

// Root's reason for a reading it could not take reaches the controller, and
// one this host has nothing to take from leaves no document.
func TestAReadingNotTakenSaysWhy(t *testing.T) {
	l := newLaunch(t)

	l.run(t, Plan)

	if found, err := lentHeld[runtime.HostFilesystemRecord](t, l, runtime.ResourceKindHostFilesystem); err == nil || !strings.Contains(err.Error(), "the filesystems' space could not be read") {
		t.Errorf("filesystems with no mount table: %+v (%v)", found, err)
	}
	if _, given := l.mounted[heldPath(heldTarget, string(runtime.ResourceKindHostFirewall))]; given {
		t.Error("a host with no firewall chain is given a firewall reading")
	}
	if !slices.Contains(l.envs(), heldEnv+"="+heldTarget) {
		t.Errorf("the directory is not named: %v", l.envs())
	}
}

func readingOf(packages ...string) hostcore.RebootReading {
	return hostcore.RebootReading{ReadAt: "2030-01-01T00:00:00Z", Pending: true, Packages: packages}
}

func TestThePackageListStopsAtTheContractsCount(t *testing.T) {
	reading := readingOf(slices.Repeat([]string{"example"}, rebootPackages+5)...)

	record, err := RebootRecord(reading)

	if err != nil || len(record.Packages) != rebootPackages {
		t.Errorf("%d packages kept, the contract admits %d (%v)", len(record.Packages), rebootPackages, err)
	}
}

// A time or an action no reading can hold refuses it, whichever machine
// answered it.
func TestARestartReadingOfAnotherShapeIsRefused(t *testing.T) {
	timeless, half := readingOf(), readingOf()
	timeless.ReadAt = ""
	half.ScheduledAction = "reboot"
	for name, reading := range map[string]hostcore.RebootReading{"no time": timeless, "an action with no time": half} {
		if record, err := RebootRecord(reading); err == nil {
			t.Errorf("%s reads as %+v", name, record)
		}
	}
}

// lockStatus is the daemon's lock status as its local API answers it
// (ipnstate.TailnetLockStatus at v1.104.7), with invented keys and names.
const lockStatus = `{
  "Enabled": true,
  "Head": null,
  "PublicKey": "nlpub:0000000000000000000000000000000000000000000000000000000000000001",
  "NodeKeySigned": true,
  "TrustedKeys": [
    {"Kind": "25519", "Key": "nlpub:0f4e1c9a2b7d3e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7", "Metadata": null, "Votes": 1},
    {"Kind": "25519", "Key": "nlpub:AB00000000000000000000000000000000000000000000000000000000000003", "Metadata": {"added-by": "example"}, "Votes": 2}
  ],
  "VisiblePeers": [],
  "FilteredPeers": [
    {"Name": "phone.example.ts.net.", "ID": 2, "StableID": "nexample2"},
    {"Name": "", "ID": 1, "StableID": "nexample1"}
  ],
  "StateID": 1
}`

// Each key is in the form the lock commands take, which the device reading
// carries too, so the two join by equality.
func TestTheLockIsReadFromTheDaemonsStatus(t *testing.T) {
	l := newLaunch(t)
	l.controller.Tailscaled = tailnetDaemon(t, []byte(lockStatus))

	l.run(t, Plan)

	found, err := lentHeld[runtime.HostTailnetLockRecord](t, l, runtime.ResourceKindHostTailnetLock)
	want := []runtime.HostTailnetLockRecord{{
		Record: "lock", Enabled: true, NodeKeySigned: true,
		Signers: []runtime.TailnetLockSigner{
			{Key: "tlpub:0f4e1c9a2b7d3e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7", Kind: "25519", Metadata: map[string]string{}, Votes: 1},
			{Key: "tlpub:ab00000000000000000000000000000000000000000000000000000000000003", Kind: "25519", Metadata: map[string]string{"added-by": "example"}, Votes: 2},
		},
		LockedOut: []string{"nexample1", "phone.example.ts.net."},
	}}
	if err != nil || !reflect.DeepEqual(found, want) {
		t.Errorf("read %+v (%v), want %+v", found, err, want)
	}
}

// A daemon that does not answer, or answers something else, is a failed read
// that says why, never an empty lock.
func TestALockNotTakenIsNeverAnEmptyReading(t *testing.T) {
	for name, socket := range map[string]string{
		"no daemon": filepath.Join(t.TempDir(), "absent.sock"),
		"not json":  tailnetDaemon(t, []byte("not json")),
	} {
		l := newLaunch(t)
		l.controller.Tailscaled = socket

		l.run(t, Plan)

		if found, err := lentHeld[runtime.HostTailnetLockRecord](t, l, runtime.ResourceKindHostTailnetLock); err == nil || !strings.Contains(err.Error(), "tailnet daemon") {
			t.Errorf("%s reads as %+v (%v)", name, found, err)
		}
	}
}

// tailnetStatus is the daemon's status as its local API answers it
// (ipnstate.Status at v1.106.7), with invented machines and people.
const tailnetStatus = `{
  "Version": "1.106.7",
  "Self": {"ID": "nSELF", "PublicKey": "key-aa", "HostName": "this-node", "DNSName": "this-node.example.ts.net.", "OS": "linux", "UserID": 1,
    "TailscaleIPs": ["192.0.2.1"], "Addrs": ["198.51.100.1:41641"], "Relay": "nyc", "LastSeen": "0001-01-01T00:00:00Z",
    "LastHandshake": "0001-01-01T00:00:00Z", "Online": true, "PeerAPIURL": ["http://192.0.2.1:1234"], "sshHostKeys": ["ssh-ed25519 sentinel-host-key"]},
  "Peer": {
    "key-cc": {"ID": "nPHONE", "HostName": "a-phone", "UserID": 9, "TailscaleIPs": null, "Addrs": null},
    "key-bb": {"ID": "nEDGE", "HostName": "an-edge", "UserID": 2, "Tags": ["tag:web", "tag:server"], "CurAddr": "198.51.100.2:41641",
      "RxBytes": 5, "TxBytes": 7, "LastSeen": "2026-01-02T12:00:00+01:00", "LastHandshake": "2026-01-02T12:00:00.5+01:00",
      "ExitNode": true, "ExitNodeOption": true, "Active": true, "KeyExpiry": "2026-11-04T00:00:00Z"},
    "key-dd": {"ID": "nNAMELESS", "HostName": ""}
  },
  "User": {"1": {"LoginName": "owner@example.com", "DisplayName": "Owner"}, "2": {"LoginName": "tagged-devices"}}
}`

// A device's record holds what the daemon said of it: an untagged machine has
// no tags and a tagged one no user, where one the daemon says neither of
// leaves both unread. Nothing else of the status is lent.
func TestTheTailnetIsReadFromTheDaemonsStatus(t *testing.T) {
	l := newLaunch(t)
	l.controller.Tailscaled = tailnetDaemon(t, []byte(tailnetStatus))

	l.run(t, Plan)

	found, err := lentHeld[runtime.TailscaleDeviceRecord](t, l, runtime.ResourceKindTailscaleDevice)
	exit := &[]string{"0.0.0.0/0", "::/0"}
	want := []runtime.TailscaleDeviceRecord{
		{Name: "this-node", NodeID: "nSELF", PublicKey: "key-aa", DNSName: "this-node.example.ts.net", Os: "linux", Self: true, Online: true,
			Addresses: []string{"192.0.2.1"}, Endpoints: []string{"198.51.100.1:41641"}, Relay: "nyc", User: new("owner@example.com"), Tags: &[]string{}},
		{Name: "an-edge", NodeID: "nEDGE", Addresses: []string{}, Endpoints: []string{}, DirectEndpoint: "198.51.100.2:41641", RxBytes: 5, TxBytes: 7,
			LastSeen: "2026-01-02T11:00:00Z", LastHandshake: "2026-01-02T11:00:00Z", KeyExpires: "2026-11-04T00:00:00Z", Active: true, ExitNodeInUse: true,
			AdvertisedRoutes: exit, EnabledRoutes: exit, User: new(""), Tags: &[]string{"tag:server", "tag:web"}},
		{Name: "a-phone", NodeID: "nPHONE", Addresses: []string{}, Endpoints: []string{}},
	}
	if err != nil || !reflect.DeepEqual(found, want) {
		t.Errorf("read %+v (%v), want %+v", found, err, want)
	}
	for path, data := range l.mounted {
		if strings.Contains(string(data), "sentinel-host-key") {
			t.Errorf("%s holds what no record declares", path)
		}
	}
}

// A host with no daemon has no local tailnet. One whose daemon answers
// anything but a whole status is a failed read that says why.
func TestATailnetNotTakenIsNeverAnEmptyReading(t *testing.T) {
	document := heldPath(heldTarget, string(runtime.ResourceKindTailscaleDevice))
	none := newLaunch(t)
	none.controller.Tailscaled = filepath.Join(t.TempDir(), "absent.sock")
	none.run(t, Plan)
	if data, given := none.mounted[document]; given {
		t.Errorf("a host with no daemon is given %s", data)
	}
	for name, answer := range map[string]string{
		"not json":            "not json",
		"no machine":          `{}`,
		"a node of no shape":  `{"Self": "not a node"}`,
		"more than its bound": tailnetStatus + strings.Repeat(" ", tailnetLimit),
	} {
		l := newLaunch(t)
		l.controller.Tailscaled = tailnetDaemon(t, []byte(answer))

		l.run(t, Plan)

		if found, err := lentHeld[runtime.TailscaleDeviceRecord](t, l, runtime.ResourceKindTailscaleDevice); err == nil || !strings.Contains(err.Error(), "tailnet daemon") {
			t.Errorf("%s reads as %+v (%v)", name, found, err)
		}
	}
}

// The renderer's document is what HQ reads, less its own version, and never
// the file or the directory the secrets are in.
func TestTheRenderersStatusIsItsOwnDocument(t *testing.T) {
	const said = `"last_attempt":{"at":"2026-01-02T00:00:00Z","outcome":"failed","failure":"connect_denied"},` +
		`"last_success":{"at":"2026-01-01T00:00:00Z","rendered_at":"2025-12-31T23:00:00Z","content_version":42,` +
		`"counts":{"items_read":20,"connections":9,"app_variables":31,"identities":2,"signing_keys":1}},` +
		`"connect":{"read_at":"2026-01-02T00:00:00Z","version":"1.8.1","dependencies":[{"service":"sync","status":"TOKEN_NEEDED"}]}}`
	l := newLaunch(t)
	status := filepath.Join(l.controller.SecretDir, "status.json")
	if err := os.WriteFile(status, []byte(`{"schema_version":1,`+said), 0o600); err != nil {
		t.Fatal(err)
	}

	l.run(t, Plan)

	found, err := lentHeld[runtime.HostRenderStatusRecord](t, l, runtime.ResourceKindHostRenderStatus)
	if err != nil || len(found) != 1 || found[0].Renderer != "hq" || found[0].State != runtime.HostRenderStatusRecordStateRead {
		t.Fatalf("read %+v (%v)", found, err)
	}
	var want, got any
	document, _ := json.Marshal(found[0].Status)
	if json.Unmarshal([]byte("{"+said), &want) != nil || json.Unmarshal(document, &got) != nil || !reflect.DeepEqual(got, want) {
		t.Errorf("read %s", document)
	}
	for _, arg := range l.args {
		if strings.Contains(arg, "source="+status) || strings.Contains(arg, "source="+l.controller.SecretDir+",") {
			t.Errorf("the document or its directory was mounted: %s", arg)
		}
	}
}

// A renderer's document that cannot be read is a record saying why, since
// silence would hide a renderer that never ran.
func TestARenderStatusThatCannotBeReadSaysWhy(t *testing.T) {
	write := func(body string) func(string) error {
		return func(path string) error { return os.WriteFile(path, []byte(body), 0o600) }
	}
	for name, c := range map[string]struct {
		put    func(path string) error
		reason runtime.HostRenderStatusRecordReason
	}{
		"no document":            {func(string) error { return nil }, "missing"},
		"a directory":            {func(path string) error { return os.Mkdir(path, 0o700) }, "unreadable"},
		"a link to a secret":     {func(path string) error { return os.Symlink("controller-connections.json", path) }, "unreadable"},
		"an unnamed member":      {write(`{"schema_version":1,"last_attempt":{"at":"2026-01-01T00:00:00Z","outcome":"current"},"vault":"example"}`), "invalid"},
		"another schema version": {write(`{"schema_version":2,"last_attempt":{"at":"2026-01-01T00:00:00Z","outcome":"current"}}`), "invalid"},
		"past its bound":         {write(strings.Repeat(" ", secretstatus.MaxBytes+1)), "oversized"},
	} {
		t.Run(name, func(t *testing.T) {
			l := newLaunch(t)
			if err := c.put(filepath.Join(l.controller.SecretDir, "status.json")); err != nil {
				t.Fatal(err)
			}

			l.run(t, Plan)

			found, err := lentHeld[runtime.HostRenderStatusRecord](t, l, runtime.ResourceKindHostRenderStatus)
			want := []runtime.HostRenderStatusRecord{{Renderer: "hq", State: runtime.HostRenderStatusRecordStateUnreadable, Reason: c.reason}}
			if err != nil || !reflect.DeepEqual(found, want) {
				t.Errorf("read %+v (%v)", found, err)
			}
			if strings.Contains(strings.Join(l.args, "\n"), sentinel) {
				t.Error("a link's target reached the launch")
			}
		})
	}
}

const (
	lastRun    = `{"records":[{"owner":"example","repositories":["example/app"],"outcome":"ok","exit_code":0,"started_at":"2030-01-02T03:00:00Z","finished_at":"2030-01-02T03:20:00Z","branches":[]}],"refused":""}`
	lastWalked = `{"records":[{"revision":"` + rehearsedRevision + `","image":"` + next + `","result":"running","checks":[{"name":"migrate","outcome":"ok,0","held":true},{"name":"plan","outcome":"not one","held":true}],"reason":"","pages":[],"extensions":[]}],"refused":""}`
)

// What root kept of what it last ran reaches the next pass. A document in
// another shape is none when an earlier release left it, and refused aloud
// when this one did.
func TestWhatRootLastRanIsGivenToTheNextPass(t *testing.T) {
	const run, rehearsal = runtime.ResourceKindGitHubDependencyRun, runtime.ResourceKindHostRehearsal
	keep := func(t *testing.T, dependencyRun, walked string, written time.Duration) *launch {
		l := newLaunch(t)
		if err := l.f.machine.Record(running); err != nil {
			t.Fatal(err)
		}
		recorded, err := os.Stat(l.controller.ReleasePath())
		if err != nil {
			t.Fatal(err)
		}
		at := recorded.ModTime().Add(written)
		for path, body := range map[string]string{l.controller.DependencyRun: dependencyRun, l.controller.RehearsalPagesPath(): walked} {
			if err := errors.Join(os.MkdirAll(filepath.Dir(path), 0o700), os.WriteFile(path, []byte(body), 0o600), os.Chtimes(path, at, at)); err != nil {
				t.Fatal(err)
			}
		}
		l.run(t, Plan)
		return l
	}

	l := keep(t, lastRun, lastWalked, -time.Minute)
	if runs, err := lentHeld[runtime.GitHubDependencyRunRecord](t, l, run); err != nil || len(runs) != 1 || runs[0].Owner != "example" {
		t.Errorf("the last run reads as %+v (%v)", runs, err)
	}
	// An outcome the contract does not admit is left out alone.
	if walks, err := lentHeld[runtime.HostRehearsalRecord](t, l, rehearsal); err != nil || len(walks) != 1 || walks[0].Image != next || len(walks[0].Checks) != 1 {
		t.Errorf("the last rehearsal reads as %+v (%v)", walks, err)
	}

	for _, written := range []time.Duration{-time.Minute, time.Minute} {
		l = keep(t, `{"version":1,"runs":[]}`, `{"revision":"","pages":{}}`, written)
		for _, kind := range []runtime.ResourceKind{run, rehearsal} {
			if _, given := l.mounted[heldPath(heldTarget, string(kind))]; given != (written > 0) {
				t.Errorf("%s in another shape, written %s from the release: given %v", kind, written, given)
			}
		}
	}

	l = keep(t, lastRun, strings.Replace(lastWalked, rehearsedRevision, "", 1), time.Minute)
	if walks, err := lentHeld[runtime.HostRehearsalRecord](t, l, rehearsal); err == nil || !strings.Contains(err.Error(), "names no release") {
		t.Errorf("a rehearsal of no release reads as %+v (%v)", walks, err)
	}
}

// A page or an extension the contract does not admit is left out of the
// record alone, and what was not measured is absent.
func TestTheWalkIsKeptAsItsRecordAdmits(t *testing.T) {
	r := &rehearsing{}
	r.walked(walk{
		Unread:     "no active operator to sign in as",
		Extensions: []runtime.ComposedExtension{{ID: "example.notes", Version: "1.2.0"}, {ID: "an extension", Version: "1"}},
		Pages: map[string]runtime.RehearsedPage{
			"/infrastructure/": {Status: 200, Queries: 40, Rows: 6},
			"/":                {Status: 302, Queries: 3},
			"/a page":          {Status: 200},
			"/no-status/":      {},
			"/negative/":       {Status: 200, Rows: -1},
		},
	})
	want := runtime.HostRehearsalRecord{
		Reason:     "no active operator to sign in as",
		Extensions: []runtime.ComposedExtension{{ID: "example.notes", Version: "1.2.0"}},
		Pages:      []runtime.RehearsedPage{{Page: "/", Status: 302, Queries: 3}, {Page: "/infrastructure/", Status: 200, Queries: 40, Rows: 6}},
	}
	if !reflect.DeepEqual(r.record, want) || measured(0) != nil || *measured(2140) != 2140 {
		t.Errorf("kept %+v, want %+v", r.record, want)
	}
}
