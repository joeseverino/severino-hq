package host

import (
	"cmp"
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"io/fs"
	"net"
	"net/netip"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"

	"golang.org/x/crypto/ssh"

	"github.com/joeseverino/severino-hq/controller/edge"
	"github.com/joeseverino/severino-hq/controller/secrets/project"
)

// `hq-host connect ssh role=caddy` with no host lets HQ manage the Caddy of
// this very server. Its security properties:
//   - The key is made in memory and reaches the disk only as every connection
//     does, encrypted for this machine (keep), or on the renderer's tmpfs.
//   - The key opens the receiver and nothing else, and only from this server's
//     own addresses, so a copy of it is of no use anywhere else: the kernel
//     drops a packet that arrives from outside with such a source.
//   - sshd's own public key is read from its file here, never off the network.
//   - The account may not change its key, whose file is root's, and it is made
//     last, once all that confines it is in place (deploy/ansible/receiver.yml).
//   - A login that fails its test is taken away, and the one before it is put
//     back. What stays of a first one, the receiver and the account, opens to
//     no key.
//   - An account HQ did not set up is never touched: HQ's own is told by the
//     first line of its key's file, which names the login too.
const (
	receiverAccount = "hq-controller"
	receiverRole    = "caddy"
	// receiverMark begins the key's file where HQ wrote it, and the login's
	// name follows.
	receiverMark = "# Set up by hq-host connect as "
)

// receiverVars is what the playbook sets the receiver up with.
type receiverVars struct {
	Program string `json:"program"`
	Account string `json:"account"`
	Keys    string `json:"keys_file"`
	Mark    string `json:"mark"`
}

// receiverKeys is the file sshd reads the account's key from.
func (m *Machine) receiverKeys() string {
	return filepath.Join(m.SSH, "authorized_keys", receiverAccount)
}

func (m *Machine) receiverVars() receiverVars {
	return receiverVars{Program: edge.Program, Account: receiverAccount, Keys: m.receiverKeys(), Mark: receiverMark}
}

// ownLogin is HQ's login to this server, as the connection name, while it is
// made.
type ownLogin struct {
	name, address, key string
	// admits is the account's file with this login, and before what the file
	// goes back to where it fails.
	admits, before string
}

// ownLogin prepares HQ's login to this server where said asks for one, and
// adds what it is to said; nil where said is of another server's.
func (c *Controller) ownLogin(ctx context.Context, operator Operator, kept map[string]project.Kept, said map[string]string) (*ownLogin, error) {
	if said["role"] != receiverRole || said["host"]+said["host_key"]+said["user"] != "" {
		return nil, nil
	}
	found, err := os.ReadFile(c.receiverKeys())
	if err != nil && !errors.Is(err, fs.ErrNotExist) {
		return nil, err
	}
	login := &ownLogin{name: said[namedRef], before: string(found)}
	marked, ours := strings.CutPrefix(login.before, receiverMark)
	holder, _, _ := strings.Cut(marked, ",")
	// The name may be another server's since: this one's was disconnected.
	if held, again := kept[holder]; ours && again && strings.Contains(marked, `from="`+held.Settings["HOST"]+`,`) {
		if login.name = cmp.Or(login.name, holder); login.name != holder {
			return nil, fmt.Errorf("HQ manages this server's Caddy as %s already. To give it another name, run sudo hq-host disconnect %[1]s first", holder)
		}
		said[namedRef] = holder
	} else if _, again := kept[login.name]; again && operator.Ask == nil {
		// Another server's new key, on stdin.
		return nil, nil
	}
	if login.name == "" {
		hostname, err := c.Command(ctx, "uname", "--nodename").Said()
		if err != nil {
			return nil, err
		}
		short, _, _ := strings.Cut(strings.TrimSpace(hostname), ".")
		login.name = strings.ToLower(short)
	}
	if !ours {
		// getent ends with 2 where it finds none.
		_, err := c.Command(ctx, "getent", "passwd", receiverAccount).Said()
		exited, ended := errors.AsType[*exec.ExitError](err)
		switch {
		case err == nil:
			return nil, fmt.Errorf("the account %s on this server was not set up by HQ, which leaves it as it is. Connect with its key by naming host, host_key, port and user, or run sudo userdel %[1]s, then this again", receiverAccount)
		case !ended || exited.ExitCode() != 2:
			return nil, fmt.Errorf("couldn't look for the account %s: %w", receiverAccount, err)
		}
		login.before = ""
	}
	if err := c.prepare(ctx, login, said); err != nil {
		return nil, err
	}
	return login, nil
}

