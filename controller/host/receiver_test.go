package host

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"golang.org/x/crypto/ssh"

	"github.com/joeseverino/severino-hq/controller/host/hosttest"
	"github.com/joeseverino/severino-hq/controller/secrets/connecttest"
	"github.com/joeseverino/severino-hq/controller/secrets/project"
)

// ownServer is a host whose playbook writes the account's keys file, with an
// account there already or none, and a login that is taken or refused.
type ownServer struct {
	*keeping
	hostKey                 string
	account, refuses, unset bool
}

func newOwnServer(t *testing.T) *ownServer {
	t.Helper()
	s := &ownServer{keeping: newKeeping(t), hostKey: connecttest.HostKey()}
	put(t, filepath.Join(s.f.machine.SSH, "ssh_host_ed25519_key.pub"), s.hostKey+" root@box\n")
	put(t, filepath.Join(s.f.machine.Lib, AutomationImage), runnerImage+"\n")
	s.f.Over(func(c hosttest.Call) (bool, error) {
		switch {
		case c.Is("uname "):
			return true, c.Says("Box.example.com\n")
		case c.Is("getent passwd " + receiverAccount):
			if s.account {
				return true, c.Says(receiverAccount + ":x:999:999::/:/bin/sh")
			}
			return true, c.Exits(2, "", "")
		case isSetup(c.Line):
			for i, arg := range c.Args {
				var given map[string]string
				if arg == "--extra-vars" && json.Unmarshal([]byte(c.Args[i+1]), &given) == nil {
					put(t, s.f.machine.receiverKeys(), given["receiver_keys"])
				}
			}
			s.account = true
			if s.unset {
				return true, c.Fails("")
			}
			return true, nil
		case c.Is("docker run ") && s.refuses:
			return true, c.Exits(1, `{"ok":false,"connections":[{"ok":false,"probed":true,"detail":"SSH refused the key."}]}`, "")
		}
		return false, nil
	})
	return s
}

func (s *ownServer) connect(t *testing.T, given ...string) error {
	t.Helper()
	s.f.out.Reset()
	return s.controller.Connect(t.Context(), typed(new([]string)), "ssh", append([]string{"role=caddy", "manages=yes"}, given...))
}

// admits is the connection the account's file names, whose key alone it holds,
// held to this server and the receiver.
func (s *ownServer) admits(t *testing.T) (string, project.Kept) {
	t.Helper()
	kept, damaged, err := s.f.machine.kept(t.Context())
	if err != nil || len(damaged) > 0 {
		t.Fatal(damaged, err)
	}
	// It skips the mark, as sshd does.
	key, _, options, rest, err := ssh.ParseAuthorizedKey([]byte(text(s.f.machine.receiverKeys())))
	if err != nil || len(rest) > 0 {
		t.Fatalf("the account's file holds something other than one key: %v %q", err, rest)
	}
	if got := strings.Join(options, " "); got != `restrict from="192.0.2.10,127.0.0.1,::1" command="/usr/bin/sudo -n /usr/local/sbin/severino-hq-edge-controller \"$SSH_ORIGINAL_COMMAND\""` {
		t.Errorf("the key is held by %s", got)
	}
	ref, _, _ := strings.Cut(strings.TrimPrefix(text(s.f.machine.receiverKeys()), receiverMark), ",")
	signer, err := ssh.ParsePrivateKey([]byte(kept[ref].Settings["IDENTITY"]))
	if err != nil || !bytes.Equal(signer.PublicKey().Marshal(), key.Marshal()) {
		t.Errorf("the key is not the one of %q: %v", ref, err)
	}
	return ref, kept[ref]
}

