// Package edge is the receiver on a Caddy edge that HQ's controller deploys
// certificates and routes to over SSH, and the wire the two share: the
// version, the operation names and the certificate bundle.
//
// The receiver runs as root. The edge key's forced command is
// deploy/targets/severino-hq-edge-dispatch, which hands the client's command
// to it through sudo as one argument, so what it trusts is fixed here:
//
//   - It takes exactly one argument, the operation, matched whole against
//     Operations. Anything else is refused with exit 126 before anything is
//     read or started.
//   - It reads standard input only for deploy, routes:write and sites:apply, at
//     most MaxBody bytes. A deploy body is a Bundle of exactly fullchain.pem and
//     privkey.pem, both regular files, whose key is the leaf's and whose leaf
//     has not expired; a routes body is not empty and passes Caddy's own
//     validate before it is installed.
//   - sites:apply takes no Caddy text from its caller. The repository and this
//     machine's folder in it are named by SourceFile, which only root may
//     write, and the text is what that repository's default branch holds when
//     GitHub is asked, at one commit whose signature GitHub verifies. Its body
//     is a SitesRequest: a token, which reaches GitHub in a request header and
//     no answer, error or process, and the commit whose Caddyfile was
//     approved. Every line of sites.caddy passes ReadSites, so what merges
//     there unreviewed can only forward a name to a port. A site forwarded to
//     Caddy's own admin endpoint is answered 403: on a loopback address it
//     takes only a request for that address (checkHost in Caddy's admin.go),
//     and reverse_proxy passes the site's name on. A snippet that rewrites
//     Host, or an admin endpoint on every interface or a Unix socket, which
//     checks no name, would undo that. A changed Caddyfile, which can do anything Caddy can,
//     loads only when the approved commit is the one GitHub names. That
//     approval is HQ's word: a controller that lies about it still loads
//     nothing but what the branch holds.
//   - It asks GitHub over TLS, follows no redirect and reads no proxy from its
//     environment. It asks each site of this machine's own Caddy, and verifies
//     the certificate it is shown.
//   - It writes only the two certificate files, the HQ-owned routes file and
//     the server's Caddyfile and sites.caddy, each put in place whole through
//     atomicfile with its owner and mode set before the rename, and restores
//     the previous contents when Caddy's reload fails or a site stops
//     answering. Root owns each; the private key is also readable by the group
//     a host gives its directory (keyAccess), and by no other account.
//   - Besides what it installs it reads only whether the machine waits on a
//     restart: the flag at RebootRequired and its package list, which are
//     world-readable, through hostcore.ReadReboot.
//   - It starts docker, systemctl and busctl only through Command, with root's
//     own environment and standard input closed.
package edge

import (
	"bytes"
	"context"
	"crypto/x509"
	"errors"
	"fmt"
	"github.com/joeseverino/severino-hq/controller/internal/born"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"io"
	"io/fs"
	"net"
	"net/http"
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
)

// Version is bumped whenever an operation is added. A controller that finds
// an operation refused tells the operator to redeploy the edge at this
// version, so a stale edge reads as one.
const Version = "6"

// Redeploy is what to do about an edge older than Version, worded once for
// every finding that names one.
const Redeploy = "redeploy it at version " + Version + " or later with hq-host edge-receiver"

// The operations an edge answers.
const (
	OperationVersion   = "version"
	OperationPreflight = "preflight"
	OperationSnapshot  = "snapshot"
	OperationPerimeter = "perimeter"
	// OperationReboot is whether the machine waits on a restart, as
	// hostcore.RebootReading; an edge older than version 5 refuses it.
	OperationReboot       = "reboot"
	OperationRoutes       = "routes"
	OperationRoutesWrite  = "routes:write"
	OperationSitesApply   = "sites:apply"
	OperationDeploy       = "deploy"
	OperationCertificates = "certificates"
)

// MaxBody bounds what an operation reads on standard input: a certificate
// bundle and a routes file are a few kilobytes.
const MaxBody = 1 << 20

// refused is the exit status of an operation the edge does not answer.
const refused = 126

