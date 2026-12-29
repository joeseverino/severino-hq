package providers

import (
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/runtime"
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
    mem_limit: 64m
    user: "0:0"
volumes:
  data: {}
`

func TestComposeEditChangesOnlyTheLinesItNames(t *testing.T) {
	edited, err := composeEdit([]byte(composeBefore), "proxy", "user: \"1000:1000\"\nports:\n  - \"127.0.0.1:4180:4180\"\n", []runtime.GitHubProposalSpecRemove{"network_mode"}, nil)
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
    mem_limit: 64m
    user: "0:0"
volumes:
  data: {}
`
	if string(edited) != want {
		t.Fatalf("edited\n%s", edited)
	}
	replaced, err := composeEdit([]byte(composeBefore), "app", "user: \"1000:1000\"", nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	if string(replaced) != composeBefore[:len(composeBefore)-len("    user: \"0:0\"\nvolumes:\n  data: {}\n")]+"    user: \"1000:1000\"\nvolumes:\n  data: {}\n" {
		t.Errorf("a key it sets replaces the service's own, in its place:\n%s", replaced)
	}
}

func TestComposeEditRefusesWhatItCannotSay(t *testing.T) {
	for name, test := range map[string]struct {
		file, set string
		remove    []runtime.GitHubProposalSpecRemove
		want      string
	}{
		"a service written as a flow mapping":       {"services:\n  app: {image: example/app}\n", "user: \"1:1\"", nil, errNoService.Error()},
		"a service with a key that is not a string": {"services:\n  app:\n    image: example/app\n    1: x\n", "user: \"1:1\"", nil, errNoService.Error()},
		"an edit the file already holds":            {composeBefore, "mem_limit: 64m", nil, errUnchanged.Error()},
		"a key it removes the service lacks":        {composeBefore, "", []runtime.GitHubProposalSpecRemove{"network_mode"}, errUnchanged.Error()},
		"a key HQ never removes":                    {composeBefore, "", []runtime.GitHubProposalSpecRemove{"user"}, "HQ never removes the key user"},
	} {
		if _, err := composeEdit([]byte(test.file), "app", test.set, test.remove, nil); err == nil || !strings.Contains(err.Error(), test.want) {
			t.Errorf("%s: %v, want %s", name, err, test.want)
		}
	}
}

// HQ's web process asks for the edit, so what would hand a container its
// machine is refused here, whatever that process says: a key or a value HQ
// never proposes, and one the service's own file does not already hold.
func TestComposeEditRefusesWhatHQNeverProposes(t *testing.T) {
	const file = `services:
  app:
    image: docker.io/example/app:2.0@sha256:aaaa
    network_mode: none
    pid: host
    cap_add: [SYS_ADMIN]
    security_opt: ["seccomp=unconfined", "label=type:app"]
`
	for set, ok := range map[string]bool{
		"user: \"1000:1000\"":                                                true,
		"user: \"0:0\"":                                                      false,
		"user: !reset \"1000:1000\"":                                         false,
		"user: \"1000:1000\"\ncommand: \"sh\"":                               false,
		"<<: {privileged: true}":                                             false,
		"privileged: false":                                                  true,
		"privileged: true":                                                   false,
		"volumes:\n  - \"/:/host\"":                                          false,
		"cap_drop:\n  - \"ALL\"\ncap_add: []":                                true,
		"cap_add:\n  - \"NET_BIND_SERVICE\"":                                 true,
		"cap_add:\n  - \"SYS_ADMIN\"\n  - \"NET_BIND_SERVICE\"":              true,
		"cap_add:\n  - \"SYS_MODULE\"":                                       false,
		"security_opt:\n  - \"label=type:app\"":                              true,
		"security_opt:\n  - \"no-new-privileges:true\"":                      false,
		"security_opt:\n  - \"label=type:app\"\n  - \"apparmor=unconfined\"": false,
		"image: \"example/app:2.0-alpine\"":                                  true,
		"image: \"example/app:1.0-alpine\"":                                  false,
		"image: \"example/other:2.0-alpine\"":                                false,
		"healthcheck:\n  test: [\"CMD-SHELL\", \"wget -q --spider http://127.0.0.1:80/ || exit 1\"]\n  interval: 30s\n  timeout: 5s\n  retries: 3":    true,
		"healthcheck:\n  test: [\"CMD-SHELL\", \"wget -q --spider http://127.0.0.1:80/;id || exit 1\"]\n  interval: 30s\n  timeout: 5s\n  retries: 3": false,
	} {
		if _, err := composeEdit([]byte(file), "app", set, nil, nil); (err == nil) != ok {
			t.Errorf("%s: %v", set, err)
		}
	}
	for key, ok := range map[runtime.GitHubProposalSpecRemove]bool{"pid": true, "network_mode": false, "security_opt": false, "cap_add": false} {
		if _, err := composeEdit([]byte(file), "app", "", []runtime.GitHubProposalSpecRemove{key}, nil); (err == nil) != ok {
			t.Errorf("without %s: %v", key, err)
		}
	}
}
