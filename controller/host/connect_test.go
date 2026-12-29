package host

import (
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/host/hosttest"
	"github.com/joeseverino/severino-hq/controller/secrets/connecttest"
	"github.com/joeseverino/severino-hq/controller/secrets/project"
)

// keeping is a host with no 1Password: its systemd encrypts to a file only it
// opens, by the name it was given, and its provider refuses one token.
type keeping struct {
	*launch
	// tried is the document the provider was last asked with.
	tried connections.Document
	// reads is whether HQ is up.
	reads bool
}

const refusedToken = "sentinel-refused"

// keeps has the host keep its connections itself, encrypted by the systemd of
// machine, which opens no other's file nor one under another name.
func (f *fakeHost) keeps(machine string) {
	f.t.Helper()
	put(f.t, f.machine.HostConfig, `{"address": "https://hq.example.com"}`)
	put(f.t, filepath.Join(f.machine.Lib, project.RegistryFile), text(filepath.Join("..", "..", project.RegistryFile)))
	if err := os.MkdirAll(f.machine.KeptDir, 0o700); err != nil {
		f.t.Fatal(err)
	}
	f.Over(func(c hosttest.Call) (bool, error) {
		switch {
		case c.Is("systemd-creds encrypt "):
			return true, c.Says("sealed on " + machine + " for " + c.Args[2] + "\n" + c.Given())
		case c.Is("systemd-creds decrypt "):
			if plain, ok := strings.CutPrefix(text(c.Args[3]), "sealed on "+machine+" for "+c.Args[2]+"\n"); ok {
				return true, c.Says(plain)
			}
			return true, c.Fails("Failed to decrypt: Bad message")
		}
		return false, nil
	})
}

func newKeeping(t *testing.T) *keeping {
	t.Helper()
	k := &keeping{launch: newLaunch(t), reads: true}
	k.f.keeps("one")
	put(t, k.f.machine.ReleasePath(), running+"\n")
	k.f.Over(func(c hosttest.Call) (bool, error) {
		switch {
		case c.Is("docker run "):
			k.f.keep(c.Args[1:])
			var err error
			if k.tried, err = connections.Decode([]byte(k.box().files[controllerConnections])); err != nil {
				return true, c.Fails(err.Error())
			}
			if token := k.tried.Connections[0].APIToken; token != nil && token.APIToken.Reveal() == refusedToken {
				return true, c.Exits(1, `{"ok":false,"connections":[{"ok":false,"probed":true,"detail":"Portainer refused the credential.","cause":"HTTP 401"}]}`, "")
			}
			return true, c.Says(`{"ok":true,"connections":[{"ok":true,"probed":true,"detail":"2 environments"}]}`)
		case c.Is("systemctl restart " + SecretsUnit):
			if _, damaged, err := k.f.machine.kept(c.Ctx); err != nil || len(damaged) > 0 {
				return true, c.Fails("Job for " + SecretsUnit + " failed.")
			}
			return true, nil
		case c.Is("docker exec --interactive "):
			if !k.reads {
				return true, c.Fails("no such container")
			}
			return true, nil
		}
		return false, nil
	})
	return k
}

// typed answers each question put to it in turn, and holds what was asked.
func typed(asked *[]string, answers ...string) Operator {
	return Operator{Ask: func(_ context.Context, question string, hidden bool) (string, error) {
		if hidden {
			question = "(no echo) " + question
		}
		*asked = append(*asked, question)
		answer := answers[0]
		answers = answers[1:]
		return answer + "\n", nil
	}}
}

