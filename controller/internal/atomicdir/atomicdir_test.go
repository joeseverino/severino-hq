package atomicdir

import (
	"errors"
	"os"
	"path/filepath"
	"testing"
)

func TestADirectoryIsReplacedWholeOrLeftAsItWas(t *testing.T) {
	for way, exchange := range map[string]func(a, b string) error{
		"in one step": exchange, "by renames": func(string, string) error { return errors.ErrUnsupported },
	} {
		root := t.TempDir()
		staged, dir := filepath.Join(root, "staged"), filepath.Join(root, "dir")
		for _, held := range []string{"", "old"} {
			err := errors.Join(os.Mkdir(staged, 0o700), os.WriteFile(filepath.Join(staged, "is"), []byte("old"+held), 0o600), replace(exchange, staged, dir))
			is, _ := os.ReadFile(filepath.Join(dir, "is"))
			was, _ := os.ReadFile(filepath.Join(staged, "is"))
			if err != nil || string(is) != "old"+held || string(was) != held {
				t.Errorf("%s: %v: the directory holds %q and %q was left to remove", way, err, is, was)
			}
		}
		// No directory goes inside itself, so the rename after dir's fails.
		err := replace(exchange, root, dir)
		if is, _ := os.ReadFile(filepath.Join(dir, "is")); err == nil || string(is) != "oldold" {
			t.Errorf("%s: %v: a failed replacement left %q", way, err, is)
		}
	}
}
