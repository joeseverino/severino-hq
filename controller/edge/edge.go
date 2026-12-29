// Package edge is the receiver on a server whose Caddy HQ manages: HQ's
// controller deploys certificates to it and has it load its sites over SSH.
// It is also the wire the two share: the version, the operation names, the
// answers and the certificate bundle.
//
// The receiver runs as root. The controller's key has the forced command
// deploy/targets/severino-hq-edge-dispatch, which hands the client's command
// to it through sudo as one argument, so what it trusts is fixed here:
//
//   - It takes exactly one argument, the operation, matched whole against
//     Operations. Anything else is refused with exit 126 before anything is
//     read or started. CheckSites is two arguments, which the dispatcher
//     cannot hand it, and reads a folder with its caller's own rights.
//   - It reads standard input only for deploy and sites:apply, at
//     most MaxBody bytes. A deploy body is a Bundle of exactly fullchain.pem and
//     privkey.pem, both regular files, whose key is the leaf's and whose leaf
//     has not expired.
//   - sites:apply takes no Caddy text from its caller. The repository and this
//     machine's folder in it are named by SourceFile, which only root may
//     write, and the text is what its default branch holds, at one commit
//     signed by a key root put in SSHKeys or PGPKeys: a git host's own word
//     holds for any person's key. Its body is a SitesRequest: a token, which
//     reaches git in its environment and no answer, error or argument, the name of
//     what a person approved, and the one site that must answer. Every line of
//     sites.caddy passes ReadSites, so it can only forward a name to a port, and
//     what merges there unreviewed can only add one: a line that goes or
//     changes, or opens a port otherwise than it stood, waits (Loses). A site forwarded to Caddy's own admin
//     endpoint is answered 403: on a loopback address it takes only a request
//     for that address (checkHost in Caddy's admin.go), and reverse_proxy
//     passes the site's name on. On a Unix socket no line can name it. A
//     snippet that rewrites Host or forwards to a Unix address, or an admin
//     endpoint on every interface, would undo that. A changed Caddyfile, which
//     can do anything Caddy can, waits too. An approval names those bytes and
//     lines (Approval), whatever commit holds them. It is HQ's word: a
//     controller that lies about it still loads only what the branch holds.
//   - It fetches over HTTPS alone, follows no redirect and reads no proxy from
//     its environment. It asks each name Caddy's configuration serves of this
//     machine's own loopback, whatever address the name has, and verifies the
//     certificate it is shown.
//   - Outside Checkout it writes only the two certificate files, the Caddyfile
//     and sites.caddy, each put in place whole through atomicfile with its
//     owner and mode set before the rename. One operation writes at a time
//     (LockFile). A failed reload, or a site that stops answering, restores
//     what stood, an absent file as absent. What the two Caddy files replaced
//     is kept beside them (mark) until the new ones are judged, so the next
//     operation that writes undoes one cut off in between. Root owns each; the
//     private key is also readable by the group a host gives its directory
//     (keyAccess), and by no other account.
//   - Besides what it installs it reads only whether the machine waits on a
//     restart: the flag at RebootRequired and its package list, which are
//     world-readable, through hostcore.ReadReboot.
//   - What Caddy says of a file it refuses leaves the machine as which of its
//     commands failed and at which line, since the rest may quote a secret.
//   - Whether Caddy runs is Docker's word, and a Docker that does not answer
//     fails the operation. Where Caddy does not run, deploy checks the pair the
//     same way and leaves out only the reload.
//   - It starts docker, systemctl, busctl, git and gpg only through Command, with root's
//     own environment and standard input closed.
package edge

import (
	"bytes"
	"context"
	"crypto/x509"
	"encoding/json"
	"encoding/json/jsontext"
	jsonv2 "encoding/json/v2"
	"errors"
	"fmt"
	"github.com/joeseverino/severino-hq/controller/internal/born"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"io"
	"io/fs"
	"net"
	"os"
	"os/exec"
	"os/user"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/joeseverino/severino-hq/controller/internal/atomicfile"
	"github.com/joeseverino/severino-hq/controller/internal/bounded"
	"github.com/joeseverino/severino-hq/controller/internal/flock"
)

