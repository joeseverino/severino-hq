package providers

import (
	"maps"
	"strings"
	"testing"

	"github.com/compose-spec/compose-go/v2/loader"
	"github.com/compose-spec/compose-go/v2/types"
)

// A mount made read-only keeps the source, type and options its file gives
// it, in the form the file writes it, and Compose still loads the file.
func TestAMountIsMadeReadOnlyWhereItsFileWritesIt(t *testing.T) {
	const file = `name: project
services:
  app:
    image: example/app:2.0
    volumes:
    # What it keeps.
    - data:/data # its own
    - "./conf:/conf"
    - ./tls:/tls:rw,z
    - {type: bind, source: ./site, target: /site, bind: {create_host_path: false}}
    - type: bind
      source: /etc
      target: '/host/etc'
      bind:
        create_host_path: false
    - {type: bind, source: /srv, target: /srv, read_only: false}
    - /run/app:/run/app:ro
  list:
    image: example/list:2.0
    volumes: [data:/data, "./conf:/conf"]
volumes:
  data: {}
`
	load := func(text []byte) map[string]types.ServiceVolumeConfig {
		project, err := loader.LoadWithContext(t.Context(), types.ConfigDetails{WorkingDir: "/opt/project", ConfigFiles: []types.ConfigFile{{Filename: "compose.yaml", Content: text}}, Environment: types.Mapping{}})
		if err != nil {
			t.Fatalf("%v\n%s", err, text)
		}
		found := map[string]types.ServiceVolumeConfig{}
		for name, service := range project.Services {
			for _, mount := range service.Volumes {
				found[name+" "+mount.Target] = mount
			}
		}
		return found
	}
	for service, change := range map[string][]string{
		"app": {
			"- data:/data #", "- data:/data:ro #",
			`"./conf:/conf"` + "\n    - ./tls", `"./conf:/conf:ro"` + "\n    - ./tls",
			"/tls:rw,z", "/tls:z,ro",
			"target: /site,", "target: /site, read_only: true,",
			"target: '/host/etc'\n", "target: '/host/etc'\n      read_only: true\n",
			"read_only: false", "read_only: true",
		},
		"list": {`[data:/data, "./conf:/conf"]`, `[data:/data:ro, "./conf:/conf:ro"]`},
	} {
		wanted := load([]byte(file))
		targets := []string{}
		for name, mount := range maps.Clone(wanted) {
			if strings.HasPrefix(name, service+" ") {
				targets = append(targets, mount.Target)
				mount.ReadOnly = true
				wanted[name] = mount
			}
		}
		edited, err := composeEdit([]byte(file), service, "", nil, targets)
		if err != nil {
			t.Fatal(err)
		}
		if want := strings.NewReplacer(change...).Replace(file); string(edited) != want {
			t.Errorf("edited\n%s\nwant\n%s", edited, want)
		}
		for name, mount := range load(edited) {
			if mount.String() != wanted[name].String() || mount.ReadOnly != wanted[name].ReadOnly || mount.Source != wanted[name].Source {
				t.Errorf("%s is %+v, want %+v", name, mount, wanted[name])
			}
		}
	}
	one, err := composeEdit([]byte(file), "app", "", nil, []string{"/conf"})
	if want := strings.Replace(file, `- "./conf:/conf"`, `- "./conf:/conf:ro"`, 1); err != nil || string(one) != want {
		t.Errorf("a mount not named is not as it was: %v\n%s", err, one)
	}
	if _, err := composeEdit([]byte(file), "app", "", nil, []string{"/conf", "/other"}); err == nil || !strings.Contains(err.Error(), "no mount at /other") {
		t.Errorf("a target the file does not have: %v", err)
	}
}
