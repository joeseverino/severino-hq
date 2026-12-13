package providers

import (
	"errors"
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
	for _, test := range []struct {
		name, file, service, set string
		remove                   []string
		want                     error
	}{
		{"a service the file does not declare", composeBefore, "worker", "user: \"1000:1000\"", nil, errNoService},
		{"a service written as a flow mapping", "services:\n  app: {image: example/app}\n", "app", "user: \"1\"", nil, errNoService},
		{"a service with a key that is not a string", "services:\n  app:\n    image: example/app\n    1: x\n", "app", "user: \"1\"", nil, errNoService},
		{"an edit the file already holds", composeBefore, "app", "user: \"0:0\"", nil, errUnchanged},
		{"a key it removes the service lacks", composeBefore, "app", "", []string{"network_mode"}, errUnchanged},
	} {
		t.Run(test.name, func(t *testing.T) {
			if _, err := composeEdit([]byte(test.file), test.service, test.set, test.remove); !errors.Is(err, test.want) {
				t.Errorf("err %v, want %v", err, test.want)
			}
		})
	}
	if _, err := composeEdit([]byte(composeBefore), "app", "user: \"1\"", []string{"user"}); err == nil {
		t.Error("a key both set and removed is refused")
	}
}
