package providers

import (
	"strings"
	"testing"
)

const composeBefore = `# The proxy, and the app behind it.
name: example
services:
  proxy:
    image: example/proxy:1.2 # pinned by Renovate
    network_mode: host
    cap_add:
    - NET_BIND_SERVICE

  # The app itself.
  app:
    image: example/app:2.0
    user: "0:0"
volumes:
  data: {}
`

func TestComposeEditChangesOnlyTheLinesItNames(t *testing.T) {
	edited, err := composeEdit([]byte(composeBefore), "proxy", "user: \"1000:1000\"\nports:\n  - \"127.0.0.1:4180:4180\"\n", []string{"network_mode"})
	if err != nil {
		t.Fatal(err)
	}
	want := `# The proxy, and the app behind it.
name: example
services:
  proxy:
    image: example/proxy:1.2 # pinned by Renovate
    cap_add:
    - NET_BIND_SERVICE
    ports:
      - "127.0.0.1:4180:4180"
    user: "1000:1000"

  # The app itself.
  app:
    image: example/app:2.0
    user: "0:0"
volumes:
  data: {}
`
	if string(edited) != want {
		t.Fatalf("edited\n%s", edited)
	}
	replaced, err := composeEdit([]byte(composeBefore), "app", "user: \"1000:1000\"", nil)
	if err != nil {
		t.Fatal(err)
	}
	if string(replaced) != composeBefore[:len(composeBefore)-len("    user: \"0:0\"\nvolumes:\n  data: {}\n")]+"    user: \"1000:1000\"\nvolumes:\n  data: {}\n" {
		t.Errorf("a key it sets replaces the service's own, in its place:\n%s", replaced)
	}
}

func TestComposeEditRefusesWhatItCannotSay(t *testing.T) {
	for name, test := range map[string]struct {
		file, set, remove, want string
	}{
		"a service written as a flow mapping":       {"services:\n  app: {image: example/app}\n", "user: \"1\"", "", errNoService.Error()},
		"a service with a key that is not a string": {"services:\n  app:\n    image: example/app\n    1: x\n", "user: \"1\"", "", errNoService.Error()},
		"an edit the file already holds":            {composeBefore, "user: \"0:0\"", "", errUnchanged.Error()},
		"a key it removes the service lacks":        {composeBefore, "", "network_mode", errUnchanged.Error()},
		"a key both set and removed":                {composeBefore, "user: \"1\"", "user", "both set and removed"},
	} {
		if _, err := composeEdit([]byte(test.file), "app", test.set, []string{test.remove}); err == nil || !strings.Contains(err.Error(), test.want) {
			t.Errorf("%s: %v, want %s", name, err, test.want)
		}
	}
}
