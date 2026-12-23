package main

import (
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

// rootPrograms are the binaries root runs on a host with the least code
// behind them, each with every module outside the standard library it may
// link. A module joins a list only when the program calls into it, since
// each one is attack surface running as root.
var rootPrograms = map[string][]string{
	"github.com/joeseverino/severino-hq/controller/cmd/hq-secrets": {
		"github.com/joeseverino/severino-hq",
		// secrets/project derives the SSH public keys it installs.
		"golang.org/x/crypto",
	},
	"github.com/joeseverino/severino-hq/controller/cmd/hq-edge": {
		"github.com/joeseverino/severino-hq",
		// born reads when the restart flag was made with statx, which syscall lacks.
		"golang.org/x/sys",
	},
}

func TestARootProgramLinksOnlyTheModulesItUses(t *testing.T) {
	t.Parallel()
	for program, allowed := range rootPrograms {
		t.Run(program[strings.LastIndex(program, "/")+1:], func(t *testing.T) {
			t.Parallel()
			list := exec.CommandContext(t.Context(), "go", "list", "-deps", "-f", "{{with .Module}}{{.Path}}\t{{if .Main}}{{$.Dir}}{{end}}{{end}}", program)
			// A root program runs on a Linux host, so its Linux build is the one judged.
			list.Env = append(os.Environ(), "GOOS=linux")
			out, err := list.Output()
			if err != nil {
				t.Fatalf("go list %s: %v", program, err)
			}
			var modules []string
			for line := range strings.Lines(string(out)) {
				module, dir, _ := strings.Cut(strings.TrimSuffix(line, "\n"), "\t")
				if module != "" {
					modules = append(modules, module)
				}
				if dir == "" {
					continue
				}
				// The Connect client without the privileged-port rule is a test's,
				// and the compiler keeps every other way to one internal.
				if name := filepath.Base(dir); name == "testclient" || strings.HasSuffix(name, "test") {
					t.Errorf("%s links %s, a package for tests", program, name)
				}
				// Go's test cache rechecks what this process opens, never what go list read for it.
				if _, err := os.ReadDir(dir); err != nil {
					t.Fatal(err)
				}
			}
			slices.Sort(modules)
			for _, module := range slices.Compact(modules) {
				if !slices.Contains(allowed, module) {
					t.Errorf("%s links %s, a module not on its list", program, module)
				}
			}
		})
	}
}