// What an operator types, what each command prints, and what HQ then holds:
// the settings asked for are the provider's own, a second run keeps what is
// not said again, and what a file held stays where a new one is refused.
func TestAnOperatorConnectsAProviderWithOneCommand(t *testing.T) {
	k := newKeeping(t)
	key := connecttest.Ed25519Key(t)
	said := func() string {
		out := k.f.out.String()
		k.f.out.Reset()
		return out
	}
	for _, step := range []struct {
		why      string
		provider string
		given    []string
		answers  []string
		// piped is what stdin holds where it is no terminal.
		piped  *string
		before func()
		asked  []string
		prints string
		holds  project.Kept
	}{
		{why: "a first one, at a terminal", provider: "portainer", answers: []string{"sentinel-one", "https://portainer.example.com"},
			asked:  []string{"(no echo) Portainer api_token: ", "Portainer url: "},
			prints: "Portainer took it: 2 environments.\nPortainer is connected as portainer.\nHQ is reading its connections now.\n",
			holds:  project.Kept{Provider: "portainer", Settings: map[string]string{"API_TOKEN": "sentinel-one", "URL": "https://portainer.example.com"}}},
		{why: "a new secret alone", provider: "portainer", answers: []string{"sentinel-two"},
			asked:  []string{"(no echo) Portainer api_token (Enter keeps the one it has): "},
			prints: "Portainer took it: 2 environments.\nPortainer is connected as portainer.\nHQ is reading its connections now.\n",
			holds:  project.Kept{Provider: "portainer", Settings: map[string]string{"API_TOKEN": "sentinel-two", "URL": "https://portainer.example.com"}}},
		{why: "managing, the secret kept", provider: "portainer", given: []string{"manages=yes"}, answers: []string{""},
			asked:  []string{"(no echo) Portainer api_token (Enter keeps the one it has): "},
			prints: "Portainer took it: 2 environments.\nPortainer is connected as portainer.\nHQ is reading its connections now.\n",
			holds:  project.Kept{Provider: "portainer", Manages: true, Settings: map[string]string{"API_TOKEN": "sentinel-two", "URL": "https://portainer.example.com"}}},
		{why: "one with an address of its own, from a pipe, while HQ is down", provider: "cloudflare_api", piped: new("sentinel-three\n"), before: func() { k.reads = false },
			prints: "Cloudflare API took it: 2 environments.\nCloudflare API is connected as cloudflare_api.\nHQ reads its connections on its next pass.\n",
			holds:  project.Kept{Provider: "cloudflare_api", Settings: map[string]string{"API_TOKEN": "sentinel-three", "URL": "https://api.cloudflare.com/client/v4"}}},
		{why: "a provider with secrets it can do without, its key from a pipe", provider: "github_app", piped: &key.OpenSSH, given: []string{"app_id=1"},
			prints: "GitHub App took it: 2 environments.\nGitHub App is connected as github_app.\nHQ reads its connections on its next pass.\n",
			holds:  project.Kept{Provider: "github_app", Settings: map[string]string{"APP_ID": "1", "SIGNING_KEY": strings.TrimSpace(key.OpenSSH)}}},
		{why: "those secrets, at a terminal", provider: "github_app", answers: []string{"", ""},
			asked:  []string{"(no echo) GitHub App client_secret (Enter leaves it out): ", "(no echo) GitHub App failure_log_identity (Enter leaves it out): "},
			prints: "GitHub App took it: 2 environments.\nGitHub App is connected as github_app.\nHQ reads its connections on its next pass.\n",
			holds:  project.Kept{Provider: "github_app", Settings: map[string]string{"APP_ID": "1", "SIGNING_KEY": strings.TrimSpace(key.OpenSSH)}}},
		{why: "a private key, for a login", provider: "ssh", piped: &key.OpenSSH, before: func() { k.reads = true },
			given:  []string{"connection_ref=edge", "host=edge.example.com", "port=22", "user=deploy", "host_key=" + connecttest.HostKey()},
			prints: "SSH took it: 2 environments.\nSSH is connected as edge.\nHQ is reading its connections now.\n"},
		{why: "a named one's address", provider: "portainer", given: []string{"connection_ref=portainer", "url=https://docker.example.com"}, answers: []string{""},
			asked:  []string{"(no echo) Portainer api_token (Enter keeps the one it has): "},
			prints: "Portainer took it: 2 environments.\nPortainer is connected as portainer.\nHQ is reading its connections now.\n",
			holds:  project.Kept{Provider: "portainer", Manages: true, Settings: map[string]string{"API_TOKEN": "sentinel-two", "URL": "https://docker.example.com"}}},
	} {
		if step.before != nil {
			step.before()
		}
		var asked []string
		operator, ref := typed(&asked, step.answers...), step.provider
		if step.piped != nil {
			operator = Operator{Piped: strings.NewReader(*step.piped)}
		}
		if step.provider == "ssh" {
			ref = "edge"
		}
		if err := k.controller.Connect(t.Context(), operator, step.provider, step.given); err != nil {
			t.Fatalf("%s: %v", step.why, err)
		}
		if out := said(); out != step.prints || !slices.Equal(asked, step.asked) {
			t.Errorf("%s: asked %q and printed:\n%s", step.why, asked, out)
		}
		kept, damaged, err := k.f.machine.kept(t.Context())
		if err != nil || len(damaged) != 0 || step.holds.Provider != "" && !reflect.DeepEqual(kept[ref], step.holds) {
			t.Errorf("%s: the host does not keep what was said: %v %v", step.why, damaged, err)
		}
		if tried := k.tried.Connections; len(tried) != 1 || tried[0].Ref != ref || tried[0].Manages != kept[ref].Manages {
			t.Errorf("%s: the provider was asked with %v", step.why, tried)
		}
		if info, err := os.Stat(filepath.Join(k.f.machine.KeptDir, ref)); err != nil || info.Mode().Perm() != 0o600 {
			t.Errorf("%s: the file is %v, %v", step.why, info, err)
		}
	}
	// The container that holds an untried credential reaches the provider, and
	// is lent nothing of HQ's.
	for i, arg := range k.box().args {
		if i > 0 && k.box().args[i-1] == "--mount" && !strings.Contains(arg, controllerConnections) && !strings.Contains(arg, controllerSSH) &&
			!strings.Contains(arg, lentRoots) && !strings.Contains(arg, "/usr/bin/op") {
			t.Errorf("the container a credential is tried in is lent %s", arg)
		}
	}
	if err := k.controller.Kept(t.Context()); err != nil {
		t.Fatal(err)
	}
	if out := said(); out != "cloudflare_api: Cloudflare API. HQ only reads through it.\nedge: SSH. HQ only reads through it.\ngithub_app: GitHub App. HQ only reads through it.\nportainer: Portainer. HQ may change things through it.\n" {
		t.Errorf("the host's connections are printed as:\n%s", out)
	}

	// Damaged, a file is named, and the command that says it again repairs it.
	put(t, filepath.Join(k.f.machine.KeptDir, "portainer"), "sealed for another")
	put(t, filepath.Join(k.f.machine.KeptDir, "edge"), "")
	err := k.controller.Kept(t.Context())
	for _, want := range []string{"/edge does not open on this machine", "sudo hq-host connect PROVIDER connection_ref=edge\n", "/portainer does not open on this machine", "sudo hq-host connect portainer"} {
		if err == nil || !strings.Contains(err.Error(), want) {
			t.Errorf("two damaged files are not both named with what to run, wanted %q: %v", want, err)
		}
	}
	var asked []string
	err = k.controller.Connect(t.Context(), typed(&asked, "sentinel-four", "https://portainer.example.com"), "portainer", nil)
	if err == nil || !strings.Contains(err.Error(), SecretsUnit+" did not read what this host now keeps") || !strings.Contains(err.Error(), "/edge does not open") || strings.Contains(err.Error(), "/portainer") {
		t.Errorf("one file still damaged is not named: %v", err)
	}

	// Removed, one that does not open included, each file is gone and no other.
	if err := k.controller.Disconnect(t.Context(), "../edge"); err == nil || !strings.Contains(err.Error(), "It keeps: cloudflare_api, github_app, portainer, edge") {
		t.Errorf("a name the host does not keep is not answered with those it does: %v", err)
	}
	said()
	for _, ref := range []string{"edge", "portainer"} {
		if err := k.controller.Disconnect(t.Context(), ref); err != nil {
			t.Error(err)
		}
	}
	if out := said(); out != "This host no longer keeps edge. Its credential still works at its provider until you revoke it there.\nHQ is reading its connections now.\nOnce it has, press Stop tracking on edge in its Notifications.\n"+
		"This host no longer keeps portainer. Its credential still works at Portainer until you revoke it there.\nHQ is reading its connections now.\nOnce it has, press Stop tracking on portainer in its Notifications.\n" {
		t.Errorf("disconnecting printed:\n%s", out)
	}
	if kept, damaged, err := k.f.machine.kept(t.Context()); err != nil || len(damaged) != 0 || len(kept) != 2 {
		t.Errorf("after two were removed the host keeps %d, %v, %v", len(kept), damaged, err)
	}
}

