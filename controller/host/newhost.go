package host

import (
	"bufio"
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"net"
	"os"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"github.com/joeseverino/severino-hq/controller/internal/mask"
)

// A new host is brought up by one command, `hq-host install IMAGE`, which a
// person runs with the hq-host they took out of an image whose signature they
// checked. Its security properties:
//   - Nothing unsigned runs as root. The image is a release of the repository
//     this program was built from, by digest (Source.Deployable), and root's own
//     pinned cosign finds main's signature on it before it is pulled (admit). So
//     another repository's image is refused, a branch's, and one a tag names.
//     Its runner image is held to the same (Install).
//   - On a copy of a machine `hq-host prepare` ran on, the same install asks no
//     registry (prepared). What it trusts is root's own record on this disk of
//     the digests root verified, and that Docker holds each by its digest. A
//     record another account owns or may write is refused, and an image it does
//     not name, or Docker does not hold, is verified and pulled as any is.
//   - No two copies share a key: prepare makes none and refuses a machine that
//     holds one, and the machine prepared never installs from its own record.
//   - An image built before the release this host runs is refused, even for a
//     person at a terminal: only `hq-host deploy` goes back.
//   - No secret is in an argument, a variable, a log or a web page. The signing
//     key and the sealing seed are made here. The operator's password is read
//     with no echo, from stdin, or from a copy's answers, which root alone
//     reads and which are removed once HQ has its operator (InstallPrepared).
//     It goes to HQ on one program's stdin (firstOperator), which HQ takes
//     only while it has no operator.
//   - HQ listens on loopback alone. What answers for it is Tailscale's serve,
//     to the tailnet and never the internet, or the person's own proxy on this
//     machine.
//   - Whose devices HQ answers is the tailnet's, or the network the person
//     names (admits.go).
//   - Until every prerequisite holds, nothing on the host is changed.

// tailscaleProxy is where Tailscale's serve forwards to for HQ, as its own
// status says it.
const tailscaleProxy = "http://" + WebPort

// Place is where HQ is to be reached, as the command says it: "" for the
// answer the person is asked for.
type Place struct {
	// Address is where a proxy of the person's own serves HQ.
	Address string
	// Networks is whose devices HQ answers there.
	Networks string
}

// InstallImage makes this host one that runs image: it checks what HQ needs of
// the machine, verifies and pulls the image, says HQ's address in host.json,
// makes the keys and records the release, then installs it as every install does
// (Install), has Tailscale serve it and has HQ make its first operator.
//
// Run again it changes nothing, and goes on from where one was cut off. On a
// host that runs another release it is a deploy of image that only goes
// forward.
func (d *Deployer) InstallImage(ctx context.Context, image string, place Place, person Operator) error {
	if _, err := d.Source.Deployable(image); err != nil {
		return err
	}
	runs, err := d.recorded()
	first := errors.Is(err, fs.ErrNotExist)
	if err != nil && !first {
		return err
	}
	if !first && runs != image {
		d.Forward = true
		return d.Deploy(ctx, image, "", nil)
	}
	at, err := d.settle(ctx, first, place, person)
	if err != nil {
		return err
	}
	var who *account
	if first {
		if who, err = person.account(ctx, d.Out); err != nil {
			return err
		}
	}
	// The verifier the signature is checked with is among them.
	if err := d.Programs(ctx); err != nil {
		return err
	}
	stage, _, err := d.admit(ctx, image, given{terminal: true})
	defer os.RemoveAll(stage)
	if err != nil {
		return err
	}
	if err := d.pull(ctx, image); err != nil {
		return err
	}
	if err := d.arrive(ctx, image, at.Place); err != nil {
		return err
	}
	if err := d.Install(ctx); err != nil {
		// What cancelled the install does not cancel this.
		if ctx := context.WithoutCancel(ctx); first && !d.healthy(ctx) {
			err = errors.Join(err, d.withdraw(ctx))
		}
		return err
	}
	if !d.healthy(ctx) {
		return fmt.Errorf("HQ is installed and does not answer its health check; 'journalctl -u %s' says why", hostcore.WebUnit)
	}
	if first {
		// Skipped until it is set up, which only a start has systemd find and
		// HQ read.
		if err := d.run(ctx, "systemctl", "start", BackupUnit); err != nil {
			return err
		}
	}
	if err := d.serve(ctx, at); err != nil {
		return fmt.Errorf("HQ is installed and healthy, and Tailscale does not serve it: %w", err)
	}
	if err := d.firstOperator(ctx, person, who); err != nil {
		return fmt.Errorf("HQ is installed and healthy, and has no operator yet: %w", err)
	}
	fmt.Fprintf(d.Out, "HQ is healthy. Open %s\n", at.Address)
	return nil
}

