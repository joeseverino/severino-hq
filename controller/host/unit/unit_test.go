package unit

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"sync"
	"testing"

	"golang.org/x/sys/unix"

	"github.com/joeseverino/severino-hq/controller/host"
	"github.com/joeseverino/severino-hq/controller/host/hosttest"
)

// container is one container as docker would list it.
type container struct {
	name, unit, workingDir string
}

// machine is a stand-in for docker and systemd on one host, answering in
// the forms each prints.
type machine struct {
	hosttest.Programs
	t          *testing.T
	containers []container
	// units holds each loaded unit as systemd states it.
	units map[string]host.Unit
	// projects holds what `docker compose <options> config --format json`
	// prints for each set of project options.
	projects map[string]string
	fails    bool
}

// show is a loaded unit with these commands.
func show(id string, commands ...string) host.Unit {
	unit := host.Unit{ID: id, LoadState: "loaded"}
	for _, command := range commands {
		property, argv, _ := strings.Cut(command, " ")
		if property == "ExecStartPre" {
			unit.ExecStartPre = append(unit.ExecStartPre, strings.Fields(argv))
		} else {
			unit.ExecStart = append(unit.ExecStart, strings.Fields(argv))
		}
	}
	return unit
}

func (m *machine) Unit(_ context.Context, name string) (host.Unit, error) {
	if unit, held := m.units[name]; held {
		return unit, nil
	}
	return host.Unit{ID: name, LoadState: "not-found"}, nil
}

func (*machine) Loaded(context.Context, string) ([]string, error) { return nil, nil }

func (m *machine) answer(c hosttest.Call) error {
	args := c.Args[1:]
	switch {
	case c.Is("docker container ls --all "):
		filter := args[slices.Index(args, "--filter")+1]
		format := args[slices.Index(args, "--format")+1]
		var out strings.Builder
		for _, each := range m.containers {
			if filter == "label="+Label+"="+each.unit {
				names, _ := json.Marshal(each.name)
				out.WriteString(string(names))
				// The label compose sets to its project's directory, which
				// whoever creates a container can copy, when it is asked for.
				if strings.Contains(format, "com.docker.compose.project.working_dir") {
					dir, _ := json.Marshal(each.workingDir)
					out.WriteString(" " + string(dir))
				}
				out.WriteString("\n")
			}
		}
		return c.Says(out.String())
	case c.Is("docker compose ") && strings.HasSuffix(c.Line, " config --format json"):
		if config, ok := m.projects[strings.Join(args[1:len(args)-3], " ")]; ok {
			return c.Says(config)
		}
		return c.Fails("")
	case c.Args[0] == "systemctl":
		if m.fails {
			return c.Fails("Job for hermes.service failed.")
		}
		return nil
	}
	m.t.Errorf("ran %s", c.Line)
	return c.Exits(127, "", "")
}

// estate is a host like the one the label was made for: hermes started by
// its own unit by name, and two compose projects one unit brings up, one
// whose service names its container and one that leaves compose to, beside a
// unit that has nothing to do with Docker.
func estate(t *testing.T) *machine {
	m := &machine{
		t: t,
		containers: []container{
			{name: "hermes", unit: "hermes.service", workingDir: "/opt/apps/hermes"},
			{name: "pocket-id", unit: "example-apps.service", workingDir: "/opt/apps/pocket-id"},
			{name: "oauth2-proxy-oauth2-proxy-1", unit: "example-apps.service", workingDir: "/opt/apps/oauth2-proxy"},
		},
		projects: map[string]string{
			"-f /opt/apps/hermes/docker-compose.yml":     `{"name":"hermes","services":{"hermes":{"container_name":"hermes","image":"example/hermes"}}}`,
			"--project-directory /opt/apps/pocket-id":    `{"name":"pocket-id","services":{"pocket-id":{"container_name":"pocket-id","image":"example/pocket-id"}}}`,
			"--project-directory=/opt/apps/oauth2-proxy": `{"name":"oauth2-proxy","services":{"oauth2-proxy":{"image":"example/oauth2-proxy"}}}`,
		},
		units: map[string]host.Unit{
			"hermes.service": show("hermes.service",
				"ExecStartPre /usr/bin/test -s /run/hermes/identity.json",
				"ExecStartPre /usr/bin/docker compose -f /opt/apps/hermes/docker-compose.yml create --no-build hermes",
				"ExecStart /usr/bin/docker start --attach hermes"),
			"example-apps.service": show("example-apps.service",
				"ExecStart /usr/bin/docker compose --project-directory /opt/apps/pocket-id up -d",
				"ExecStart /usr/bin/docker compose --project-directory=/opt/apps/oauth2-proxy up -d"),
			"ssh.service":         show("ssh.service", "ExecStart /usr/sbin/sshd -D"),
			"example-job.service": show("example-job.service"),
			"example-job.timer":   show("example-job.timer"),
		},
	}
	m.Answer = m.answer
	return m
}