// One command, asking nothing, has HQ manage this server's Caddy. A second
// takes the place of the first, by the name that has, whatever its host key is
// now, and a name since given to another server is not taken from it.
func TestThisServersOwnCaddyIsConnectedWithOneCommand(t *testing.T) {
	s := newOwnServer(t)
	if err := s.connect(t); err != nil {
		t.Fatal(err)
	}
	if out := s.f.out.String(); out != "HQ will sign in to this server at 192.0.2.10.\nCaddy setup done.\nSSH works: 2 environments.\nSSH is connected as box.\nHQ is reading its connections now.\n" {
		t.Errorf("it printed:\n%s", out)
	}
	ref, first := s.admits(t)
	if ref != "box" || !first.Manages || first.Settings["HOST"] != "192.0.2.10" || first.Settings["PORT"] != "22" ||
		first.Settings["USER"] != receiverAccount || first.Settings["HOST_KEY"] != s.hostKey+" root@box" {
		t.Errorf("HQ holds %s: %v at %s", ref, first.Manages, first.Settings["HOST"])
	}

	put(t, filepath.Join(s.f.machine.SSH, "ssh_host_ed25519_key.pub"), connecttest.HostKey()+"\n")
	if err := s.connect(t); err != nil {
		t.Fatal(err)
	}
	ref, second := s.admits(t)
	if held, _ := os.ReadDir(s.f.machine.KeptDir); ref != "box" || len(held) != 1 || second.Settings["IDENTITY"] == first.Settings["IDENTITY"] {
		t.Errorf("a second run left %d logins, the server's %q", len(held), ref)
	}
	if err := s.connect(t, "connection_ref=other"); err == nil || !strings.Contains(err.Error(), "sudo hq-host disconnect box first") {
		t.Errorf("a second name for it: %v", err)
	}

	if err := s.controller.Disconnect(t.Context(), "box"); err != nil {
		t.Fatal(err)
	}
	if err := s.another("box"); err != nil {
		t.Fatal(err)
	}
	if err := s.connect(t); err == nil || !strings.Contains(err.Error(), "To add another, use connection_ref=NAME") {
		t.Errorf("under another server's name: %v", err)
	}
	if err := s.connect(t, "connection_ref=other"); err != nil {
		t.Errorf("under a name of its own: %v", err)
	}
}

// another connects another server's Caddy as ref.
func (s *ownServer) another(ref string) error {
	return s.controller.Connect(s.f.t.Context(), Operator{Piped: strings.NewReader(connecttest.Ed25519Key(s.f.t).OpenSSH)}, "ssh",
		[]string{"connection_ref=" + ref, "role=caddy", "host=edge.example.com", "port=22", "user=" + receiverAccount, "host_key=" + connecttest.HostKey()})
}

// A login that fails is taken away, and the one that worked stays.
func TestALoginToThisServerThatFailsIsTakenAway(t *testing.T) {
	for name, fails := range map[string]func(*ownServer){
		"refused": func(s *ownServer) { s.refuses = true }, "not set up": func(s *ownServer) { s.unset = true },
	} {
		t.Run(name, func(t *testing.T) {
			s := newOwnServer(t)
			fails(s)
			if err := s.connect(t); err == nil || strings.Contains(err.Error(), "Nothing was changed") {
				t.Errorf("it ended with %v", err)
			}
			if held, _ := os.ReadDir(s.f.machine.KeptDir); len(held) != 0 || strings.Contains(text(s.f.machine.receiverKeys()), "ssh-ed25519") {
				t.Errorf("a first login that failed left %d connections and\n%s", len(held), text(s.f.machine.receiverKeys()))
			}

			s.refuses, s.unset = false, false
			if err := s.connect(t); err != nil {
				t.Fatalf("after one that failed: %v", err)
			}
			worked := text(s.f.machine.receiverKeys())
			fails(s)
			if err := s.connect(t); err == nil || text(s.f.machine.receiverKeys()) != worked {
				t.Errorf("a second login that failed (%v) did not leave the first", err)
			}
		})
	}
}

// An account HQ did not set up stays as it is.
func TestAReceiverOfAnothersIsLeftAlone(t *testing.T) {
	s := newOwnServer(t)
	s.account = true
	put(t, s.f.machine.receiverKeys(), "restrict "+connecttest.HostKey()+"\n")
	if err := s.connect(t); err == nil || !strings.Contains(err.Error(), "was not set up by HQ") {
		t.Errorf("an account of another's: %v", err)
	}
	if setups := s.f.setups(); len(setups) != 0 {
		t.Errorf("the playbook ran: %q", setups)
	}
}