// arrive puts in place what every install starts from: host.json, the image's
// tree, the accounts and directories its units name, the controller's sealing
// key, whose public half HQ reads only as it starts, and the release's record.
func (d *Deployer) arrive(ctx context.Context, image string, at Place) error {
	if _, err := os.Lstat(d.HostConfig); errors.Is(err, fs.ErrNotExist) {
		settings := Settings{timeZoneEnv: d.timeZone(ctx)}
		if at.Networks != "" {
			settings[networksEnv] = at.Networks
		}
		data, err := json.Marshal(Config{Address: at.Address, Settings: settings})
		if err != nil {
			return err
		}
		if err := d.configured(append(data, '\n')); err != nil {
			return err
		}
	}
	if err := d.Sync(ctx, image); err != nil {
		return err
	}
	if err := d.preinstall(ctx, d.Lib); err != nil {
		return err
	}
	if err := d.prepareSeal(); err != nil {
		return err
	}
	return d.Record(image)
}

// withdraw stops what a first install that never served started, and forgets
// its release, so the next install is a first one of whichever image it names.
func (d *Deployer) withdraw(ctx context.Context) error {
	up, err := d.up(ctx)
	if len(up) > 0 {
		err = errors.Join(err, d.run(ctx, "systemctl", append([]string{"stop"}, up...)...))
	}
	return errors.Join(err, os.Remove(d.ReleasePath()))
}

// healthy is whether HQ answers its own health check, as Docker last asked it.
func (d *Deployer) healthy(ctx context.Context) bool {
	docker := func(ctx context.Context, args ...string) *hostcore.Cmd { return d.Command(ctx, "docker", args...) }
	return hostcore.Health(ctx, docker, hostcore.Container) == "healthy"
}

// reached is where HQ is reached, and whether Tailscale on this machine serves
// it there.
type reached struct {
	Place
	served bool
}

// page is where the page of the docs named name is read.
func (d *Deployer) page(name string) string {
	return "https://github.com/" + string(d.Source) + "/blob/main/docs/" + name + ".md"
}

// serve has Tailscale serve HQ to the tailnet, which takes back a Funnel at the
// same name, or says what the person's own proxy is to do.
func (d *Deployer) serve(ctx context.Context, at reached) error {
	if !at.served {
		fmt.Fprintf(d.Out, "Have your proxy on this machine forward %s to %s, as %s says.\n", at.Address, tailscaleProxy, d.page("Install-Without-Tailscale"))
		return nil
	}
	ctx, cancel := context.WithTimeout(ctx, time.Minute)
	defer cancel()
	if err := d.run(ctx, "tailscale", "serve", "--bg", tailscaleProxy); err != nil {
		return err
	}
	fmt.Fprintln(d.Out, "Tailscale serves it to your tailnet alone.")
	return nil
}