// Version moves whenever the receiver's code does (lint:edge-version), and one
// that moves on main is released (.github/workflows/hq-edge.yml). Every JSON
// answer carries it, so a receiver older than HQ needs reads as one.
const Version = "11"

// Needed is the oldest version that answers what the controller asks: it moves
// to Version with a change either side has to understand, and with no other, so
// a server is updated only where it has to be.
const Needed = "8"

// NeededElsewhere is the oldest that takes a server's files from a git host
// other than GitHub, by a key the server keeps (SSHKeys).
const NeededElsewhere = "9"

// NeededToWeigh is the oldest that names what a load waits for by the lines it
// loses (Approval). One before names the Caddyfile alone.
const NeededToWeigh = "11"

// Redeploy is what to do about a receiver older than needed, worded once for
// every finding that names one.
func Redeploy(needed string) string {
	return "install the receiver of release hq-edge-v" + needed + " or later"
}

// The operations a receiver answers.
const (
	OperationVersion   = "version"
	OperationPreflight = "preflight"
	OperationSnapshot  = "snapshot"
	OperationPerimeter = "perimeter"
	// OperationReboot is whether the machine waits on a restart, as
	// hostcore.RebootReading; an edge older than version 5 refuses it.
	OperationReboot       = "reboot"
	OperationRoutes       = "routes"
	OperationSitesApply   = "sites:apply"
	OperationDeploy       = "deploy"
	OperationCertificates = "certificates"
)

// MaxBody bounds what an operation reads on standard input: a certificate
// bundle is a few kilobytes.
const MaxBody = 1 << 20

// refused is the exit status of an operation the edge does not answer.
const refused = 126

// The container Caddy runs in, where it reads its config from inside it, and
// where files are validated there first.
const (
	caddyContainer = "caddy"
	configDir      = "/etc/caddy"
	candidateDir   = "/tmp"
	caddyfile      = configDir + "/" + CaddyfileName
)

// Receiver is one edge's paths and programs; every one is a field so a test
// can relocate the whole edge.
type Receiver struct {
	// CertDir holds the certificate Caddy serves, fullchain.pem and privkey.pem.
	CertDir string
	// Caddyfile and SitesFile are what sites:apply installs, in the directory
	// Caddy's container reads its config from.
	Caddyfile, SitesFile string
	// SourceFile names the repository and folder those two come from, SSHKeys
	// the allowed signers and PGPKeys the OpenPGP keys whose commits are taken,
	// Checkout where one is fetched, gone when the run ends, and LockFile keeps
	// one operation writing at a time.
	SourceFile, SSHKeys, PGPKeys, Checkout, LockFile string
	// Roots are the authorities a site's certificate is verified by, the
	// machine's own where nil, Port is where Caddy serves, and SiteWait how
	// long a site that must answer is asked again.
	Roots    *x509.CertPool
	Port     string
	SiteWait time.Duration
	// UID and GID own what the receiver installs, but for the private key's
	// group (keyAccess).
	UID, GID int
	// Group is the machine's group by its id.
	Group func(gid string) (*user.Group, error)
	// Command is a program with root's environment and no input.
	Command func(ctx context.Context, name string, args ...string) *hostcore.Cmd
	// RebootRequired is the flag an update leaves when it waits on a restart
	// (hostcore.RebootRequired), and Born when a file was created
	// (born.At).
	RebootRequired string
	Born           func(path string) (time.Time, error)
	// Now is the clock an expiry and a reading are judged by.
	Now func() time.Time
	// Addresses are this machine's interface addresses.
	Addresses func() ([]net.Addr, error)
}