// A connection that is refused changes nothing on the host, and says why
// without the secret.
func TestAConnectionRefusedChangesNothing(t *testing.T) {
	k := newKeeping(t)
	var asked []string
	if err := k.controller.Connect(t.Context(), typed(&asked, "sentinel-one", "https://portainer.example.com"), "portainer", nil); err != nil {
		t.Fatal(err)
	}
	file := filepath.Join(k.f.machine.KeptDir, "portainer")
	before := text(file)
	for want, c := range map[string]struct {
		provider string
		given    []string
		piped    string
		config   string
	}{
		"Portainer did not take it: Portainer refused the credential. HTTP 401. Nothing was changed":                            {provider: "portainer", piped: refusedToken},
		`HQ connects to no "example". It connects to: acme, adguard, `:                                                          {provider: "example"},
		"api_token is a secret, which a command line shows to every process on this machine: leave it out, and it is asked for": {provider: "portainer", given: []string{"api_token=shown"}},
		`portainer takes no "host". It takes, each as NAME=VALUE: connection_ref, manages, url`:                                 {provider: "portainer", given: []string{"host=x"}},
		"url is given twice or holds nothing":                                                                                   {provider: "portainer", given: []string{"url="}},
		"manages is yes or no":                                                                                                  {provider: "portainer", given: []string{"manages=true"}},
		"connection_ref takes letters, digits, dots, dashes and":                                                                {provider: "portainer", given: []string{"connection_ref=../x"}},
		"api_token is empty":                {provider: "portainer", given: []string{"connection_ref=second"}},
		"portainer needs url=VALUE as well": {provider: "portainer", given: []string{"connection_ref=second"}, piped: "sentinel-two"},
		"the connection portainer is for portainer: give this one a name of its own, with connection_ref=NAME":                                                {provider: "adguard", given: []string{"connection_ref=portainer"}},
		"portainer is connected already, with another url. Add this one beside it with connection_ref=NAME, or change that one with connection_ref=portainer": {provider: "portainer", given: []string{"url=https://second.example.com"}, piped: "sentinel-two"},
		"identity is a private key, read from its file: run this again with < FILE after it":                                                                  {provider: "ssh"},
		"a private key that cannot be read":                        {provider: "ssh", given: []string{"host=edge.example.com", "port=22", "user=deploy", "host_key=x"}, piped: "sentinel-key"},
		"must pin an ssh-ed25519 host key":                         {provider: "ssh", given: []string{"host=edge.example.com", "port=22", "user=deploy", "host_key=x"}, piped: connecttest.Ed25519Key(t).OpenSSH},
		"this host reads its connections from its 1Password vault": {provider: "portainer", config: hostJSON},
	} {
		if c.config == "" {
			c.config = `{"address": "https://hq.example.com"}`
		}
		put(t, k.f.machine.HostConfig, c.config)
		err := k.controller.Connect(t.Context(), Operator{Piped: strings.NewReader(c.piped)}, c.provider, c.given)
		if err == nil || !strings.Contains(err.Error(), want) || strings.Contains(err.Error(), "sentinel") {
			t.Errorf("wanted %q, got %v", want, err)
		}
		if kept, _ := os.ReadDir(k.f.machine.KeptDir); len(kept) != 1 || text(file) != before {
			t.Fatalf("%q changed what the host keeps", want)
		}
	}
}