// settle checks everything HQ needs of the machine, naming all that is missing
// together, and settles HQ's address: the one given, else host.json's, else
// the person's answer, Enter taking the name Tailscale gives this machine. At
// an address of the person's own it settles whose devices HQ answers too.
func (d *Deployer) settle(ctx context.Context, first bool, given Place, person Operator) (reached, error) {
	has, missing := d.prerequisites(ctx, first)
	config, err := LoadConfig(d.HostConfig)
	_, unwritten := os.Lstat(d.HostConfig)
	switch at := cmp.Or(given.Address, config.Address); {
	case err != nil:
		missing = append(missing, err.Error())
	case unwritten == nil && config.Address == "":
		missing = append(missing, d.HostConfig+` names no address: add "address": "https://hq.example.com", with HQ's own name`)
	case config.Address != "" && at != config.Address:
		missing = append(missing, fmt.Sprintf("HQ is at %s here: leave --address out, or change it in a copy of %s and run hq-host install --config on that", config.Address, d.HostConfig))
	case at != "":
		if err := checkAddress(&Config{Address: at}); err != nil {
			missing = append(missing, err.Error())
		}
	}
	if given.Networks != "" {
		if _, err := networks(given.Networks); err != nil {
			missing = append(missing, err.Error())
		} else if held := cmp.Or(config.Settings[networksEnv], tailnetNetworks()); unwritten == nil && widened(held, given.Networks) != held {
			missing = append(missing, fmt.Sprintf("HQ lets in %s here: leave --network out, and run hq-host install --network %s to let that in too", held, given.Networks))
		}
	}
	at := reached{Address: cmp.Or(given.Address, config.Address), Networks: given.Networks}
	tailnet := ""
	switch {
	// Another name than Tailscale's is a proxy's to serve.
	case given.Address == "" && (at.Address == "" || strings.HasSuffix(at.Address, ".ts.net")):
		var lacks []string
		tailnet, lacks = d.tailnet(ctx)
		if missing = append(missing, lacks...); len(lacks) == 0 {
			has = append(has, "Tailscale up")
		}
	case unwritten != nil && given.Networks == "" && person.Ask == nil && !d.OnTailnet():
		missing = append(missing, "it is on no tailnet, so no device could open HQ: name the network yours are on with --network, such as --network "+d.network(ctx))
	}
	if err := d.suits(has, missing); err != nil {
		return reached{}, err
	}
	if at.Address == "" && person.Ask != nil {
		answer, err := person.Ask(ctx, "HQ's address ["+tailnet+"]: ", false)
		if err != nil {
			return reached{}, err
		}
		at.Address = strings.TrimSpace(answer)
	}
	at.Address = cmp.Or(at.Address, tailnet)
	at.served = at.Address == tailnet
	if err := checkAddress(&Config{Address: at.Address}); err != nil {
		return reached{}, err
	}
	if unwritten != nil && !at.served && at.Networks == "" && person.Ask != nil {
		if at.Networks, err = d.askNetworks(ctx, person); err != nil {
			return reached{}, err
		}
	}
	return at, nil
}

// suits says what the machine is, or refuses it with all it lacks.
func (d *Deployer) suits(has, missing []string) error {
	if len(missing) > 0 {
		return fmt.Errorf("this machine is not ready for HQ, and nothing was changed:\n  - %s", strings.Join(missing, "\n  - "))
	}
	fmt.Fprintf(d.Out, "This machine: %s. Ready.\n", strings.Join(has, ", "))
	return nil
}

// The oldest systemd that makes the signer's locked accounts (u! in
// sysusers.d(5)), and the oldest kernel that keeps a tmpfs out of swap
// (noswap, tmpfs(5)), which the credential mount asks for.
const oldestSystemd = 257

var oldestKernel = []int{6, 4}

var (
	systemdNamed = regexp.MustCompile(`^systemd (\d+)`)
	kernelNamed  = regexp.MustCompile(`^(\d+)\.(\d+)`)
)

// versionIn is the numbers pattern finds in text, none where it finds none.
func versionIn(text string, pattern *regexp.Regexp) (version []int) {
	for _, group := range slices.Concat([]string{}, pattern.FindStringSubmatch(text)) {
		if part, err := strconv.Atoi(group); err == nil {
			version = append(version, part)
		}
	}
	return version
}