// Defaults is the receiver an edge runs: Caddy's directories under
// /opt/apps/caddy, root's files, root's environment. It reads nothing of its
// caller's environment.
func Defaults() Receiver {
	return Receiver{
		CertDir:    "/opt/apps/caddy/certs",
		Caddyfile:  "/opt/apps/caddy/conf/" + CaddyfileName,
		SitesFile:  "/opt/apps/caddy/conf/" + SitesName,
		SourceFile: "/etc/severino-hq-edge.json",
		LockFile:   "/run/severino-hq-edge.lock",
		SSHKeys:    "/etc/severino-hq-edge.allowed_signers",
		PGPKeys:    "/etc/severino-hq-edge.asc",
		Checkout:   "/var/lib/severino-hq-edge",
		Port:       "443",
		SiteWait:   20 * time.Second,
		UID:        0,
		GID:        0,
		Group:      user.LookupGroupId,
		Command: func(ctx context.Context, name string, args ...string) *hostcore.Cmd {
			return &hostcore.Cmd{Cmd: hostcore.Process(ctx, hostcore.RootEnvironment(), name, args...)}
		},
		RebootRequired: hostcore.RebootRequired,
		Born:           born.At,
		Now:            time.Now,
		Addresses:      net.InterfaceAddrs,
	}
}

// failure is a refusal with the exit status it ends the run with.
type failure struct {
	message string
	code    int
}

func (f *failure) Error() string { return f.message }

func refuse(format string, args ...any) error {
	return &failure{message: fmt.Sprintf(format, args...), code: 1}
}

// Run answers one invocation and is its exit status.
func (r Receiver) Run(ctx context.Context, args []string, stdin io.Reader, stdout, stderr io.Writer) int {
	err := r.answer(ctx, args, stdin, stdout, stderr)
	var stopped *failure
	var exited *exec.ExitError
	switch {
	case err == nil:
		return 0
	case errors.As(err, &stopped):
		fmt.Fprintln(stderr, err)
		return stopped.code
	case errors.As(err, &exited):
		// The program said why on the stderr it was handed.
		return exited.ExitCode()
	default:
		fmt.Fprintln(stderr, err)
		return 1
	}
}

// Operations is every operation the receiver answers.
func Operations() []string {
	return []string{
		OperationVersion, OperationPreflight, OperationSnapshot, OperationPerimeter, OperationReboot,
		OperationRoutes, OperationSitesApply, OperationDeploy, OperationCertificates,
	}
}

func (r Receiver) answer(ctx context.Context, args []string, stdin io.Reader, stdout, stderr io.Writer) error {
	if len(args) == 2 && args[0] == CheckSites {
		return checkFolder(args[1])
	}
	operation := ""
	if len(args) > 0 {
		operation = args[0]
	}
	if len(args) > 1 || !slices.Contains(Operations(), operation) {
		// The operation and the version, so a stale edge reads as one.
		return &failure{code: refused, message: fmt.Sprintf("Severino HQ edge target v%s does not implement %q.\n"+
			"If the controller expects it, this target is older than the controller.", Version, strings.Join(args, " "))}
	}
	switch operation {
	case OperationVersion:
		_, err := fmt.Fprintln(stdout, Version)
		return err
	case OperationPreflight:
		return r.preflight(ctx, stdout)
	case OperationSnapshot:
		return r.snapshot(stdout)
	case OperationPerimeter:
		return r.perimeter(ctx, stdout)
	case OperationReboot:
		return r.reboot(ctx, stdout, stderr)
	case OperationRoutes:
		return r.routes(ctx, stdout, stderr)
	case OperationCertificates:
		return r.certificates(ctx, stdout, stderr)
	case OperationSitesApply:
		return r.applySites(ctx, stdin, stdout)
	default: // OperationDeploy
		body, err := readBody(stdin)
		if err != nil {
			return err
		}
		return r.deploy(ctx, body, stdout, stderr)
	}
}

func readBody(stdin io.Reader) ([]byte, error) {
	return bounded.Read(stdin, MaxBody, refuse("Refusing: the body is larger than %d bytes.", MaxBody))
}

// docker runs one docker command, its output passed through.
func (r Receiver) docker(ctx context.Context, stdout, stderr io.Writer, args ...string) error {
	command := r.Command(ctx, "docker", args...)
	command.Stdout, command.Stderr = stdout, stderr
	return command.Run()
}

// dockerOutput is one docker command's standard output.
func (r Receiver) dockerOutput(ctx context.Context, stderr io.Writer, args ...string) ([]byte, error) {
	var out bytes.Buffer
	err := r.docker(ctx, &out, stderr, args...)
	return out.Bytes(), err
}

