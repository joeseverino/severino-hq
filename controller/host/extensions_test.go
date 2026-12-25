package host

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

// lockOf is a lock carrying ids, as a composition writes one.
func lockOf(ids ...string) string {
	plugins := []map[string]string{}
	for _, id := range ids {
		plugins = append(plugins, map[string]string{"plugin": id})
	}
	data, _ := json.Marshal(map[string]any{"schema_version": 1, "host": "severino-hq", "plugins": plugins})
	return string(data)
}

// extensionDeploy deploys next over a running release carrying runs, with
// next carrying carries and declaring retired (nil: ships no declaration).
func extensionDeploy(t *testing.T, runs, carries, retired []string) (*fakeHost, error) {
	t.Helper()
	f := released(t)
	nextFiles := map[string]string{ExtensionLock: lockOf(carries...)}
	if retired != nil {
		data, _ := json.Marshal(retired)
		nextFiles[RetiredExtension] = string(data)
	}
	f.files = map[string]map[string]string{
		running: {ExtensionLock: lockOf(runs...)},
		next:    nextFiles,
	}
	return f, newDeployer(f).Deploy(context.Background(), next, "", nil)
}

// A release that drops an extension the running one carries deploys only where
// its composition retired that extension. The public log says how many are
// dropped, and the private one which.
func TestNoExtensionIsDroppedUndeclared(t *testing.T) {
	alpha, beta, both := []string{"example.alpha"}, []string{"example.beta"}, []string{"example.alpha", "example.beta"}
	for name, c := range map[string]struct {
		runs, carries, retired []string
		drops                  int
	}{
		"the same set":                 {both, both, nil, 0},
		"a superset":                   {both, append([]string{"example.gamma"}, both...), nil, 0},
		"none for none":                {nil, nil, nil, 0},
		"no declaration":               {both, alpha, nil, 1},
		"an empty declaration":         {both, alpha, []string{}, 1},
		"a declaration naming another": {both, alpha, []string{"example.gamma"}, 1},
		"a declaration naming it":      {both, alpha, beta, 0},
		"every one, undeclared":        {beta, nil, nil, 1},
		"every one, declared":          {beta, nil, beta, 0},
		"two, one of them declared":    {append([]string{"example.gamma"}, both...), alpha, []string{"example.gamma"}, 1},
	} {
		t.Run(name, func(t *testing.T) {
			f, err := extensionDeploy(t, c.runs, c.carries, c.retired)

			if c.drops == 0 {
				if err != nil || f.handed == nil {
					t.Fatalf("refused: %v\n%s", err, f.out.String())
				}
				return
			}
			if err == nil || !strings.Contains(err.Error(), "drops 1 extension(s)") || f.handed != nil {
				t.Fatalf("handed over %v: %v", f.handed, err)
			}
			if strings.Contains(err.Error()+f.out.String(), "example.beta") {
				t.Error("the dropped extension was named in the public log")
			}
			if kept := text(filepath.Join(f.machine.LogDir, "extensions.log")); !strings.Contains(kept, "example.beta") || strings.Contains(kept, "example.alpha") {
				t.Errorf("the private log is %q", kept)
			}
		})
	}
}

// What the running release carries is known before a new image is pulled, or
// the deploy is refused; a first release has nothing to keep.
func TestADeployKnowsWhatItWouldDrop(t *testing.T) {
	for name, c := range map[string]struct {
		arrange func(f *fakeHost)
		deploys bool
	}{
		"the first release":        {func(f *fakeHost) { _ = os.Remove(f.machine.ReleasePath()) }, true},
		"a lock it cannot read":    {func(f *fakeHost) { f.files[next] = map[string]string{ExtensionLock: `{"plugins": "not a list"}`} }, false},
		"a running image not held": {func(f *fakeHost) { f.fail = []string{opensCall(running)} }, false},
	} {
		t.Run(name, func(t *testing.T) {
			f := released(t)
			f.files = map[string]map[string]string{running: {ExtensionLock: lockOf("example.alpha")}, next: {ExtensionLock: lockOf("example.alpha")}}
			c.arrange(f)

			err := newDeployer(f).Deploy(context.Background(), next, "", nil)

			if c.deploys != (err == nil && f.handed != nil) {
				t.Fatalf("handed over %v: %v", f.handed, err)
			}
			if f.fail != nil && (!f.called("docker pull "+running) || f.called("docker pull "+next)) {
				t.Errorf("the running image alone was not pulled by its digest:\n%s", strings.Join(f.Lines(), "\n"))
			}
		})
	}
}

