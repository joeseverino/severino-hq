package providers

import (
	"bytes"
	"context"
	"errors"
	"io"
	"net"
	"slices"
	"strconv"
	"strings"
	"sync"
	"testing"

	"golang.org/x/crypto/ssh"
	"golang.org/x/crypto/ssh/knownhosts"

	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/runtime"
	"github.com/joeseverino/severino-hq/controller/secrets/connecttest"
)

func signer(t *testing.T, key connecttest.Key) ssh.Signer {
	t.Helper()
	found, err := ssh.ParsePrivateKey([]byte(key.OpenSSH))
	if err != nil {
		t.Fatal(err)
	}
	return found
}

// sshHost is an SSH host on loopback, which runs each command it is sent and
// answers its port and what it has run so far. One that hangs calls hung, and
// one with no config resets each connection once its caller has spoken.
func sshHost(t *testing.T, config *ssh.ServerConfig, hung func()) (port int, ran func() []string) {
	t.Helper()
	listener, err := new(net.ListenConfig).Listen(t.Context(), "tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	var mu sync.Mutex
	commands := []string{}
	go func() {
		for {
			conn, err := listener.Accept()
			if err != nil {
				return
			}
			if config == nil {
				_, _ = conn.Read(make([]byte, 1))
				_ = conn.(*net.TCPConn).SetLinger(0)
				_ = conn.Close()
				continue
			}
			_, channels, requests, err := ssh.NewServerConn(conn, config)
			if err != nil {
				_ = conn.Close()
				continue
			}
			go ssh.DiscardRequests(requests)
			for opened := range channels {
				channel, requests, _ := opened.Accept()
				exec := <-requests
				_ = exec.Reply(true, nil)
				command := string(exec.Payload[4:]) // after its length
				mu.Lock()
				commands = append(commands, command)
				mu.Unlock()
				if command == "hang" {
					hung()
					continue
				}
				runs(command, channel)
			}
		}
	}()
	t.Cleanup(func() { _ = listener.Close() })
	return listener.Addr().(*net.TCPAddr).Port, func() []string {
		mu.Lock()
		defer mu.Unlock()
		return slices.Clone(commands)
	}
}

// runs answers one command: with what it was sent, or as its name says.
func runs(command string, channel ssh.Channel) {
	sent, _ := io.ReadAll(channel)
	status, flood := byte(0), bytes.Repeat([]byte("x"), CommandOutputLimit+1)
	switch command {
	case "fail":
		_, _ = io.WriteString(channel.Stderr(), "first line\nrefused by the host\n")
		status = 3
	case "flood stdout":
		_, _ = channel.Write(flood)
	case "flood stderr":
		_, _ = channel.Stderr().Write(flood)
	default:
		_, _ = io.WriteString(channel, command+": "+string(sent))
	}
	_, _ = channel.SendRequest("exit-status", false, []byte{0, 0, 0, status})
	_ = channel.Close()
}

// A connection's operation reaches the host known_hosts pins and no other, as
// the one identity rendered for it, over nothing x/crypto names insecure. What
// it comes to is its output, or a failed step that says why.
func TestSSHRunsAnOperationOnThePinnedHostAlone(t *testing.T) {
	identity, rsaKey, host := connecttest.Ed25519Key(t), connecttest.RSAKey(t), signer(t, connecttest.Ed25519Key(t))
	insecure, another := ssh.InsecureAlgorithms(), signer(t, identity).PublicKey()
	for name, test := range map[string]struct {
		command string
		// identity is what the connection holds, where not the authorized one.
		identity connecttest.Key
		// holds is the host's keys beside the pinned one, asked for before it.
		holds  []ssh.Signer
		offers ssh.Config
		// pin is the known_hosts line for a port, where not the host's own.
		pin func(port int) string
		// failed is why the call fails; ran is whether the host was reached.
		failed string
		ran    bool
		// resets is that the host drops the connection, whose addresses are not said.
		resets bool
	}{
		"the forced operation":            {command: "python3 -", ran: true},
		"an identity that is an RSA key":  {command: "status", identity: rsaKey, ran: true},
		"a host with a key not pinned":    {command: "status", holds: []ssh.Signer{signer(t, rsaKey)}, ran: true},
		"a command's own exit":            {command: "fail", ran: true, failed: "exit 3: refused by the host"},
		"output past the limit":           {command: "flood stdout", ran: true, failed: "output over limit"},
		"error output past the limit":     {command: "flood stderr", ran: true, failed: "output over limit"},
		"a run that ends first":           {command: "hang", ran: true, failed: "timed out"},
		"a connection it resets":          {resets: true, failed: "exit 255: read: connection reset by peer"},
		"another identity":                {identity: connecttest.Ed25519Key(t), failed: "exit 255: ssh: handshake failed: ssh: unable to authenticate"},
		"a key exchange known insecure":   {offers: ssh.Config{KeyExchanges: insecure.KeyExchanges}, failed: "exit 255: ssh: handshake failed: ssh: no common algorithm for key exchange"},
		"a MAC known insecure":            {offers: ssh.Config{Ciphers: []string{ssh.CipherAES128CTR}, MACs: insecure.MACs}, failed: "exit 255: ssh: handshake failed: ssh: no common algorithm for client to server MAC"},
		"a host known_hosts does not pin": {pin: func(port int) string { return line("127.0.0.2", port, host.PublicKey()) }, failed: "exit 255: Host key verification failed"},
		"a pin of another port":           {pin: func(port int) string { return line("127.0.0.1", port+1, host.PublicKey()) }, failed: "exit 255: Host key verification failed"},
		"a pin of another key":            {pin: func(port int) string { return line("127.0.0.1", port, another) }, failed: "exit 255: Host key verification failed"},
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			config := &ssh.ServerConfig{Config: test.offers, PublicKeyCallback: func(_ ssh.ConnMetadata, key ssh.PublicKey) (*ssh.Permissions, error) {
				for _, held := range []connecttest.Key{identity, rsaKey} {
					if bytes.Equal(key.Marshal(), signer(t, held).PublicKey().Marshal()) {
						return nil, nil
					}
				}
				return nil, errors.New("not authorized")
			}}
			for _, key := range append(test.holds, host) {
				config.AddHostKey(key)
			}
			if test.resets {
				config = nil
			}
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			port, ran := sshHost(t, config, cancel)
			held := identity
			if test.identity.OpenSSH != "" {
				held = test.identity
			}
			pinned := line("127.0.0.1", port, host.PublicKey())
			if test.pin != nil {
				pinned = test.pin(port)
			}
			commands := &Commands{Supplied: supplied(sshConnection("edge", connections.SSHTransport{Host: "127.0.0.1", User: "hq", Port: strconv.Itoa(port), HostKey: "ssh-ed25519 AAAA"}))}
			if _, err := commands.SSH(ctx, "edge", test.command, nil); !errors.Is(err, runtime.ErrSettingMissing) {
				t.Errorf("with no directory of keys: %v", err)
			}
			commands.Env.SSHDir = directory(t, map[string]string{"edge": held.OpenSSH, "known_hosts": pinned})
			out, err := commands.SSH(ctx, "edge", test.command, []byte("print(1)\n"))
			if asked := ran(); test.ran != slices.Equal(asked, []string{test.command}) || !test.ran && len(asked) != 0 {
				t.Errorf("the host ran %q", asked)
			}
			steps := commands.StepFailures()
			if test.failed == "" {
				if err != nil || string(out) != test.command+": print(1)\n" || len(steps) != 0 {
					t.Errorf("%q, %v, steps %v", out, err, steps)
				}
				return
			}
			if err == nil || out != nil || !strings.HasPrefix(err.Error(), "SSH "+test.command+" for edge: "+test.failed) {
				t.Errorf("%d bytes, %v", len(out), err)
			}
			if len(steps) != 1 || steps[0].Subject != "edge" || !strings.HasPrefix(steps[0].Reason, test.failed) {
				t.Errorf("steps %v", steps)
			}
		})
	}
}

// line is the known_hosts line pinning a key at an address.
func line(host string, port int, key ssh.PublicKey) string {
	return knownhosts.Line([]string{net.JoinHostPort(host, strconv.Itoa(port))}, key) + "\n"
}