// prerequisites is what the machine is, in a few words, and what HQ needs of
// it that it lacks, each with the one thing that puts it right. first is that
// HQ is not on it yet, so nothing of HQ's holds its port.
func (d *Deployer) prerequisites(ctx context.Context, first bool) (has, missing []string) {
	const (
		distributions = "use Debian 13 or Ubuntu 26.04"
		engine        = "install Docker Engine by https://docs.docker.com/engine/install/"
	)
	said, _ := d.Command(ctx, "systemctl", "--version").Said()
	switch systemd := versionIn(said, systemdNamed); {
	case len(systemd) == 0:
		missing = append(missing, "it runs no systemd: "+distributions)
	case systemd[0] < oldestSystemd:
		missing = append(missing, fmt.Sprintf("its systemd is %d, and HQ needs %d or later: %s", systemd[0], oldestSystemd, distributions))
	default:
		has = append(has, fmt.Sprintf("systemd %d", systemd[0]))
	}

	var docker struct {
		ServerVersion, Architecture, KernelVersion string
		SecurityOptions                            []string
	}
	info, err := d.Command(ctx, "docker", "info", "--format", "{{json .}}").Said()
	if err == nil {
		err = json.Unmarshal([]byte(info), &docker)
	}
	if err != nil || docker.ServerVersion == "" {
		missing = append(missing, "Docker does not answer: "+engine)
	} else {
		has = append(has, "Docker "+docker.ServerVersion)
		if unit, err := d.unit(ctx, "docker.service"); err != nil || unit.LoadState != "loaded" {
			missing = append(missing, "its Docker is not run by docker.service, as one from a snap is not: remove it and "+engine)
		}
		if docker.Architecture != "x86_64" {
			missing = append(missing, "its processor is "+docker.Architecture+", and HQ's image is built for x86-64 alone: use an x86-64 server")
		}
		if slices.Compare(versionIn(docker.KernelVersion, kernelNamed), oldestKernel) < 0 {
			missing = append(missing, fmt.Sprintf("its kernel is %s, and HQ needs %d.%d or later: %s", docker.KernelVersion, oldestKernel[0], oldestKernel[1], distributions))
		}
		if slices.ContainsFunc(docker.SecurityOptions, func(option string) bool {
			return strings.HasPrefix(option, "name=rootless") || strings.HasPrefix(option, "name=userns")
		}) {
			missing = append(missing, "its Docker gives containers other accounts than the host's, so HQ could not read its own files: disable rootless mode, or userns-remap in /etc/docker/daemon.json")
		}
	}

	if _, err := d.Command(ctx, "python3", "--version").Said(); err != nil {
		missing = append(missing, "it has no python3, which its setup runs on: sudo apt install python3")
	}
	if free, _, err := hostcore.Statfs(d.FreeOn); err == nil && free < d.FreeBytes {
		missing = append(missing, fmt.Sprintf("%d MiB are free on %s, and HQ needs %d: free some", free>>20, d.FreeOn, d.FreeBytes>>20))
	} else if err == nil {
		has = append(has, fmt.Sprintf("%d GB free", free/1e9))
	}
	if first {
		if held, err := new(net.ListenConfig).Listen(ctx, "tcp", d.Port); err != nil {
			missing = append(missing, fmt.Sprintf("another program has %s, which HQ listens on: stop it (sudo ss -ltnp names it)", d.Port))
		} else {
			_ = held.Close()
		}
	}
	return has, missing
}

// timeZone is the machine's own, UTC where it says none.
func (d *Deployer) timeZone(ctx context.Context) string {
	said, err := d.Command(ctx, "timedatectl", "show", "--property=Timezone", "--value").Said()
	if zone := strings.TrimSpace(said); err == nil && zone != "" {
		return zone
	}
	return "UTC"
}

// network is the network this machine is on, or an example of one.
func (d *Deployer) network(ctx context.Context) string {
	return cmp.Or(d.Local(ctx), "10.0.0.0/24")
}

