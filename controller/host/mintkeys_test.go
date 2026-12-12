package host

import (
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
)

// listed is a file naming each secret, as deploy/workerd/keys does.
func listed(t *testing.T, names ...string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "keys")
	if err := os.WriteFile(path, []byte(strings.Join(names, "\n")+"\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	return path
}

func TestEachKeyIsMintedOnceAndKept(t *testing.T) {
	dir := t.TempDir()
	if err := MintKeys(dir, listed(t, "EXAMPLE_SECRET", "SOCKET_TOKEN")); err != nil {
		t.Fatal(err)
	}
	first, err := os.ReadFile(filepath.Join(dir, "EXAMPLE_SECRET"))
	if err != nil {
		t.Fatal(err)
	}
	// The Worker embeds the file whole, so it is the key and nothing else.
	if !regexp.MustCompile(`^[0-9a-f]{64}$`).Match(first) {
		t.Fatalf("the key is %q", first)
	}
	other, _ := os.ReadFile(filepath.Join(dir, "SOCKET_TOKEN"))
	if string(other) == string(first) {
		t.Fatal("two secrets share a key")
	}

	if err := MintKeys(dir, listed(t, "EXAMPLE_SECRET")); err != nil {
		t.Fatal(err)
	}
	if again, _ := os.ReadFile(filepath.Join(dir, "EXAMPLE_SECRET")); string(again) != string(first) {
		t.Fatal("a key a sender holds was replaced")
	}
	entries, _ := os.ReadDir(dir)
	if len(entries) != 2 {
		t.Fatalf("the directory holds %d files", len(entries))
	}
}

func TestANameThatIsNoSecretsIsRefused(t *testing.T) {
	dir := t.TempDir()
	for _, name := range []string{"../escape", "lower"} {
		if MintKeys(dir, listed(t, name)) == nil {
			t.Errorf("%q was minted", name)
		}
	}
}
