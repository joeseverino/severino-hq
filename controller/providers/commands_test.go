package providers

import "testing"

// A command given no input reads the null device, never an empty pipe: a
// tool that reads a piped stdin as its request (`op item edit` reads a JSON
// item template) refuses an empty one.
func TestACommandWithNoInputReadsTheNullDevice(t *testing.T) {
	_, stderr, exit, err := execProcess(t.Context(), []string{"/bin/sh", "-c", `[ ! -p /dev/stdin ] || { echo "stdin is a pipe" >&2; exit 1; }`}, nil, nil)
	if err != nil || exit != 0 {
		t.Fatalf("exit %d, %v: %s", exit, err, stderr)
	}
}

// A command given input reads it.
func TestACommandWithInputReadsIt(t *testing.T) {
	stdout, stderr, exit, err := execProcess(t.Context(), []string{"/bin/cat"}, []byte("input"), nil)
	if err != nil || exit != 0 || string(stdout) != "input" {
		t.Fatalf("exit %d, %v, read %q: %s", exit, err, stdout, stderr)
	}
}
