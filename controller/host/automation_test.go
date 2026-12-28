package host

import (
	"bytes"
	"context"
	"encoding/json"
	"net/netip"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/host/hosttest"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
)

// automationSource is the repository whose runner image the fixture pins.
const automationSource Source = "example/hq"

const automationImageRef = "ghcr.io/example/hq/runner@sha256:" + "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

// worker is a host whose worker has a run waiting in each profile.
type worker struct {
	f      *fakeHost
	a      *Automation
	grant  Grant
	stderr bytes.Buffer
	// queued is what HQ answers the ask of which profiles have work, given
	// the profiles asked.
	queued func(asked []string) (string, int)
}

func newWorker(t *testing.T) *worker {
	t.Helper()
	f := newFakeHost(t)
	w := &worker{f: f, queued: func(asked []string) (string, int) { return waitingAnswer(asked), 0 }}
	journal := filepath.Join(f.root, "journal")
	if err := os.Mkdir(journal, 0o700); err != nil {
		t.Fatal(err)
	}
	put(t, filepath.Join(f.machine.Lib, AutomationImage), automationImageRef+"\n")
	f.images[automationImageRef] = true
	w.grant = Grant{Name: "automation-projects", Repositories: []string{"example/playbooks"},
		Permissions: map[string]string{"contents": "read"}, Path: filepath.Join(f.root, "grant", "github_token")}
	put(t, w.grant.Path, "example-token-one")
	f.Over(func(c hosttest.Call) (bool, error) {
		if !c.Is("docker exec " + hostcore.Container + " hq-controller waiting ") {
			return false, nil
		}
		out, code := w.queued(c.Args[5:])
		return true, c.Exits(code, out, "")
	})
	w.a = &Automation{
		Machine:     f.machine,
		Source:      automationSource,
		SecretDir:   rendered(t, f.root),
		Journal:     journal,
		NoExec:      func(path string) (bool, error) { return path == journal, nil },
		Project:     &AutomationConfig{Repository: "example/playbooks", Grant: w.grant.Name},
		Grants:      []Grant{relocated(examplePull, f.root), w.grant},
		ID:          "example-host",
		Bound:       time.Hour,
		TokenPoll:   time.Hour,
		Connections: func() error { return nil },
		Lock:        func(context.Context) (func(), error) { return func() {}, nil },
		Stdout:      &bytes.Buffer{}, Stderr: &w.stderr,
	}
	return w
}

// run launches the worker and answers each container it ran, in order.
func (w *worker) run(t *testing.T) []ran {
	t.Helper()
	if err := w.a.Run(context.Background()); err != nil {
		t.Fatal(err)
	}
	return w.f.ran
}

// waitingAnswer is `hq-controller waiting`'s answer naming profiles.
func waitingAnswer(profiles []string) string {
	answer, _ := json.Marshal(map[string]any{"ok": true, "profiles": profiles})
	return string(answer)
}

// A pass starts a worker only for a profile HQ holds a queued run or scan
// for, so an idle pass copies no key, starts no container and confines nothing; one HQ
// cannot answer starts every profile's, so no queued work is stranded.
func TestAPassStartsOnlyTheWorkersHQHoldsWorkFor(t *testing.T) {
	both := []string{change, connections.ReadProfile}
	for name, c := range map[string]struct {
		answer string
		code   int
		ran    []string
	}{
		"nothing is queued":           {waitingAnswer([]string{}), 0, nil},
		"one profile's run is queued": {waitingAnswer([]string{change}), 0, []string{change}},
		"HQ does not answer":          {`{"ok":false,"message":"The bridge has no such action."}`, 1, both},
	} {
		t.Run(name, func(t *testing.T) {
			w := newWorker(t)
			w.queued = func(asked []string) (string, int) {
				if !slices.Equal(asked, both) {
					t.Errorf("HQ was asked of %v", asked)
				}
				if lent, _ := filepath.Glob(filepath.Join(w.a.SecretDir, "automation.*")); len(lent) > 0 {
					t.Errorf("keys were copied before HQ was asked: %v", lent)
				}
				return c.answer, c.code
			}
			var ran []string
			for _, box := range w.run(t) {
				ran = append(ran, box.told()["HQ_AUTOMATION_PROFILE"])
			}
			if !slices.Equal(ran, c.ran) || len(ran) == 0 && len(w.f.tables) != 0 {
				t.Errorf("the workers of %v started, want %v, and nft was given %v", ran, c.ran, w.f.tables)
			}
		})
	}
}

// The worker's table names the destinations of the connections it is lent and
// no other. One whose host the table cannot name is left out, and said.
func TestTheWorkerReachesOnlyItsConnectionsBeyondPublicAddresses(t *testing.T) {
	w := newWorker(t)

	w.run(t)

	want := automationEgress
	want.reach = []netip.AddrPort{netip.MustParseAddrPort("192.0.2.10:22"), netip.MustParseAddrPort("198.51.100.7:7722")}
	if got := w.f.tables[want.table]; got != want.load() {
		t.Errorf("nft was given\n%s", got)
	}
	if !strings.Contains(w.stderr.String(), "example-named") {
		t.Errorf("a connection the table cannot name is left out without a word: %q", w.stderr.String())
	}
}