// asked is one request to a machine and what must come of it: the systemctl
// command it ran, or "" for one refused with nothing asked of systemd.
type asked struct {
	line, ran string
	// says is in a refusal's reason.
	says    string
	arrange func(*machine, *Runner)
}

// labels gives the machine a container anyone with Docker could make.
func labels(planted container) func(*machine, *Runner) {
	return func(m *machine, _ *Runner) { m.containers = append(m.containers, planted) }
}

// Root acts on a unit the release ships, in that grammar's verbs, or on one
// whose own commands start every container whose label names it, and on
// nothing else, whatever the request or a label says.
func TestRootActsOnlyOnAUnitTheMachineVouchesFor(t *testing.T) {
	var cases []asked
	for _, unit := range []string{"hermes.service", "example-apps.service"} {
		for _, verb := range Verbs {
			cases = append(cases, asked{line: Request(verb, unit) + "\n", ran: "systemctl " + verb + " -- " + unit})
		}
	}
	// A shipped unit's start or restart is queued without waiting.
	cases = append(cases,
		asked{line: "start example-job.timer", ran: "systemctl start --no-block -- example-job.timer"},
		asked{line: "restart example-job.service", ran: "systemctl restart --no-block -- example-job.service"},
		asked{line: "reset-failed example-job.service", ran: "systemctl reset-failed -- example-job.service"},
		asked{line: "enable example-job.timer", ran: "systemctl enable -- example-job.timer"},

		// Not shipped, so the container grammar, which takes neither.
		asked{line: "enable ssh.service", says: "not a unit the release ships"},
		asked{line: "reset-failed hermes.service", says: "not a unit the release ships"},
		asked{line: "start other.timer", says: "not a unit the release ships"},
		// Shipped, but a verb the second grammar does not take.
		asked{line: "stop example-job.timer", says: "not a unit the release ships"},

		asked{line: "stop ssh.service", says: "no container on this machine names ssh.service"},
		asked{line: "stop hermes.service", says: "must run as root", arrange: func(_ *machine, r *Runner) { r.EUID = 1000 }},
		// systemd shows an alias under the Id of the unit it names.
		asked{line: "stop alias.service", says: "not a loaded unit", arrange: func(m *machine, r *Runner) {
			labels(container{name: "hermes-twin", unit: "alias.service", workingDir: "/opt/apps/hermes"})(m, r)
			m.units["alias.service"] = m.units["hermes.service"]
		}},
	)
	// Labels naming a unit that never runs the container: by a name no command
	// gives, by a name that is some other word of the unit's commands, by
	// copying a project's directory label, or by a name in a project's pattern
	// for a service that is not there or names its container itself.
	for _, planted := range []container{
		{name: "planted", unit: "ssh.service"},
		{name: "stowaway", unit: "hermes.service", workingDir: "/srv/elsewhere"},
		{name: "start", unit: "hermes.service"},
		{name: "compose", unit: "hermes.service"},
		{name: "create", unit: "hermes.service"},
		{name: "stowaway", unit: "hermes.service", workingDir: "/opt/apps/hermes"},
		{name: "compose", unit: "example-apps.service"},
		{name: "up", unit: "example-apps.service"},
		{name: "stowaway", unit: "example-apps.service", workingDir: "/opt/apps/pocket-id"},
		{name: "stowaway", unit: "example-apps.service", workingDir: "/opt/apps/oauth2-proxy"},
		{name: "oauth2-proxy-stowaway-1", unit: "example-apps.service", workingDir: "/opt/apps/oauth2-proxy"},
		{name: "pocket-id-pocket-id-1", unit: "example-apps.service", workingDir: "/opt/apps/pocket-id"},
	} {
		cases = append(cases, asked{line: "stop " + planted.unit, says: "does not start " + planted.name, arrange: labels(planted)})
	}
	for _, c := range cases {
		m := estate(t)
		runner := &Runner{EUID: 0, Units: m, Command: m.Command, DeployLock: filepath.Join(t.TempDir(), "deploy.lock"),
			Shipped: func() ([]string, error) {
				return []string{"example-job.service", "example-job.service.d/limits.conf", "example-job.timer"}, nil
			}}
		if c.arrange != nil {
			c.arrange(m, runner)
		}

		result := runner.Serve(context.Background(), strings.NewReader(c.line))

		ran := slices.DeleteFunc(m.Lines(), func(call string) bool { return !strings.HasPrefix(call, "systemctl ") })
		if c.ran != "" && (result.Outcome != Done || !slices.Equal(ran, []string{c.ran})) ||
			c.ran == "" && (result.Outcome != Refused || len(ran) != 0 || !strings.Contains(result.Reason, c.says)) {
			t.Errorf("%q: %+v, ran %v", c.line, result, ran)
		}
	}
}

