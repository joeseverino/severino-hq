package hostcore

import (
	"io/fs"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
)

// A path under /proc or /sys named anywhere but beside DryRun is one no dry
// run is known to open, so a unit whose sandbox hides it would fail only once
// its release is live.
func TestAKernelPathIsNamedOnlyWhereTheDryRunsReadIt(t *testing.T) {
	kernel := regexp.MustCompile("[\"`]/(proc|sys)[/\"`].*")
	err := filepath.WalkDir(filepath.Join("..", ".."), func(path string, entry fs.DirEntry, err error) error {
		if err != nil || entry.IsDir() || !strings.HasSuffix(path, ".go") || strings.HasSuffix(path, "_test.go") || entry.Name() == "dryrun.go" {
			return err
		}
		source, err := os.ReadFile(path)
		if found := kernel.Find(source); found != nil {
			t.Errorf("%s names %s: name it in hostcore/dryrun.go, and open it in the dry run of each program that reads it", path, found)
		}
		return err
	})
	if err != nil {
		t.Fatal(err)
	}
}