// The variables the worker is told are the ones hq_runner reads, each one,
// and each profile's worker keeps a journal of its own.
func TestTheWorkerIsToldWhatHqRunnerReads(t *testing.T) {
	source, err := os.ReadFile(filepath.Join("..", "..", "hq_runner", "__main__.py"))
	if err != nil {
		t.Fatal(err)
	}
	read := map[string]bool{}
	for line := range strings.SplitSeq(string(source), "\n") {
		if _, value, ok := strings.Cut(line, ` = "HQ_AUTOMATION_`); ok {
			read["HQ_AUTOMATION_"+strings.TrimSuffix(strings.Fields(value)[0], `"`)] = true
		}
	}
	journals := map[string]bool{}
	for _, box := range newWorker(t).run(t) {
		told := box.told()
		for name := range told {
			if !read[name] {
				t.Errorf("the worker is told %s, which hq_runner does not read", name)
			}
		}
		if len(told) != len(read) || told["HQ_AUTOMATION_ID"] != "example-host" || told["HQ_AUTOMATION_REPOSITORY"] != "example/playbooks" {
			t.Errorf("the worker is told %v, hq_runner reads %v", told, read)
		}
		if journal := told["HQ_AUTOMATION_JOURNAL"]; journals[journal] {
			t.Errorf("two profiles' workers share the journal %s", journal)
		} else {
			journals[journal] = true
		}
	}
}

// A token root replaces while the worker runs reaches the worker, already
// its own when it takes the name.
func TestTheWorkersTokenIsKeptCurrent(t *testing.T) {
	w := newWorker(t)
	run := t.TempDir()
	if err := os.Mkdir(filepath.Join(run, "token"), 0o700); err != nil {
		t.Fatal(err)
	}
	lent, err := w.a.lendToken(run, w.grant.Path, nil)
	if err != nil {
		t.Fatal(err)
	}
	put(t, w.grant.Path, "example-token-two")
	var owned []string
	w.a.Owner = func(_ *os.Root, name string) error { owned = append(owned, name); return nil }

	if _, err := w.a.lendToken(run, w.grant.Path, lent); err != nil {
		t.Fatal(err)
	}

	if read := text(filepath.Join(run, "token", automationTokenName)); read != "example-token-two" {
		t.Errorf("the worker reads %q", read)
	}
	if len(owned) != 1 || owned[0] == automationTokenName {
		t.Errorf("the token is given to the worker as %v, not before it takes its name", owned)
	}
	if entries, _ := os.ReadDir(filepath.Join(run, "token")); len(entries) != 1 {
		t.Errorf("the token directory holds %d files", len(entries))
	}
}

// A worker that outlives its bound is stopped and its container removed.
func TestAWorkerPastItsBoundIsRemoved(t *testing.T) {
	w := newWorker(t)
	w.a.Bound = 50 * time.Millisecond
	w.f.Over(func(c hosttest.Call) (bool, error) {
		if !c.Is("docker run ") {
			return false, nil
		}
		w.f.keep(c.Args[1:])
		return true, c.Hangs()
	})

	if err := w.a.Run(context.Background()); err == nil {
		t.Fatal("a worker past its bound ended well")
	}

	calls := w.f.Lines()
	if want := "docker rm --force --volumes " + value(w.f.ran[0].args, "--name"); calls[len(calls)-1] != want {
		t.Errorf("the container was left: %q", calls)
	}
}

// Nothing runs where there is nothing to run, or nothing to run it safely
// with: no automation entry, a tree with no worker image or one no deploy
// verified, a journal a program could run from. A grant whose token is not
// placed yet is a wait, which the pass that places it ends, never a failure.
func TestNoWorkerStartsWithoutWhatItNeeds(t *testing.T) {
	pinned := func(image string) func(w *worker) {
		return func(w *worker) {
			put(t, filepath.Join(w.a.Lib, AutomationImage), image+"\n")
			w.f.images[image] = true
		}
	}
	for name, change := range map[string]func(w *worker){
		"no automation entry":               func(w *worker) { w.a.Project = nil },
		"no image":                          func(w *worker) { _ = os.Remove(filepath.Join(w.a.Lib, AutomationImage)) },
		"no token yet":                      func(w *worker) { _ = os.Remove(w.grant.Path) },
		"no journal":                        func(w *worker) { _ = os.Remove(w.a.Journal) },
		"a journal that runs programs":      func(w *worker) { w.a.NoExec = func(string) (bool, error) { return false, nil } },
		"a journal that cannot be asked of": func(w *worker) { w.a.NoExec = func(string) (bool, error) { return true, os.ErrPermission } },
		"an unpinned image":                 pinned("ghcr.io/example/hq/runner:latest"),
		"another repository's image":        pinned(strings.Replace(automationImageRef, "example/hq", "example/other", 1)),
		"an image no deploy pulled":         func(w *worker) { delete(w.f.images, automationImageRef) },
	} {
		t.Run(name, func(t *testing.T) {
			w := newWorker(t)
			change(w)

			err := w.a.Run(context.Background())

			if (err == nil) != (name == "no automation entry" || name == "no token yet") || len(w.f.ran) != 0 {
				t.Errorf("Run returned %v, and %d workers ran", err, len(w.f.ran))
			}
		})
	}
}