// prepare makes login's key and reads where it signs in.
func (c *Controller) prepare(ctx context.Context, login *ownLogin, said map[string]string) error {
	config, err := RequiredConfig(c.HostConfig)
	if err != nil {
		return err
	}
	if login.address, err = c.OwnAddress(ctx, config.Address); err != nil {
		return err
	}
	hostKey, err := os.ReadFile(filepath.Join(c.SSH, "ssh_host_ed25519_key.pub"))
	if err != nil {
		return fmt.Errorf("couldn't read this server's SSH host key: %w", err)
	}
	public, private, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		return err
	}
	block, err := ssh.MarshalPrivateKey(private, "")
	if err != nil {
		return err
	}
	authorized, err := ssh.NewPublicKey(public)
	if err != nil {
		return err
	}
	login.key = string(pem.EncodeToMemory(block))
	mark := receiverMark + login.name + ", which writes this file whole.\n"
	login.before = cmp.Or(login.before, mark)
	login.admits = fmt.Sprintf("%srestrict,from=\"%s,127.0.0.1,::1\",command=\"/usr/bin/sudo -n %s \\\"$SSH_ORIGINAL_COMMAND\\\"\" %s",
		mark, login.address, edge.Program, ssh.MarshalAuthorizedKey(authorized))
	said["host"], said["user"], said["port"] = login.address, receiverAccount, cmp.Or(said["port"], "22")
	said["host_key"] = strings.TrimSpace(string(hostKey))
	return nil
}

// admit sets this server up to take login.
func (c *Controller) admit(ctx context.Context, login *ownLogin) error {
	fmt.Fprintf(c.Out, "HQ will sign in to this server at %s.\n", login.address)
	return c.setReceiver(ctx, "Caddy setup", "caddy", login.admits)
}

// withdraw puts back what the account's file admitted before login, and adds
// to err what became of it.
func (c *Controller) withdraw(ctx context.Context, login *ownLogin, err error) error {
	if failed := c.setReceiver(context.WithoutCancel(ctx), "Key removal", "caddy-"+putBackLog, login.before); failed != nil {
		return fmt.Errorf("%w. The new key could not be taken away: delete %s. %w", err, c.receiverKeys(), failed)
	}
	return fmt.Errorf("%w. The new key was taken away again", err)
}

// setReceiver applies the playbook's receiver tag, with keys as the account's
// file.
func (c *Controller) setReceiver(ctx context.Context, label, log, keys string) error {
	image, err := pinnedRunner(c.Lib)
	if err != nil {
		return err
	}
	given, err := json.Marshal(map[string]string{"receiver_keys": keys})
	if err != nil {
		return err
	}
	return c.apply(ctx, image, c.Lib, label, log, "--tags", "receiver", "--extra-vars", string(given))
}

// OwnAddress is the address this server has that HQ's own name, in address,
// leads to, so HQ knows the server by the one its devices use; else the one it
// reaches others from.
func OwnAddress(ctx context.Context, address string) (string, error) {
	held, err := net.InterfaceAddrs()
	if err != nil {
		return "", err
	}
	var own []netip.Addr
	for _, each := range held {
		if prefix, err := netip.ParsePrefix(each.String()); err == nil && !prefix.Addr().IsLoopback() {
			own = append(own, prefix.Addr())
		}
	}
	if at, err := url.Parse(address); err == nil {
		// A name that is found nowhere leaves the route's.
		found, _ := net.DefaultResolver.LookupNetIP(ctx, "ip4", at.Hostname())
		for _, each := range found {
			if slices.Contains(own, each.Unmap()) {
				return each.Unmap().String(), nil
			}
		}
	}
	if from := routedFrom(ctx); from.IsValid() {
		return from.String(), nil
	}
	return "", errors.New("couldn't find this server's own network address")
}
