package host

import (
	"bytes"
	"encoding/json"
	"errors"
	"maps"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/joeseverino/severino-hq/controller/internal/mask"
	"github.com/joeseverino/severino-hq/controller/internal/secret"
)

const exampleToken = "ghs_exampletokenvalue"

// dependencyHandoff is the file a pass leaves when a dependency run is due.
var dependencyHandoff = DependencyUpdates.HandoffName()

// examplePull is a placed grant as a host's configuration declares one.
var examplePull = Grant{
	Name:         "example-pull",
	Repositories: []string{"example/app", "example/site"},
	Permissions:  map[string]string{"contents": "read", "metadata": "read"},
	Path:         "/run/example-pull/github_token",
}

// relocated is grant with its path under root, as a test's host has it.
func relocated(grant Grant, root string) Grant {
	grant.Path = filepath.Join(root, grant.Path)
	return grant
}

// handoffDocument is a hand-off HQ takes, then edited.
func handoffDocument(t testing.TB, edit func(run, top map[string]any)) []byte {
	t.Helper()
	run := map[string]any{
		"owner":        "example",
		"repositories": []string{"example/app", "example/site"},
		"token":        exampleToken,
		"expires_at":   time.Now().Add(55 * time.Minute).UTC().Format(time.RFC3339),
	}
	top := map[string]any{"version": 1, "runs": []any{run}}
	if edit != nil {
		edit(run, top)
	}
	data, err := json.Marshal(top)
	if err != nil {
		t.Fatal(err)
	}
	return data
}

// refusedHandoffs is a hand-off broken in each way the contract has: a value
// out of its shape, a key left out, given twice or never named.
func refusedHandoffs(t testing.TB) map[string][]byte {
	refused := map[string][]byte{}
	for name, edit := range map[string]func(run, top map[string]any){
		"a repository of another owner":    func(run, _ map[string]any) { run["repositories"] = []string{"example/app", "other/app"} },
		"a repository given twice":         func(run, _ map[string]any) { run["repositories"] = []string{"example/app", "example/app"} },
		"a repository that climbs":         func(run, _ map[string]any) { run["repositories"] = []string{"example/.."} },
		"branches across two repositories": func(run, _ map[string]any) { run["branches"] = []string{"renovate/app-2.x"} },
		"a branch that is no branch": func(run, _ map[string]any) {
			run["repositories"], run["branches"] = []string{"example/app"}, []string{"renovate/x\nRENOVATE_X=1"}
		},
		"more branches than a run opens": func(run, _ map[string]any) {
			run["repositories"], run["branches"] = []string{"example/app"}, slices.Repeat([]string{"renovate/app-2.x"}, branchLimit+1)
		},
		"an owner GitHub would refuse": func(run, _ map[string]any) {
			run["owner"], run["repositories"] = "-example", []string{"-example/app"}
		},
		"an owner given twice": func(run, top map[string]any) {
			twin := maps.Clone(run)
			twin["owner"], twin["repositories"] = "Example", []string{"Example/app"}
			top["runs"] = []any{run, twin}
		},
		"a key the contract does not name": func(run, _ map[string]any) { run["path"] = "/etc/shadow" },
		"a key in another casing":          func(run, _ map[string]any) { run["Token"] = run["token"]; delete(run, "token") },
		"a token that ends a line":         func(run, _ map[string]any) { run["token"] = exampleToken + "\nRENOVATE_X=1" },
		"another version":                  func(_, top map[string]any) { top["version"] = 2 },
		"no runs":                          func(_, top map[string]any) { top["runs"] = []any{} },
	} {
		refused[name] = handoffDocument(t, edit)
	}
	for _, key := range []string{"version", "runs", "owner", "repositories", "token", "expires_at"} {
		refused["no "+key] = handoffDocument(t, func(run, top map[string]any) { delete(run, key); delete(top, key) })
	}
	valid := handoffDocument(t, nil)
	refused["the token twice"] = bytes.Replace(valid, []byte(`"token":`), []byte(`"token":"ghs_other","token":`), 1)
	refused["the version twice"] = bytes.Replace(valid, []byte(`{"runs":`), []byte(`{"version":1,"runs":`), 1)
	refused["a second document"] = append(slices.Clone(valid), `{}`...)
	return refused
}