// Caddy is whether this server's Caddy runs: the whole answer to preflight, and
// how the answer to routes begins.
type Caddy struct {
	Version string `json:"version"`
	// Running is false for a Caddy that has yet to start as for one that was
	// stopped: either can be given its certificate.
	Running bool `json:"running"`
}

// Files is what git names the content of each of a server's two files, "" for
// one that is not there.
type Files struct {
	Caddyfile string `json:"caddyfile"`
	Sites     string `json:"sites"`
}

// Routes is Caddy and, where it runs, its adapted configuration, whose own
// members stand beside these. It is told whole and read by HQ, so the part
// likely to change stays off a server that takes a root install.
type Routes struct {
	Caddy
	// Installed is left out while a load of the files is not judged yet.
	Installed *Files         `json:"installed,omitempty"`
	Config    jsontext.Value `json:",embed"`
}

// state asks Docker, whose list leaves out a container that does not exist and
// fails only where Docker cannot answer.
func (r Receiver) state(ctx context.Context) (Caddy, error) {
	var said bytes.Buffer
	out, err := r.dockerOutput(ctx, &said, "ps", "--quiet", "--filter", "name=^"+caddyContainer+"$", "--filter", "status=running")
	if err != nil {
		return Caddy{}, refuse("Docker did not say whether Caddy is running: %v: %s", err, bytes.TrimSpace(said.Bytes()))
	}
	return Caddy{Version: Version, Running: len(bytes.TrimSpace(out)) != 0}, nil
}

// preflight is whether this server can be given its certificate and its sites.
// One with no pair is a server HQ gives no certificate, whose Caddy serves its
// own, until a deploy installs the first. Half a pair, or an empty file, is refused.
func (r Receiver) preflight(ctx context.Context, stdout io.Writer) error {
	state, err := r.state(ctx)
	if err != nil {
		return err
	}
	if state.Running {
		fullchain, chainErr := standing(filepath.Join(r.CertDir, Fullchain))
		privateKey, keyErr := standing(filepath.Join(r.CertDir, PrivateKey))
		if err := errors.Join(chainErr, keyErr); err != nil {
			return err
		}
		if (fullchain != nil || privateKey != nil) && (len(fullchain) == 0 || len(privateKey) == 0) {
			return refuse("%s and %s must both be there with something in them, or neither.", filepath.Join(r.CertDir, Fullchain), PrivateKey)
		}
	}
	return json.NewEncoder(stdout).Encode(state)
}

func (r Receiver) routes(ctx context.Context, stdout, stderr io.Writer) error {
	state, err := r.state(ctx)
	if err != nil {
		return err
	}
	answer := Routes{Caddy: state}
	stood, err := r.standing()
	if err != nil {
		return err
	}
	replaced, err := standing(r.mark())
	if err != nil {
		return err
	}
	if replaced == nil {
		answer.Installed = new(stood.blobs())
	}
	if state.Running {
		if answer.Config, err = r.dockerOutput(ctx, stderr, "exec", caddyContainer, "caddy", "adapt", "--config", caddyfile); err != nil {
			return err
		}
	}
	return jsonv2.MarshalWrite(stdout, answer)
}

// snapshot is the installed pair as a Bundle, the rollback a deploy keeps, and
// nothing where no pair is installed.
func (r Receiver) snapshot(stdout io.Writer) error {
	fullchain, err := standing(filepath.Join(r.CertDir, Fullchain))
	if err != nil {
		return err
	}
	privateKey, err := standing(filepath.Join(r.CertDir, PrivateKey))
	if err != nil || fullchain == nil || privateKey == nil {
		return err
	}
	_, err = stdout.Write(Bundle(fullchain, privateKey))
	return err
}

// leafPEM is the first certificate in data and nothing else: no chain, no key.
func leafPEM(data []byte) ([]byte, error) {
	leaf, err := FirstCertificate(data)
	if err != nil {
		return nil, refuse("the certificate does not parse: %v", err)
	}
	return pemEncode(leaf.Raw), nil
}

// loadedFile is a certificate path in the config Caddy adapts.
var loadedFile = regexp.MustCompile(`"certificate":"(/[^"]*)"`)

