package host

import (
	"context"
	"crypto/rand"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strconv"
	"time"

	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
)

// container is one container hq-host makes. Its zero value is the confined
// one: the web account with no capability and no way to gain one, a read-only
// root with a noexec scratch space, no network, an image never fetched, and
// gone when it ends. Each field names one thing its launcher adds to that,
// so what a container may do is what its declaration says.
type container struct {
	// name is what Docker's events and lists show it as, and has no default,
	// so none goes by a name Docker made up: fresh's, or a fixed one where
	// its launcher finds the last by it.
	name, image string
	// program replaces the image's entrypoint, and args follow the image.
	program string
	args    []string
	// role is what the container is for, a label an operator filters by, and
	// label marks it as one run's (ownRun.label).
	role, label string
	// limits have no default: a container declared without them is not made.
	limits limits
	// user is the account it runs as, "" the web's, and groups are added to it.
	user   string
	groups []string
	// network is the Docker network it joins, "" none. A named one is a
	// network an egress table confines, whose container asks PublicResolvers.
	network string
	mounts  []mount
	env     []string
	envFile string
	// scratch is the size of /tmp, "" as much as its memory limit lets it
	// hold, and tmpfs any other it writes to, as --tmpfs takes it.
	scratch string
	tmpfs   []string
	// background has it yield to the live app (backgroundContainer).
	background bool
	// detached has docker return once it starts, and kept has it stay when it
	// ends, until its launcher removes it. inert is made and never started,
	// for files to be copied out of it.
	detached, kept, inert bool

	// What follows takes confinement away.

	// hostNetwork is the host's own network, which reaches what the host does.
	hostNetwork bool
	// privileged is root on the host, in its process namespace.
	privileged bool
	// capabilities are the few it holds of those every other drops.
	capabilities []string
	// scratchRuns lets it run what it writes to /tmp.
	scratchRuns bool
	// imageUser runs it as the account the image names, in place of user.
	imageUser bool
	// checked runs the image's health check, every 2s for healthStart where
	// that is set, so a unit waiting on it is ready when HQ is.
	checked     bool
	healthStart time.Duration
}

// limits are the most memory a container uses, its tmpfs files included, and
// the most processes it runs, so one that runs away ends alone.
type limits struct {
	memory    string
	processes int
}

// stepLimits bound a container that runs one program over a volume, or none.
var stepLimits = limits{memory: "512m", processes: 512}

// mount is one thing a container is lent, read-only unless writable.
type mount struct {
	kind, source, target string
	writable             bool
}

// readOnly is a host file or directory to read, and writable a directory to
// write. The source must exist: docker refuses a missing one here, where
// --volume would make a directory of it.
func readOnly(source, target string) mount {
	return mount{kind: "bind", source: source, target: target}
}
func writable(source, target string) mount {
	return mount{kind: "bind", source: source, target: target, writable: true}
}

// volume is a named volume to write. One with no name is the container's own:
// docker fills it from the image, and it goes when the container does.
func volume(name, target string) mount {
	return mount{kind: "volume", source: name, target: target, writable: true}
}

func (m mount) String() string {
	spec := "type=" + m.kind
	if m.source != "" {
		spec += ",source=" + m.source
	}
	spec += ",target=" + m.target
	if !m.writable {
		spec += ",readonly"
	}
	return spec
}

// lend adds a mount, and tell what the container reads in its environment.
func (c *container) lend(mounts ...mount) { c.mounts = append(c.mounts, mounts...) }
func (c *container) tell(name, value string) {
	c.env = append(c.env, name+"="+value)
}

// HostRoots is every root this host trusts, the public ones and each its
// administrator added, as update-ca-certificates writes it.
const HostRoots = "/etc/ssl/certs/ca-certificates.crt"

// lentRoots is where a container finds them.
const lentRoots = "/run/secrets/roots.pem"

// trust gives a container that speaks TLS out the roots at path (HostRoots on
// a host) to verify by, in the variables its clients read: OpenSSL's, which
// Go and httpx2 read too, and requests', which else trusts a list of its own. A
// host with no such file leaves it the image's own.
func (c *container) trust(path string) {
	if _, err := os.Stat(path); err != nil {
		return
	}
	c.lend(readOnly(path, lentRoots))
	c.tell("SSL_CERT_FILE", lentRoots)
	c.tell("REQUESTS_CA_BUNDLE", lentRoots)
}