func TestAHandoffTheContractDoesNotAdmitIsRefused(t *testing.T) {
	if _, err := ParseHandoff(handoffDocument(t, nil)); err != nil {
		t.Fatalf("a whole hand-off is refused: %v", err)
	}
	for name, data := range refusedHandoffs(t) {
		if _, err := ParseHandoff(data); err == nil || strings.Contains(err.Error(), exampleToken) {
			t.Errorf("%s: %v", name, err)
		}
	}
}

// handed is a host that declares examplePull beside HQ's own grant, whose
// pass leaves what leave writes in its out directory; what root is left with
// is the token placed, the hand-off spooled and what it said.
func handed(t *testing.T, leave func(out string)) (l *launch, placed, spooled, said string) {
	t.Helper()
	l = newLaunch(t)
	pull := relocated(examplePull, l.f.root)
	l.controller.Grants = append(l.controller.Grants, pull)
	var stderr bytes.Buffer
	l.controller.Stderr = &stderr
	l.container = func(out string) {
		leave(out)
		t.Cleanup(func() {
			if exists(out) {
				t.Error("what the pass handed off was left")
			}
		})
	}

	l.run(t, Apply)

	planned, _ := l.controller.grantFor(dependencyHandoff)
	return l, text(pull.Path), text(filepath.Join(planned.Path, SpoolName)), stderr.String()
}

// Each grant's hand-off goes where root's declaration says and nowhere else:
// a planned one spooled as it came, a placed one its token alone, replacing
// what was there whole, each in a file root alone reads. A pass is told what
// to mint and never where it goes. The first token placed rings the automation
// worker, which may be waiting for it, and one that replaces it does not.
func TestEachHandoffGoesWhereItsGrantSays(t *testing.T) {
	l, placed, spooled, said := handed(t, func(string) {})
	if placed != "" || spooled != "" || said != "" {
		t.Errorf("a pass that hands off nothing placed %q, spooled %q and said %q", placed, spooled, said)
	}
	told, err := lentHeld[GrantRequest](t, l, HeldGrants)
	if want := []GrantRequest{{Name: examplePull.Name, Repositories: examplePull.Repositories, Permissions: examplePull.Permissions}}; err != nil || !reflect.DeepEqual(told, want) {
		t.Errorf("the pass is told of %+v (%v)", told, err)
	}
	if document := l.box().files[heldPath(heldTarget, HeldGrants)]; strings.Contains(document, "/run/") {
		t.Errorf("the pass is told where a token goes: %s", document)
	}

	document := string(handoffDocument(t, nil))
	l, placed, spooled, said = handed(t, func(out string) {
		put(t, filepath.Join(out, dependencyHandoff), document)
		put(t, filepath.Join(out, examplePull.HandoffName()), document)
	})
	if handoff, err := ParseHandoff([]byte(spooled)); placed != exampleToken || err != nil || handoff.Runs[0].Token != secret.New(exampleToken) || said != "" {
		t.Errorf("placed %q, spooled %q (%v) and said %q", placed, spooled, err, said)
	}
	for _, grant := range l.controller.Grants {
		path, mode, of := grant.Path, os.FileMode(0o400), filepath.Dir(grant.Path)
		if grant.Planned {
			path, mode, of = filepath.Join(grant.Path, SpoolName), 0o600, grant.Path
		}
		file, _ := os.Lstat(path)
		dir, _ := os.Lstat(of)
		if entries, _ := os.ReadDir(of); file.Mode() != mode || dir.Mode() != os.ModeDir|0o700 || len(entries) != 1 {
			t.Errorf("%s is %v in %v, which holds %v", path, file.Mode(), dir.Mode(), entries)
		}
	}
	if !exists(l.controller.WorkerBell) {
		t.Error("the first token placed did not ring the automation worker")
	}
	if err := os.Remove(l.controller.WorkerBell); err != nil {
		t.Fatal(err)
	}
	l.run(t, Apply)
	if exists(l.controller.WorkerBell) {
		t.Error("a token that replaced another rang the automation worker")
	}
	// A token is minted again halfway through its life, and never by the
	// host for a grant HQ's plan times.
	now, pull := time.Now(), relocated(examplePull, l.f.root)
	if pull.Due(now) || !pull.Due(now.Add(TokenRefresh)) || !examplePull.Due(now) || DependencyUpdates.Due(now) {
		t.Error("a grant's token is due at the wrong time")
	}
}

