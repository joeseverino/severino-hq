package host

import (
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"testing"

	"github.com/joeseverino/severino-hq/controller/host/hosttest"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// The files that held a key before the TPM are where HQ keeps them: the
// web's where settings.py puts it, beside the database on the data volume,
// and each of the controller's seeds in its certificate state; a host
// without them has none to retire.
func TestTheFormerKeysAreWhereHQKeptThem(t *testing.T) {
	settings, err := os.ReadFile(filepath.Join("..", "..", "hq", "config", "settings.py"))
	if err != nil {
		t.Fatal(err)
	}
	if !regexp.MustCompile(`(?m)^OIDC_RP_CLIENT_KEY_PATH = Path\(_DATABASE_PATH\)\.parent / "` + regexp.QuoteMeta(SignInKeyFile) + `"$`).Match(settings) {
		t.Fatalf("hq/config/settings.py keeps the sign-in key elsewhere than %s beside the database", SignInKeyFile)
	}

	data, acme := t.TempDir(), t.TempDir()
	programs := &hosttest.Programs{Answer: func(c hosttest.Call) error {
		if !c.Is("docker volume inspect ") || c.Args[len(c.Args)-1] != volumeAt("/data").Name {
			t.Errorf("ran %s", c.Line)
		}
		return c.Says(data + "\n")
	}}
	machine := &Machine{Command: programs.Command}
	for _, caller := range SignCallers {
		if former, err := machine.FormerKeys(t.Context(), caller, acme); err != nil || len(former) != 0 {
			t.Errorf("a host with no %s key file retires %v (%v)", caller, former, err)
		}
	}

	web := filepath.Join(data, SignInKeyFile)
	seeds := []string{runtime.PocketIDKeyFile(acme, "https://id.example.com", "a"), runtime.PocketIDKeyFile(acme, "https://id.example.com", "b")}
	for _, path := range append([]string{web}, seeds...) {
		put(t, path, "key")
	}
	if former, err := machine.FormerKeys(t.Context(), SignWeb, acme); err != nil || !slices.Equal(former, []string{web}) {
		t.Errorf("the web's former key is %v (%v)", former, err)
	}
	former, err := machine.FormerKeys(t.Context(), SignController, acme)
	slices.Sort(seeds)
	if err != nil || !slices.Equal(former, seeds) {
		t.Errorf("the controller's former keys are %v (%v), not %v", former, err, seeds)
	}
}