// lendSocket gives it the socket in the volume named source, mounted where
// the web mounts it, and tells it where under name. Connecting to a socket
// needs no write to its mount.
func (c *container) lendSocket(name, source, socket string) {
	dir := filepath.Dir(socket)
	c.lend(mount{kind: "volume", source: source, target: dir})
	c.tell(name, socket)
}

// fresh is a name for one container made for purpose, which no other has: one
// still running, or left by a launcher that was killed, never refuses it.
func fresh(purpose string) string { return "severino-hq-" + purpose + "-" + rand.Text() }

// arguments are docker's, after "docker".
func (c container) arguments() []string {
	if c.name == "" {
		panic("no name is declared for the container of " + c.image)
	}
	if c.limits.memory == "" || c.limits.processes <= 0 {
		panic("no limits are declared for the container of " + c.image)
	}
	// What runs is an image the host was given by its digest, or nothing.
	args := []string{"run", "--pull", "never"}
	if c.inert {
		args[0] = "create"
	}
	add := func(when bool, words ...string) {
		if when {
			args = append(args, words...)
		}
	}
	add(!c.kept, "--rm")
	add(c.detached, "-d")
	add(true, "--name", c.name)
	add(c.role != "", "--label", "severino-hq.role="+c.role)
	add(c.label != "", c.label)
	add(c.background, backgroundContainer...)

	account := c.user
	if account == "" {
		account = fmt.Sprintf("%d:%d", hostcore.WebUID, hostcore.WebGID)
	}
	add(!c.imageUser, "--user", account)
	for _, group := range c.groups {
		add(true, "--group-add", group)
	}
	add(c.privileged, "--privileged", "--pid", "host")
	add(!c.privileged, "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true")
	for _, capability := range c.capabilities {
		add(true, "--cap-add", capability)
	}
	add(true, "--read-only", "--memory", c.limits.memory, "--pids-limit", strconv.Itoa(c.limits.processes))
	// Its unit writes what it says to the journal, so Docker keeps the short,
	// rotated copy "docker logs" reads, whatever the host's own default is.
	add(true, "--log-driver", "local")

	switch {
	case c.hostNetwork:
		add(true, "--network", "host")
	case c.network == "":
		add(true, "--network", "none")
	default:
		add(true, "--network", c.network)
		for _, resolver := range PublicResolvers {
			add(true, "--dns", resolver)
		}
	}

	add(!c.checked, "--no-healthcheck")
	add(c.healthStart != 0, "--health-start-period", c.healthStart.String(), "--health-start-interval", "2s")

	scratch := "/tmp:"
	if c.scratch != "" {
		scratch += "size=" + c.scratch + ","
	}
	if !c.scratchRuns {
		scratch += "no"
	}
	scratch += "exec,nosuid,nodev"
	for _, tmpfs := range append([]string{scratch}, c.tmpfs...) {
		add(true, "--tmpfs", tmpfs)
	}
	for _, lent := range c.mounts {
		add(true, "--mount", lent.String())
	}
	add(c.envFile != "", "--env-file", c.envFile)
	for _, env := range c.env {
		add(true, "--env", env)
	}
	add(c.program != "", "--entrypoint", c.program)
	return append(append(args, c.image), c.args...)
}

// launch runs c until it ends, or until ctx does: killing docker's client
// leaves its container running, so it is then removed.
func (m *Machine) launch(ctx context.Context, c container, stdout, stderr io.Writer) error {
	command := m.Command(ctx, "docker", c.arguments()...)
	command.Stdout, command.Stderr = stdout, stderr
	err := command.Run()
	if ctx.Err() != nil {
		m.remove(ctx, c.name)
	}
	return err
}

// remove ends the container named or numbered name and takes its own volumes
// with it, whatever has become of ctx.
func (m *Machine) remove(ctx context.Context, name string) {
	ctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), time.Minute)
	defer cancel()
	_ = m.Command(ctx, "docker", removal(name)...).Run()
}

// removal removes containers, there or not, with the anonymous volumes docker
// made them, which it otherwise leaves on the host for good.
func removal(names ...string) []string {
	return append([]string{"rm", "--force", "--volumes"}, names...)
}
