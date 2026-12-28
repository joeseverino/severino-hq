package host

import (
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/host/hosttest"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
)

const (
	throughProvider = `"settings": {"SEVERINO_OIDC_ENABLED": "1", "SEVERINO_OIDC_ISSUER": "https://id.example.com"},`
	untrusted       = `{"failed": "HQ refuses the certificate of https://id.example.com (self-signed)", "untrusted": true}`
	asksWeb         = "docker exec " + hostcore.Container + " python -m hq.platform.core.provider_asked https://id.example.com"
)

// A check says whether people can sign in, as the running web finds it, and
// what to do where they cannot.
func TestACheckAsksTheRunningWebWhetherItReachesTheProvider(t *testing.T) {
	const told = "SEVERINO_OIDC_ENABLED=1\nSEVERINO_OIDC_ISSUER=https://id.example.com\n"
	for name, c := range map[string]struct {
		answer string
		want   int
		says   string
	}{
		"reached":     {"{}", CheckReady, "ok      HQ reaches Pocket ID at https://id.example.com"},
		"not trusted": {untrusted, CheckFailed, "'sudo update-ca-certificates' and 'sudo systemctl restart severino-hq-web.service'"},
		"away":        {`{"failed": "nothing answers"}`, CheckFailed, "FAIL    nobody can sign in through Pocket ID: nothing answers\n"},
	} {
		t.Run(name, func(t *testing.T) {
			h := newCheckHost(t)
			put(t, h.checker.HostConfig, strings.Replace(hostJSON, "{", "{"+throughProvider, 1))
			h.web = told + h.web
			h.Over(func(call hosttest.Call) (bool, error) {
				if call.Line != asksWeb {
					return false, nil
				}
				return true, call.Says(c.answer)
			})

			h.says(h.check(c.want), c.says)
		})
	}
}

// Settings that would close the password form on a provider nobody could sign
// in through are refused with host.json as it was. Where the form stays open,
// or HQ signs in through that provider alone already, nothing is asked.
func TestThePasswordFormIsNotClosedOnAProviderThatCannotSignAnyoneIn(t *testing.T) {
	open := strings.Replace(throughProvider, "{", `{"SEVERINO_PASSWORD_LOGIN_ENABLED": "1", `, 1)
	for name, c := range map[string]struct {
		runs, candidate, answer string
		asked, refused          bool
	}{
		"not trusted":           {"", throughProvider, untrusted, true, true},
		"reached":               {"", throughProvider, "{}", true, false},
		"no answer":             {"", throughProvider, "", true, true},
		"the form left open":    {"", open, untrusted, false, false},
		"through it already":    {throughProvider, throughProvider, untrusted, false, false},
		"closing the open form": {open, throughProvider, untrusted, true, true},
	} {
		t.Run(name, func(t *testing.T) {
			f := synced(t)
			put(t, f.machine.ReleasePath(), running+"\n")
			data := t.TempDir()
			put(t, filepath.Join(data, Database), "example")
			f.Over(func(call hosttest.Call) (bool, error) {
				switch {
				case call.Is("docker volume inspect "):
					return true, call.Says(data + "\n")
				case call.Is("docker run ") && strings.Contains(call.Line, " hq.platform.core.provider_asked "):
					return true, call.Says(c.answer)
				}
				return false, nil
			})
			live := strings.Replace(hostJSON, "{", "{"+c.runs, 1)
			put(t, f.machine.HostConfig, live)
			f.tell()
			file := filepath.Join(t.TempDir(), "host.json")
			put(t, file, strings.Replace(hostJSON, "{", "{"+c.candidate, 1))

			err := newDeployer(f).Configure(t.Context(), file)

			if (err != nil) != c.refused {
				t.Fatalf("%v\n%s", err, f.out.String())
			}
			if c.refused && (text(f.machine.HostConfig) != live || slices.ContainsFunc(f.Lines(), isSetup)) {
				t.Errorf("a refused configuration changed the host: %q", f.Lines())
			}
			at := slices.IndexFunc(f.Lines(), func(line string) bool { return strings.Contains(line, "provider_asked https://id.example.com") })
			if (at >= 0) != c.asked {
				t.Fatalf("the provider asked: %v, want %v", at >= 0, c.asked)
			}
			if c.asked && !strings.Contains(f.Lines()[at], "source="+f.machine.Roots+",target="+lentRoots+",readonly") {
				t.Errorf("it is not asked by the roots the web is lent: %s", f.Lines()[at])
			}
		})
	}
}