// A deploy holds the release while it replaces it, so no shipped unit is
// asked for under it.
func TestAShippedUnitIsRefusedWhileADeployHoldsTheRelease(t *testing.T) {
	m := estate(t)
	runner := &Runner{Units: m, Command: m.Command, DeployLock: filepath.Join(t.TempDir(), "deploy.lock"),
		Shipped: func() ([]string, error) { return []string{"example-job.timer"}, nil }}
	release, err := host.Lock{Path: runner.DeployLock}.Exclusive(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	defer release()
	if result := runner.Run(context.Background(), "start example-job.timer"); result.Outcome != Refused || !strings.Contains(result.Reason, "deploy") || len(m.Lines()) != 0 {
		t.Fatalf("%+v, calls %v", result, m.Lines())
	}
}

func TestASystemdFailureIsReportedWithItsLine(t *testing.T) {
	m := estate(t)
	m.fails = true
	runner := &Runner{Units: m, Command: m.Command}
	if result := runner.Run(context.Background(), "start hermes.service"); result.Outcome != Failed || result.Reason != "Job for hermes.service failed." {
		t.Fatalf("%+v", result)
	}
}

func TestServeAnswersOneLineOfJSON(t *testing.T) {
	var out strings.Builder
	if code := Main(t.Context(), 1000, strings.NewReader("stop hermes.service\n"), &out, nil); code != 0 {
		t.Fatalf("exit %d", code)
	}
	var result Result
	if lines := strings.Split(strings.TrimSuffix(out.String(), "\n"), "\n"); len(lines) != 1 || json.Unmarshal([]byte(lines[0]), &result) != nil || result.Outcome != Refused {
		t.Fatalf("answered %q", out.String())
	}
}

func nonblocking(t *testing.T, file *os.File) bool {
	t.Helper()
	flags, err := unix.FcntlInt(file.Fd(), unix.F_GETFL, 0)
	if err != nil {
		t.Fatal(err)
	}
	return flags&unix.O_NONBLOCK != 0
}

// Reading the peer leaves the connection as systemd handed it, so a request
// that arrives after the check is still waited for and read.
func TestAdmittingASocketLeavesItBlockingForTheRequest(t *testing.T) {
	client, stdin := hosttest.Connection(t)
	if nonblocking(t, stdin) {
		t.Fatal("the connection was not handed over blocking")
	}
	// This test's account is refused unless it is root; what matters here is
	// what reading the peer leaves behind.
	_ = admit(stdin)
	if nonblocking(t, stdin) {
		t.Fatal("reading the peer made the connection nonblocking")
	}
	m := estate(t)
	in := &firstRead{File: stdin, started: make(chan struct{})}
	served := make(chan Result)
	go func() {
		runner := &Runner{EUID: 0, Units: m, Command: m.Command}
		served <- runner.Serve(t.Context(), in)
	}()
	<-in.started
	if _, err := client.Write([]byte("stop hermes.service\n")); err != nil {
		t.Fatal(err)
	}
	if result := <-served; result.Outcome != Done {
		t.Fatalf("%+v", result)
	}
}

// firstRead says when its reader first asks for the request, so the request
// can be written after the read has begun.
type firstRead struct {
	*os.File
	started chan struct{}
	once    sync.Once
}

func (r *firstRead) Read(p []byte) (int, error) {
	r.once.Do(func() { close(r.started) })
	return r.File.Read(p)
}

// A socket's peer is the boundary: one from this test's own account, which
// is neither root nor HQ's, is refused before the request is read.
func TestASocketPeerOfAnotherAccountIsRefused(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("run as root, the peer is root")
	}
	_, file := hosttest.Connection(t)
	if err := admit(file); err == nil {
		t.Fatal("a peer of another account was admitted")
	}
	if err := admit(strings.NewReader("stop hermes.service")); err != nil {
		t.Fatalf("a carrier that is not a socket was refused: %v", err)
	}
}