// The container the edge's Caddy runs in, and its config inside it.
const (
	caddyContainer = "caddy"
	caddyfile      = "/etc/caddy/Caddyfile"
	// candidate is where a routes file is validated inside the container.
	candidateDir  = "/tmp"
	candidateName = "hq-routes.candidate"
)

// forced has Caddy reload a config it already runs, as it must for a file the
// config only names, a certificate.
const forced = "--force"

// Receiver is one edge's paths and programs; every one is a field so a test
// can relocate the whole edge.
type Receiver struct {
	// CertDir holds the certificate Caddy serves, fullchain.pem and privkey.pem.
	CertDir string
	// RoutesFile is the HQ-owned file the operator's Caddyfile imports.
	RoutesFile string
	// Caddyfile and SitesFile are what sites:apply installs, in the directory
	// Caddy's container reads its config from.
	Caddyfile, SitesFile string
	// SourceFile names the repository and folder those two come from, and
	// LockFile keeps one sites:apply at a time.
	SourceFile, LockFile string
	// GitHub carries the requests to GitHub. Roots are the authorities a
	// site's certificate is verified by, the machine's own where nil, Port is
	// where Caddy serves, and SiteWait how long a site that must answer is
	// asked again.
	GitHub   http.RoundTripper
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
		RoutesFile: "/opt/apps/caddy/config/hq-routes.caddy",
		Caddyfile:  "/opt/apps/caddy/config/Caddyfile",
		SitesFile:  "/opt/apps/caddy/config/sites.caddy",
		SourceFile: "/etc/severino-hq-edge.json",
		LockFile:   "/run/severino-hq-edge.lock",
		GitHub:     &http.Transport{TLSHandshakeTimeout: githubLimit},
		Port:       "443",
		SiteWait:   10 * time.Second,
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
		OperationRoutes, OperationRoutesWrite, OperationSitesApply, OperationDeploy, OperationCertificates,
	}
}

