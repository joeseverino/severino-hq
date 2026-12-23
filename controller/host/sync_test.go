package host

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestTheTreeIsTheImagesSealed(t *testing.T) {
	f := newFakeHost(t)
	put(t, filepath.Join(f.machine.Lib, "previous-release"), "")

	if err := f.machine.Sync(context.Background(), next); err != nil {
		t.Fatal(err)
	}

	if _, err := os.Stat(filepath.Join(f.machine.Lib, "previous-release")); err == nil {
		t.Error("the previous tree's file survived the sync")
	}
	for path, mode := range map[string]os.FileMode{
		"deploy/bin/hq-host":        0o755,
		"hq/config/controller.json": 0o644,
		"deploy/systemd":            0o755,
	} {
		info, err := os.Stat(filepath.Join(f.machine.Lib, path))
		if err != nil || info.Mode().Perm() != mode {
			t.Errorf("%s: %v %v, want %v", path, info.Mode().Perm(), err, mode)
		}
	}
	source, _ := os.ReadFile(filepath.Join(f.machine.Lib, ".source"))
	if string(source) != "image "+imageID+"\n" {
		t.Errorf("provenance %q", source)
	}
	if entries, _ := filepath.Glob(filepath.Join(filepath.Dir(f.machine.Lib), ".severino-hq-sync.*")); len(entries) != 0 {
		t.Errorf("staging left behind: %v", entries)
	}
}

// A tree that could lead root outside itself, or whose units name what it
// lacks, is refused with the live tree as it was, and an image that is not on
// the host is never opened.
func TestATreeRootCouldNotTrustIsRefused(t *testing.T) {
	unit := func(program string) func(*testing.T, *fakeHost) string {
		return func(t *testing.T, f *fakeHost) string {
			// Beside the tree being staged, in the tree it replaces.
			put(t, filepath.Join(f.machine.Lib, "outside"), "")
			named := strings.Replace(Lib+program, "<lib>", filepath.Base(f.machine.Lib), 1)
			put(t, filepath.Join(f.image, "deploy", "systemd", "severino-hq-example.service"), "[Service]\nExecStart="+named+"\n")
			return strings.TrimPrefix(named, Lib+"/deploy/")
		}
	}
	for name, change := range map[string]func(*testing.T, *fakeHost) (says string){
		"a link": func(t *testing.T, f *fakeHost) string {
			if err := os.Symlink("/etc/shadow", filepath.Join(f.image, "deploy", "bin", "planted")); err != nil {
				t.Fatal(err)
			}
			return "holds a link"
		},
		"a unit naming what it lacks":     unit("/deploy/bin/absent"),
		"a unit naming a path outside it": unit("/../<lib>/outside"),
		"an image that is not here": func(_ *testing.T, f *fakeHost) string {
			f.fail = []string{"docker image inspect"}
			return ""
		},
	} {
		t.Run(name, func(t *testing.T) {
			f := newFakeHost(t)
			says := change(t, f)
			live := filepath.Join(f.machine.Lib, "live")
			put(t, live, "")

			if err := f.machine.Sync(context.Background(), next); err == nil || !strings.Contains(err.Error(), says) {
				t.Fatalf("got %v, which does not name %s", err, says)
			}
			if !exists(live) {
				t.Error("the refused tree was swapped in")
			}
			if len(f.fail) > 0 && f.called("docker create") {
				t.Error("an image was opened after it was not found")
			}
		})
	}
}

// opensCall is the call that opens image, as fakeHost records it.
func opensCall(image string) string {
	return "docker " + strings.Join(opened(image).arguments(), " ")
}