func TestTheLockAndTheDeclarationAreReadStrictly(t *testing.T) {
	for _, bad := range []string{`{}`, `{"plugins": null}`, `{"plugins": [{"plugin": ""}]}`, `not json`,
		`{"PLUGINS": [{"plugin": "example.alpha"}]}`,
		`{"plugins": [], "plugins": [{"plugin": "example.alpha"}]}`,
	} {
		if _, err := lockedIDs([]byte(bad)); err == nil {
			t.Errorf("read %s as a lock", bad)
		}
	}
	// The runtime reads the keys as spelled, so another spelling names nothing.
	for _, lock := range []string{lockOf("example.beta", "example.alpha"),
		`{"plugins": [{"plugin": "example.alpha"}, {"plugin": "example.beta"}], "Plugins": [{"plugin": "example.gamma"}]}`,
		`{"plugins": [{"plugin": "example.alpha", "Plugin": "example.gamma"}, {"plugin": "example.beta"}]}`,
	} {
		if ids, err := lockedIDs([]byte(lock)); err != nil || strings.Join(ids, ",") != "example.alpha,example.beta" {
			t.Errorf("read %s as %v %v", lock, ids, err)
		}
	}
	for _, bad := range []string{`null`, `{}`, `[""]`, `[1]`} {
		if _, err := retiredIDs([]byte(bad)); err == nil {
			t.Errorf("read %s as a declaration", bad)
		}
	}
}

// The lock and the retired list are copied out of the image a deploy is
// given, written by the composition that built it. What reads holds the ids
// the runtime reads from the same bytes (the keys as spelled), each once and
// sorted; what is refused is one line.
func FuzzLockedIDs(f *testing.F) {
	f.Add([]byte(lockOf("example.beta", "example.alpha")))
	f.Add([]byte(lockOf()))
	f.Add([]byte(`{"plugins": [{"plugin": "example.alpha"}, {"plugin": "example.alpha"}]}`))
	f.Add([]byte(`{"plugins": [{"plugin": "example.alpha"}], "Plugins": [{"plugin": "example.beta"}]}`))
	f.Add([]byte(`{"plugins": [{"plugin": "example.alpha"}], "plugins": [{"plugin": "example.beta"}]}`))
	f.Add([]byte(`{"plugins": [null, {"plugin": 1}]}`))
	f.Fuzz(func(t *testing.T, data []byte) {
		ids, err := lockedIDs(data)
		if err != nil {
			if strings.ContainsAny(err.Error(), "\r\n") {
				t.Fatalf("the refusal is more than one line: %q", err)
			}
			return
		}
		var lock map[string]any
		if json.Unmarshal(data, &lock) != nil {
			t.Fatalf("read %v from what is not a JSON object", ids)
		}
		entries, _ := lock["plugins"].([]any)
		var want []string
		for _, entry := range entries {
			plugin, _ := entry.(map[string]any)["plugin"].(string)
			want = append(want, plugin)
		}
		heldToTheRuntime(t, ids, want)
	})
}

func FuzzRetiredIDs(f *testing.F) {
	f.Add([]byte(`["example.beta", "example.alpha"]`))
	f.Add([]byte(`[]`))
	f.Add([]byte(`["example.alpha", "example.alpha"]`))
	f.Add([]byte(`["example.alpha"] []`))
	f.Fuzz(func(t *testing.T, data []byte) {
		ids, err := retiredIDs(data)
		if err != nil {
			if strings.ContainsAny(err.Error(), "\r\n") {
				t.Fatalf("the refusal is more than one line: %q", err)
			}
			return
		}
		var want []string
		if json.Unmarshal(data, &want) != nil {
			t.Fatalf("read %v from what is not a list of strings", ids)
		}
		heldToTheRuntime(t, ids, want)
	})
}

// heldToTheRuntime fails unless ids are want, each once, sorted, none empty.
func heldToTheRuntime(t *testing.T, ids, want []string) {
	t.Helper()
	sorted := slices.Compact(slices.Sorted(slices.Values(want)))
	if !slices.Equal(ids, sorted) || slices.Contains(ids, "") {
		t.Fatalf("read %q, where the runtime reads %q", ids, want)
	}
}