// tailnet is the address Tailscale gives this machine, and what it lacks to
// serve HQ there.
func (d *Deployer) tailnet(ctx context.Context) (address string, missing []string) {
	const own = ", or give the address your own proxy serves with --address"
	var status struct {
		BackendState string
		Self         *struct{ DNSName string }
		CertDomains  []string
	}
	said, err := d.Command(ctx, "tailscale", "status", "--json", "--peers=false").Said()
	if err == nil {
		err = json.Unmarshal([]byte(said), &status)
	}
	if err != nil || status.BackendState != "Running" || status.Self == nil {
		return "", []string{fmt.Sprintf(`it is on no tailnet, which leaves two ways to reach HQ:
      with Tailscale, which lets in your tailnet: install it by https://tailscale.com/download/linux and run sudo tailscale up
      without it, at a name of yours, from a network you name: add --address https://hq.example.com --network %s, as %s says`, d.network(ctx), d.page("Install-Without-Tailscale"))}
	}
	name := strings.TrimSuffix(status.Self.DNSName, ".")
	address = "https://" + name
	if !slices.Contains(status.CertDomains, name) {
		missing = append(missing, "its tailnet gives it no HTTPS certificate: enable MagicDNS and HTTPS Certificates at https://login.tailscale.com/admin/dns"+own)
	}
	var serves struct {
		TCP map[string]struct{ TCPForward string }
		Web map[string]struct {
			Handlers map[string]struct{ Proxy string }
		}
	}
	said, err = d.Command(ctx, "tailscale", "serve", "status", "--json").Said()
	if err == nil {
		err = json.Unmarshal([]byte(said), &serves)
	}
	// Another app at the name, whatever its path, would share HQ's origin.
	another := err != nil || serves.TCP["443"].TCPForward != ""
	for path, handler := range serves.Web[name+":443"].Handlers {
		another = another || path != "/" || handler.Proxy != tailscaleProxy
	}
	if another {
		missing = append(missing, "Tailscale serves something else at "+address+", as tailscale serve status shows: stop it with sudo tailscale serve --https=443 off"+own)
	}
	return address, missing
}

// account is HQ's first operator, as the person says it.
type account struct {
	Name     string `json:"name"`
	Password string `json:"password"`
}

// account asks for HQ's first operator, saying on out what it asks again for.
// A pipe holds the name and the password, a line each.
func (o Operator) account(ctx context.Context, out io.Writer) (*account, error) {
	who := &account{}
	if o.Ask == nil {
		lines := bufio.NewScanner(o.Piped)
		for _, line := range []*string{&who.Name, &who.Password} {
			if lines.Scan() {
				*line = lines.Text()
			}
		}
		mask.Learn(who.Password)
		if who.Name == "" || who.Password == "" {
			return nil, errors.New("run this at a terminal, where it asks for your name and password, or give the two on stdin, a line each")
		}
		return who, nil
	}
	for {
		var again string
		for _, each := range []struct {
			question string
			hidden   bool
			answer   *string
		}{{"Your name in HQ: ", false, &who.Name}, {"Password: ", true, &who.Password}, {"Password again: ", true, &again}} {
			answer, err := o.Ask(ctx, each.question, each.hidden)
			if err != nil {
				return nil, err
			}
			*each.answer = strings.TrimRight(answer, "\r\n")
			if each.hidden {
				mask.Learn(*each.answer)
			}
		}
		if who.Password == again {
			return who, nil
		}
		fmt.Fprintln(out, "The two passwords differ.")
	}
}

// firstOperator has HQ make who its first operator, asking the person again
// for what HQ refuses, and changes nothing where HQ has one. The password is on
// the stdin of one program in HQ's container, and nowhere else.
func (d *Deployer) firstOperator(ctx context.Context, person Operator, who *account) error {
	for {
		var sent []byte
		if who != nil {
			var err error
			if sent, err = json.Marshal(who); err != nil { //nolint:gosec // G117: it is what HQ is handed, on one program's stdin
				return err
			}
		}
		command := d.Command(ctx, "docker", "exec", "--interactive", hostcore.Container, "python", "manage.py", "first_operator")
		hostcore.Feed(command.Cmd, sent)
		said, err := command.Said()
		if err != nil {
			return err
		}
		var answer struct {
			Needed  *bool    `json:"needed"`
			Refused []string `json:"refused"`
		}
		if err := json.Unmarshal([]byte(said), &answer); err != nil || answer.Needed == nil {
			return errors.New("HQ did not say whether it has one")
		}
		if !*answer.Needed {
			return nil
		}
		for _, why := range answer.Refused {
			fmt.Fprintln(d.Out, why)
		}
		if who, err = person.account(ctx, d.Out); err != nil {
			return err
		}
	}
}