// certificates is the leaf of every certificate file Caddy loads, one after
// another, so one the operator's Caddyfile loads beside the deployed one is
// reported too. Each is read inside the container, where its path means
// something.
func (r Receiver) certificates(ctx context.Context, stdout, stderr io.Writer) error {
	config, err := r.dockerOutput(ctx, stderr, "exec", caddyContainer, "caddy", "adapt", "--config", caddyfile)
	if err != nil {
		return err
	}
	paths := []string{}
	for _, match := range loadedFile.FindAllSubmatch(config, -1) {
		paths = append(paths, string(match[1]))
	}
	slices.Sort(paths)
	paths = slices.Compact(paths)
	if len(paths) == 0 {
		return refuse("Caddy loads no certificate from a file.")
	}
	var leaves bytes.Buffer
	for _, path := range paths {
		data, err := r.dockerOutput(ctx, stderr, "exec", caddyContainer, "cat", path)
		if err != nil {
			return err
		}
		leaf, err := leafPEM(data)
		if err != nil {
			return err
		}
		leaves.Write(leaf)
	}
	_, err = stdout.Write(leaves.Bytes())
	return err
}

// stage copies files to where Caddy's container has them checked, readable by
// whichever account Caddy runs as there.
func (r Receiver) stage(ctx context.Context, stdout, stderr io.Writer, files ...tarFile) error {
	copyIn := r.Command(ctx, "docker", "exec", "-i", caddyContainer, "tar", "-x", "-C", candidateDir)
	hostcore.Feed(copyIn.Cmd, archive(0o644, files...))
	copyIn.Stdout, copyIn.Stderr = stdout, stderr
	return copyIn.Run()
}

// standing is what is installed at path, nil before a first install.
func standing(path string) ([]byte, error) {
	data, err := os.ReadFile(path)
	if errors.Is(err, fs.ErrNotExist) {
		return nil, nil
	}
	return data, err
}

// deploy installs a certificate and its key and has a Caddy that runs load
// them, putting back what stood when it does not. A key that is not the leaf's, or
// a leaf already expired, is refused before anything is written: either would
// reload without complaint and be served until a browser objected.
func (r Receiver) deploy(ctx context.Context, body []byte, stdout, stderr io.Writer) error {
	fullchain, privateKey, err := ReadBundle(body)
	if err != nil {
		return refuse("Refusing: %v.", err)
	}
	leaf, err := Pair(fullchain, privateKey)
	switch {
	case errors.Is(err, ErrKeyMismatch):
		return refuse("Refusing: the private key does not match the certificate.")
	case err != nil:
		return refuse("Refusing: %v.", strings.ReplaceAll(err.Error(), "\n", ": "))
	case !r.Now().Before(leaf.NotAfter):
		return refuse("Refusing: the certificate has already expired.")
	}
	ctx, stop := context.WithTimeout(ctx, runLimit)
	defer stop()
	release, err := r.alone(ctx)
	if err != nil {
		return err
	}
	defer release()
	state, err := r.state(ctx)
	if err != nil {
		return err
	}
	given, err := r.keyAccess(stderr)
	if err != nil {
		return err
	}
	chainPath, keyPath := filepath.Join(r.CertDir, Fullchain), filepath.Join(r.CertDir, PrivateKey)
	chain, err := standing(chainPath)
	if err != nil {
		return err
	}
	key, err := standing(keyPath)
	if err != nil {
		return err
	}
	stood := given
	if key != nil {
		if stood, err = accessOf(keyPath); err != nil {
			return err
		}
	}
	if err := r.exchange(ctx, []installation{r.file(chainPath, chain), {keyPath, key, stood}},
		[]installation{r.file(chainPath, fullchain), {keyPath, privateKey, given}}, func() error {
			if !state.Running {
				return nil
			}
			return r.settled(ctx)
		}); err != nil {
		if ruled, ok := errors.AsType[*ruling](err); ok {
			return refuse("%s: %s", ruled.Said, ruled.caddys)
		}
		return err
	}
	return json.NewEncoder(stdout).Encode(Deployed{Version: Version, Reloaded: state.Running})
}