// grammar is every request either grammar takes, written apart from Parse.
var grammar = regexp.MustCompile(`^(stop|start|restart|reset-failed|enable) [A-Za-z0-9][A-Za-z0-9_.-]{0,240}\.(service|timer|path|socket|mount)$`)

// Whatever arrives on the socket, a request outside the closed grammar is
// refused before anything runs, and one inside it is exactly `VERB NAME`.
func FuzzRequest(f *testing.F) {
	for _, line := range []string{
		"stop hermes.service\n", "restart example-apps.service", "start hermes.service\nstop ssh.service\n",
		"", "stop", "stop hermes.service extra", "stop  hermes.service", "stop\thermes.service", "kill hermes.service",
		"stop hermes", "stop hermes.socket", "stop getty@tty1.service", "stop ../hermes.service", "stop --now", "stop -hermes.service",
		"stop hermes.service\r\n", "start example-job@.service", "enable example-job.service.d/limits.conf",
		"stop " + strings.Repeat("a", RequestLimit) + ".service", "stop " + strings.Repeat("a", RequestLimit-14) + ".service\n",
	} {
		f.Add([]byte(line))
	}
	f.Fuzz(func(t *testing.T, data []byte) {
		line, err := ReadRequest(bytes.NewReader(data))
		if err != nil {
			if _, typed := errors.AsType[refusal](err); !typed {
				t.Fatalf("an untyped refusal: %v", err)
			}
			return
		}
		if strings.Contains(line, "\n") || len(line) >= RequestLimit || !bytes.HasPrefix(data, []byte(line)) {
			t.Fatalf("read %q from %q", line, data)
		}
		ran := false
		programs := &hosttest.Programs{Answer: func(c hosttest.Call) error {
			ran = true
			return c.Fails("")
		}}
		runner := &Runner{EUID: 0, Command: programs.Command}
		verb, name, err := Parse(line)
		result := runner.Run(t.Context(), line)
		if (err == nil) != grammar.MatchString(line) {
			t.Fatalf("%q read as %v", line, err)
		}
		if err != nil {
			if _, typed := errors.AsType[refusal](err); !typed {
				t.Fatalf("an untyped refusal: %v", err)
			}
			if ran || result.Outcome != Refused {
				t.Fatalf("%q is outside the grammar and ran: %+v", line, result)
			}
			return
		}
		if Request(verb, name) != line {
			t.Fatalf("%q parsed as %q %q", line, verb, name)
		}
		if result.Outcome == Done {
			t.Fatalf("%q acted though docker named no container", line)
		}
	})
}