// The out directory is the pass's to write, so what is there is dropped, its
// refusal one line that names no token, unless it is a file of its own, no
// longer than a hand-off, that parses and that a grant of this host admits.
func TestAHandoffNoGrantAdmitsIsDropped(t *testing.T) {
	valid := string(handoffDocument(t, nil))
	until := func(from time.Duration) string {
		return string(handoffDocument(t, func(run, _ map[string]any) { run["expires_at"] = time.Now().Add(from).UTC().Format(time.RFC3339) }))
	}
	left := func(name, body string) func(t *testing.T, out string) {
		return func(t *testing.T, out string) { put(t, filepath.Join(out, name), body) }
	}
	for name, leave := range map[string]func(t *testing.T, out string){
		"a link to a file it may not read": func(t *testing.T, out string) {
			if err := os.Symlink(filepath.Join(filepath.Dir(out), "connections.json"), filepath.Join(out, dependencyHandoff)); err != nil {
				t.Fatal(err)
			}
		},
		"a second name of another file": func(t *testing.T, out string) {
			put(t, filepath.Join(out, "other.json"), valid)
			if err := os.Link(filepath.Join(out, "other.json"), filepath.Join(out, dependencyHandoff)); err != nil {
				t.Fatal(err)
			}
		},
		"a pipe nothing writes to": func(t *testing.T, out string) {
			if err := syscall.Mkfifo(filepath.Join(out, dependencyHandoff), 0o600); err != nil {
				t.Fatal(err)
			}
		},
		"a grant whose directory is a link": func(t *testing.T, out string) {
			dir := filepath.Dir(relocated(examplePull, filepath.Join(out, "..", "..", "..")).Path)
			if err := errors.Join(os.MkdirAll(filepath.Dir(dir), 0o700), os.Symlink(t.TempDir(), dir)); err != nil {
				t.Fatal(err)
			}
			put(t, filepath.Join(out, examplePull.HandoffName()), valid)
		},
		"a directory":                          left(filepath.Join(dependencyHandoff, "inside"), ""),
		"more than a hand-off can be":          left(dependencyHandoff, valid+strings.Repeat(" ", handoffLimit)),
		"one the contract does not admit":      left(dependencyHandoff, string(refusedHandoffs(t)["a token that ends a line"])),
		"an expired token":                     left(dependencyHandoff, until(-time.Minute)),
		"a token that outlives an hour":        left(dependencyHandoff, until(3*time.Hour)),
		"a grant this host does not declare":   left("example-other.json", valid),
		"a path the pass names":                left("github_token", exampleToken),
		"repositories the grant does not name": left(examplePull.HandoffName(), string(handoffDocument(t, func(run, _ map[string]any) { run["repositories"] = []string{"example/app"} }))),
		"a second token": left(examplePull.HandoffName(), string(handoffDocument(t, func(run, top map[string]any) {
			other := map[string]any{"owner": "example-org", "repositories": []string{"example-org/app"}, "token": exampleToken, "expires_at": run["expires_at"]}
			top["runs"] = []any{run, other}
		}))),
	} {
		t.Run(name, func(t *testing.T) {
			_, placed, spooled, said := handed(t, func(out string) { leave(t, out) })

			if placed != "" || spooled != "" {
				t.Errorf("placed %q and spooled %q", placed, spooled)
			}
			if !strings.Contains(said, "refused") || strings.Contains(said, exampleToken) {
				t.Errorf("said %q", said)
			}
		})
	}
	// Once read, a token is struck from the log, its hand-off refused or not.
	const token = exampleToken + "-refused"
	_, err := ParseHandoff(handoffDocument(t, func(run, _ map[string]any) { run["owner"], run["token"] = "not an owner", token }))
	if said := mask.Text(token); err == nil || said != mask.Redacted {
		t.Errorf("the token of a hand-off refused with %v is logged as %q", err, said)
	}
}