// alone holds the lock every operation that writes takes, until the returned
// release, over files that were judged (restore).
func (r Receiver) alone(ctx context.Context) (func(), error) {
	release, err := flock.Lock{Path: r.LockFile, Wait: lockWait}.Exclusive(ctx)
	if err != nil {
		return nil, err
	}
	if err := r.restore(ctx); err != nil {
		release()
		return nil, err
	}
	return release, nil
}

// access is who owns a file, and its mode.
type access struct {
	uid, gid int
	mode     fs.FileMode
}

func accessOf(path string) (access, error) {
	info, err := os.Stat(path)
	if err != nil {
		return access{}, err
	}
	stat, ok := info.Sys().(*syscall.Stat_t)
	if !ok {
		return access{}, fmt.Errorf("%s says no owner", path)
	}
	return access{int(stat.Uid), int(stat.Gid), info.Mode().Perm()}, nil
}

// everyone is each group a distribution puts every account in, or every
// account that has none of its own.
var everyone = []string{"users", "nogroup", "nobody"}

// keyAccess is who may read the private key: its owner alone, and the group
// the host gave CertDir, which is how a Caddy that is not root reads it.
//
// A directory another account may write, or whose group is everyone's, names no
// reader to trust, so the key stays its owner's alone and stderr says why. The
// deploy is not refused for it: a Caddy that runs as root still takes the
// certificate, and one that does not fails its reload, which restores the pair
// it was reading.
func (r Receiver) keyAccess(stderr io.Writer) (access, error) {
	private := access{r.UID, r.GID, 0o600}
	dir, err := accessOf(r.CertDir)
	if err != nil || dir.gid == r.GID {
		return private, err
	}
	group, err := r.Group(strconv.Itoa(dir.gid))
	// A group only the container names has no name here.
	_, unnamed := errors.AsType[user.UnknownGroupIdError](err)
	var why string
	switch {
	case dir.uid != r.UID || dir.mode&0o022 != 0:
		why = "an account other than root may write there"
	case err == nil && slices.Contains(everyone, group.Name):
		why = "every account may be in its group, " + group.Name
	case err != nil && !unnamed:
		why = fmt.Sprintf("its group could not be read: %v", err)
	default:
		return access{r.UID, dir.gid, 0o640}, nil
	}
	fmt.Fprintf(stderr, "Only root may read the private key. The group of %s was not given it: %s.\n", r.CertDir, why)
	return private, nil
}

// installation is one file's contents, nil for no file, and who may read them.
type installation struct {
	path string
	data []byte
	access
}

// file is an installation every account may read.
func (r Receiver) file(path string, data []byte) installation {
	return installation{path, data, access{r.UID, r.GID, 0o644}}
}

func (r Receiver) put(files ...installation) error {
	for _, file := range files {
		if err := r.install(file); err != nil {
			return err
		}
	}
	return nil
}

// backLimit is how long putting files back may take.
const backLimit = 30 * time.Second

// exchange puts next in place of stood and has take judge it. What take refuses
// is undone, whatever ended ctx: a run cut off after its install would leave
// files nobody accepted.
func (r Receiver) exchange(ctx context.Context, stood, next []installation, take func() error) error {
	if err := r.put(next...); err != nil {
		return errors.Join(err, r.put(stood...))
	}
	failed := take()
	if failed == nil {
		return nil
	}
	ctx, stop := context.WithTimeout(context.WithoutCancel(ctx), backLimit)
	defer stop()
	err := r.put(stood...)
	if err == nil {
		err = r.settled(ctx)
	}
	if err != nil {
		return refuse("%v. The previous files could not be put back: %v.", failed, err)
	}
	return failed
}

// install puts file in place whole, its owner and mode set before the rename
// so it is never readable wider than its mode.
func (r Receiver) install(file installation) error {
	if file.data == nil {
		if err := os.Remove(file.path); !errors.Is(err, fs.ErrNotExist) {
			return err
		}
		return nil
	}
	staged, err := atomicfile.Create(file.path, 0o600)
	if err != nil {
		return err
	}
	defer staged.Discard()
	if err := staged.Chown(file.uid, file.gid); err != nil {
		return err
	}
	if err := staged.Chmod(file.mode); err != nil {
		return err
	}
	if _, err := staged.Write(file.data); err != nil {
		return err
	}
	return staged.Replace()
}