// The release's controller itself, on what it is lent to try a connection with:
// a provider that does not answer is a refusal, one no probe asks is kept, and
// a controller that could not ask says why.
func TestTheControllerTriesAConnectionOnWhatItIsLent(t *testing.T) {
	program := filepath.Join(t.TempDir(), "hq-controller")
	if out, err := exec.CommandContext(t.Context(), "go", "build", "-o", program, "../cmd/hq-controller").CombinedOutput(); err != nil {
		t.Fatalf("%v\n%s", err, out)
	}
	k := newKeeping(t)
	if err := os.Remove(k.controller.Roots); err != nil {
		t.Fatal(err)
	}
	given := true
	k.f.Over(func(c hosttest.Call) (bool, error) {
		if !c.Is("docker run ") {
			return false, nil
		}
		k.f.keep(c.Args[1:])
		box, inside := k.box(), t.TempDir()
		for path, body := range box.files {
			if given {
				put(t, filepath.Join(inside, path), body)
			}
		}
		run := exec.CommandContext(c.Ctx, program, box.args[slices.Index(box.args, running)+1:]...)
		for name, value := range box.told() {
			if filepath.IsAbs(value) {
				value = filepath.Join(inside, value)
			}
			run.Env = append(run.Env, name+"="+value)
		}
		run.Stdout, run.Stderr = c.Stdout, c.Stderr
		return true, run.Run()
	})
	connect := func(provider string, given ...string) string {
		k.f.out.Reset()
		if err := k.controller.Connect(t.Context(), Operator{Piped: strings.NewReader("sentinel-one")}, provider, given); err != nil {
			return err.Error()
		}
		return k.f.out.String()
	}
	if said := connect("portainer", "url=https://127.0.0.1:9"); !strings.HasPrefix(said, "Portainer did not take it: ") || !strings.HasSuffix(said, ". Nothing was changed") {
		t.Errorf("a provider that does not answer: %s", said)
	}
	if said := connect("cloudflare_events", "url=wss://events.example.com/socket"); !strings.HasPrefix(said, "Cloudflare inbound events cannot be asked first, so HQ finds out as it uses it.\nCloudflare inbound events is connected as cloudflare_events.\n") {
		t.Errorf("a provider no probe asks: %s", said)
	}
	if said := connect("cloudflare_events", "connection_ref=second", "url=https://events.example.com"); said != "Cloudflare inbound events did not take it: The url is not the Worker's socket, wss://NAME/socket. Nothing was changed" {
		t.Errorf("an address the listener does not dial: %s", said)
	}
	given = false
	if said := connect("portainer", "url=https://127.0.0.1:9"); !strings.HasPrefix(said, "Portainer could not be asked: invalid connections document") || !strings.HasSuffix(said, "Nothing was changed") {
		t.Errorf("a controller that cannot ask: %s", said)
	}
}