func (r Receiver) answer(ctx context.Context, args []string, stdin io.Reader, stdout, stderr io.Writer) error {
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
		return r.preflight(ctx, stderr)
	case OperationSnapshot:
		return r.snapshot(stdout)
	case OperationPerimeter:
		return r.perimeter(ctx, stdout)
	case OperationReboot:
		return r.reboot(ctx, stdout, stderr)
	case OperationRoutes:
		// Emitted whole and parsed by HQ, so the part likely to change stays
		// in the repository rather than on a host that takes a root install.
		return r.docker(ctx, stdout, stderr, "exec", caddyContainer, "caddy", "adapt", "--config", caddyfile)
	case OperationCertificates:
		return r.certificates(ctx, stdout, stderr)
	case OperationRoutesWrite:
		body, err := readBody(stdin)
		if err != nil {
			return err
		}
		return r.writeRoutes(ctx, body, stdout, stderr)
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

func (r Receiver) reload(ctx context.Context, stdout, stderr io.Writer, flags ...string) error {
	return r.docker(ctx, stdout, stderr, append([]string{"exec", caddyContainer, "caddy", "reload", "--config", caddyfile}, flags...)...)
}

func (r Receiver) preflight(ctx context.Context, stderr io.Writer) error {
	for _, name := range []string{Fullchain, PrivateKey} {
		info, err := os.Stat(filepath.Join(r.CertDir, name))
		if err != nil || info.Size() == 0 {
			return refuse("%s is missing or empty.", filepath.Join(r.CertDir, name))
		}
	}
	return r.docker(ctx, io.Discard, stderr, "inspect", caddyContainer)
}

// snapshot is the installed pair as a Bundle, the rollback a deploy keeps.
func (r Receiver) snapshot(stdout io.Writer) error {
	fullchain, privateKey, err := r.installed()
	if err != nil {
		return err
	}
	_, err = stdout.Write(Bundle(fullchain, privateKey))
	return err
}

func (r Receiver) installed() (fullchain, privateKey []byte, err error) {
	if fullchain, err = os.ReadFile(filepath.Join(r.CertDir, Fullchain)); err != nil {
		return nil, nil, err
	}
	if privateKey, err = os.ReadFile(filepath.Join(r.CertDir, PrivateKey)); err != nil {
		return nil, nil, err
	}
	return fullchain, privateKey, nil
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

// writeRoutes installs the routes HQ declares, and only those, in the file of
// their own the operator's Caddyfile imports. The file is validated alone
// first, while the running config is still the old one; a conflict with the
// operator's file only shows once the two are one config, so a reload that
// fails puts the previous file back.
func (r Receiver) writeRoutes(ctx context.Context, body []byte, stdout, stderr io.Writer) error {
	if len(body) == 0 {
		return refuse("Refusing: the routes file is empty.")
	}
	if err := r.stage(ctx, stdout, stderr, tarFile{candidateName, body}); err != nil {
		return err
	}
	if err := r.docker(ctx, stdout, stderr, "exec", caddyContainer, "caddy", "validate", "--adapter", "caddyfile",
		"--config", candidateDir+"/"+candidateName); err != nil {
		return err
	}
	previous, err := standing(r.RoutesFile)
	if err != nil {
		return err
	}
	if err := r.install(r.file(r.RoutesFile, body)); err != nil {
		return err
	}
	if err := r.reload(ctx, stdout, stderr, forced); err != nil {
		return r.restore(ctx, stdout, stderr, "Severino HQ route reload failed; previous routes restored.",
			r.file(r.RoutesFile, previous))
	}
	return nil
}

// stage copies files to where Caddy's container has them checked, readable by
// whichever account Caddy runs as there.
func (r Receiver) stage(ctx context.Context, stdout, stderr io.Writer, files ...tarFile) error {
	copyIn := r.Command(ctx, "docker", "cp", "-", caddyContainer+":"+candidateDir)
	hostcore.Feed(copyIn.Cmd, archive(0o644, files...))
	copyIn.Stdout, copyIn.Stderr = stdout, stderr
	return copyIn.Run()
}

// standing is what is installed at path, which is nothing before a first
// install.
func standing(path string) ([]byte, error) {
	data, err := os.ReadFile(path)
	if errors.Is(err, fs.ErrNotExist) {
		return nil, nil
	}
	return data, err
}

// deploy installs a certificate and its key and reloads Caddy, putting the
// previous pair back when the reload fails. A key that is not the leaf's, or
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
	previousChain, previousKey, err := r.installed()
	if err != nil {
		return err
	}
	chainPath, keyPath := filepath.Join(r.CertDir, Fullchain), filepath.Join(r.CertDir, PrivateKey)
	stood, err := accessOf(keyPath)
	if err != nil {
		return err
	}
	given, err := r.keyAccess(stderr)
	if err != nil {
		return err
	}
	if err := r.install(r.file(chainPath, fullchain)); err != nil {
		return err
	}
	if err := r.install(installation{keyPath, privateKey, given}); err != nil {
		return errors.Join(err, r.put(r.file(chainPath, previousChain)))
	}
	if err := r.reload(ctx, stdout, stderr, forced); err != nil {
		return r.restore(ctx, stdout, stderr, "Severino HQ certificate reload failed; previous certificate restored.",
			r.file(chainPath, previousChain), installation{keyPath, previousKey, stood})
	}
	return nil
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

// installation is one file's contents, and who may read them.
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

// back puts files back and has Caddy load them, whatever ended ctx: a run cut
// off after its install would leave files nobody accepted.
func (r Receiver) back(ctx context.Context, stdout, stderr io.Writer, flags []string, files ...installation) error {
	ctx, stop := context.WithTimeout(context.WithoutCancel(ctx), backLimit)
	defer stop()
	if err := r.put(files...); err != nil {
		return err
	}
	return r.reload(ctx, stdout, stderr, flags...)
}

// restore puts files back after a failed reload, failing with message either
// way: the operation did not take.
func (r Receiver) restore(ctx context.Context, stdout, stderr io.Writer, message string, files ...installation) error {
	return errors.Join(refuse("%s", message), r.back(ctx, stdout, stderr, []string{forced}, files...))
}

// install puts file in place whole, its owner and mode set before the rename
// so it is never readable wider than its mode.
func (r Receiver) install(file installation) error {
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