// A handoff is untrusted input from the controller's out directory. What
// parses holds every rule of the contract, and survives the re-encoding
// root spools it in, unchanged; what is refused is one line of root's log,
// which holds no token since a token is a secret.Value from the moment it is
// read.
func FuzzParseHandoff(f *testing.F) {
	f.Add(handoffDocument(f, nil))
	f.Add(handoffDocument(f, func(run, _ map[string]any) { run["expires_at"] = "2030-01-01T00:00:00+05:30" }))
	for _, data := range refusedHandoffs(f) {
		f.Add(data)
	}
	f.Fuzz(func(t *testing.T, data []byte) {
		handoff, err := ParseHandoff(data)
		if err != nil {
			if strings.ContainsAny(err.Error(), "\r\n") {
				t.Fatalf("the refusal is more than one line: %q", err)
			}
			return
		}
		if handoff.Version != handoffV1 || len(handoff.Runs) == 0 {
			t.Fatalf("parsed %+v", handoff)
		}
		owners := map[string]bool{}
		for _, run := range handoff.Runs {
			if !githubOwner.MatchString(run.Owner) || len(run.Owner) > ownerLimit || owners[strings.ToLower(run.Owner)] {
				t.Fatalf("parsed the owner %q", run.Owner)
			}
			owners[strings.ToLower(run.Owner)] = true
			if !run.Token.Holds(tokenShape.MatchString) {
				t.Fatal("parsed a token that is not one printable line")
			}
			if len(run.Repositories) == 0 || len(slices.Compact(slices.Sorted(slices.Values(run.Repositories)))) != len(run.Repositories) {
				t.Fatalf("parsed the repositories %q", run.Repositories)
			}
			for _, repository := range run.Repositories {
				name, under := strings.CutPrefix(repository, run.Owner+"/")
				if !under || !githubName.MatchString(name) || name == "." || name == ".." {
					t.Fatalf("parsed %q under %q", repository, run.Owner)
				}
			}
		}
		spooled, err := json.Marshal(handoff)
		if err != nil {
			t.Fatalf("parsed a handoff root cannot spool: %v", err)
		}
		again, err := ParseHandoff(spooled)
		if err != nil {
			t.Fatalf("spooled a handoff the run refuses: %v", err)
		}
		if respooled, _ := json.Marshal(again); !bytes.Equal(respooled, spooled) {
			t.Fatalf("spooling changed the handoff: %s, then %s", spooled, respooled)
		}
	})
}

// A hand-off is the pass's, and the grant it is checked against is the
// host's configuration. A placed grant admits exactly one token for exactly
// its repositories, case aside; a planned one admits whatever parses, since
// HQ's plan scoped it.
func FuzzAdmits(f *testing.F) {
	of := func(repositories ...string) []byte {
		return handoffDocument(f, func(run, _ map[string]any) { run["repositories"] = repositories })
	}
	f.Add(of("example/notes"), "example/notes")
	f.Add(of("example/notes", "example/app"), "example/app,example/notes")
	f.Add(of("example/alpha", "example/zed"), "example/Zed,example/alpha")
	f.Add(of("example/alpha", "example/zeds"), "example/Zed,example/alpha")
	f.Add(of("example/notes", "example/app"), "example/notes")
	f.Add(handoffDocument(f, func(run, top map[string]any) {
		other := map[string]any{"owner": "example-org", "repositories": []string{"example-org/notes"}, "token": exampleToken, "expires_at": run["expires_at"]}
		top["runs"] = []any{run, other}
	}), "example/app,example/site")
	f.Fuzz(func(t *testing.T, data []byte, repositories string) {
		handoff, err := ParseHandoff(data)
		if err != nil {
			return
		}
		if err := DependencyUpdates.admits(handoff); err != nil {
			t.Fatalf("a planned grant refused a parsed hand-off: %v", err)
		}
		grant := Grant{Name: "example-pull", Repositories: strings.Split(repositories, ",")}
		if checkRepositories(grant.Repositories) != nil {
			return
		}
		err = grant.admits(handoff)
		if err != nil && strings.ContainsAny(err.Error(), "\r\n") {
			t.Fatalf("the refusal is more than one line: %q", err)
		}
		// GitHub's names ignore case.
		same := len(handoff.Runs) == 1 && len(handoff.Runs[0].Repositories) == len(grant.Repositories)
		for _, want := range grant.Repositories {
			count := func(names []string) (named int) {
				for _, name := range names {
					if strings.EqualFold(name, want) {
						named++
					}
				}
				return named
			}
			same = same && count(handoff.Runs[0].Repositories) == count(grant.Repositories)
		}
		if (err == nil) != same {
			t.Fatalf("admitted %v (%v) for %d run(s), the first for %q, a grant for %q", err == nil, err, len(handoff.Runs), handoff.Runs[0].Repositories, grant.Repositories)
		}
	})
}
