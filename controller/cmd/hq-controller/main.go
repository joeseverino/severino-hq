// Command hq-controller is the one-shot native controller: apply what is
// queued, sweep when HQ says to, and report. HQ stays the owner of every
// decision and record; this reaches it only through the bridge socket. Its
// commands are the table below, whose usage it prints for any other argument.
package main

import (
	"bufio"
	"bytes"
	"cmp"
	"context"
	"crypto/x509"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"slices"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/joeseverino/severino-hq/controller/internal/mask"
	"github.com/joeseverino/severino-hq/controller/internal/secret"
	"github.com/joeseverino/severino-hq/controller/internal/usage"
	"github.com/joeseverino/severino-hq/controller/providers"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// commands is every command: what it takes and says it does, and what it runs
// on the values its form gives it, printing to stdout.
var commands = []struct {
	usage.Form
	run func(ctx context.Context, values []string, stdout io.Writer) int
}{
	{usage.Form{Words: "", Does: "ask every connection whether it answers, and change nothing"}, passing(probed)},
	{usage.Form{Words: "try", Does: "the same, of connections HQ does not hold yet, asking HQ nothing"}, func(ctx context.Context, _ []string, stdout io.Writer) int {
		return try(ctx, stdout)
	}},
	{usage.Form{Words: "--apply", Does: "claim and execute what is queued, and sweep"}, passing(applied)},
	{usage.Form{Words: "--glance", Does: "read only the dashboard panels HQ is waiting on, so a refresh never waits for a sweep"}, passing(glanced)},
	{usage.Form{Words: "job NAME", Does: "ask HQ for one piece of scheduled work, done by the running process"}, func(ctx context.Context, values []string, stdout io.Writer) int {
		return job(ctx, values[0], os.Getenv(BridgeSocket), stdout)
	}},
	{usage.Form{Words: "events", Does: "tell HQ what its host was told happened, one event per line of input; none says the teller is listening"}, telling(false)},
	{usage.Form{Words: "events --reconnected", Does: "the same, from a teller that has just begun reading"}, telling(true)},
	{usage.Form{Words: "waiting PROFILE...", Does: "answer which of the playbook worker's profiles HQ holds queued work for"}, func(ctx context.Context, values []string, stdout io.Writer) int {
		return waiting(ctx, values, os.Getenv(AutomationBridgeSocket), stdout)
	}},
	{usage.Form{Words: "pass-due", Does: "answer whether an applying pass would find anything to do"}, func(ctx context.Context, _ []string, stdout io.Writer) int {
		return asked(ctx, os.Getenv(BridgeSocket), stdout, func(ctx context.Context, bridge *runtime.SocketBridge) (any, error) {
			return bridge.PassDue(ctx)
		})
	}},
	{usage.Form{Words: "listen", Does: "hold the inbound-events Workers' sockets open and tell HQ each event, until stopped"}, func(ctx context.Context, _ []string, stdout io.Writer) int {
		return listen(ctx, stdout)
	}},
	{usage.Form{Words: "ready URL", Does: "the image's healthcheck: exit 0 when URL answers 200"}, func(ctx context.Context, values []string, stdout io.Writer) int {
		return ready(ctx, "", values[0], stdout)
	}},
	{usage.Form{Words: "ready unix:PATH URL", Does: "the same, asked on the socket at PATH"}, func(ctx context.Context, values []string, stdout io.Writer) int {
		return ready(ctx, values[0], values[1], stdout)
	}},
}

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	// What a pass prints is its launcher's account of it, so it is struck of
	// every learned secret as its log is.
	stdout := mask.Writer(os.Stdout)
	forms := make([]usage.Form, len(commands))
	for i, command := range commands {
		forms[i] = command.Form
	}
	code := 2
	if at, values, err := usage.Match("hq-controller", forms, os.Args[1:]); err != nil {
		failed(stdout, err)
	} else {
		code = commands[at].run(ctx, values, stdout)
	}
	stop()
	os.Exit(code)
}

// passing is the run of one pass on what the launcher lent it.
func passing(kind pass) func(context.Context, []string, io.Writer) int {
	return func(ctx context.Context, _ []string, stdout io.Writer) int {
		env, supplied, err := load(os.Environ())
		if err != nil {
			return failed(stdout, err)
		}
		return run(ctx, kind, env, supplied, stdout, os.Stderr)
	}
}

func telling(reconnected bool) func(context.Context, []string, io.Writer) int {
	return func(ctx context.Context, _ []string, stdout io.Writer) int {
		return events(ctx, reconnected, os.Getenv(EventsBridgeSocket), os.Stdin, stdout, os.Stderr)
	}
}

// load is what a pass is told: the facts in its environment, and the
// connections in the document the environment names.
func load(entries []string) (runtime.Environment, runtime.Connections, error) {
	env, err := runtime.ReadEnvironment(entries)
	if err != nil {
		return runtime.Environment{}, runtime.Connections{}, err
	}
	supplied, err := runtime.LoadConnections(env)
	return env, supplied, err
}

// BridgeSocket names the variable holding the path of HQ's bridge socket,
// which the launcher mounts. There is no other way to reach HQ: unset, or not
// a socket this account can trust, the pass fails and the next one tries again.
const BridgeSocket = "SEVERINO_BRIDGE_SOCKET"

// EventsBridgeSocket names the variable holding the path of the bridge socket
// that serves the event readers alone, which `events` and `listen` reach HQ
// through.
const EventsBridgeSocket = "SEVERINO_EVENTS_BRIDGE_SOCKET"

// AutomationBridgeSocket names the variable holding the path of the playbook
// worker's bridge socket, which `waiting` reaches HQ through.
const AutomationBridgeSocket = "SEVERINO_AUTOMATION_BRIDGE_SOCKET"

// failure is the one line a pass that could not run prints.
type failure struct {
	OK      bool   `json:"ok"`
	Message string `json:"message"`
}

// failed prints why a run ended, and is the exit code that says it failed.
func failed(stdout io.Writer, err error) int {
	_ = json.NewEncoder(stdout).Encode(failure{Message: err.Error()})
	return 1
}

// job asks HQ for one piece of scheduled work and prints how it ended. Work
// that failed or was lost is exit 1, so the unit that asked fails with it;
// work already running is not a failure.
func job(ctx context.Context, name, socket string, stdout io.Writer) int {
	bridge, err := runtime.NewSocketBridge(strings.TrimSpace(socket))
	if err != nil {
		return failed(stdout, err)
	}
	bridge.Timeout = runtime.JobTimeout
	outcome, err := bridge.Job(ctx, name)
	if err != nil {
		return failed(stdout, err)
	}
	_ = json.NewEncoder(stdout).Encode(outcome)
	switch outcome.State {
	case runtime.JobStateSucceeded, runtime.JobStateRunning:
		return 0
	}
	return 1
}

// waiting prints which of the profiles named HQ holds queued work for, as the
// bridge's Waiting answer.
func waiting(ctx context.Context, named []string, socket string, stdout io.Writer) int {
	return asked(ctx, socket, stdout, func(ctx context.Context, bridge *runtime.SocketBridge) (any, error) {
		profiles, err := bridge.Waiting(ctx, named)
		return runtime.Waiting{OK: true, Profiles: profiles}, err
	})
}

// asked prints the answer of one call on the bridge at socket, or why there
// was none, exit 1.
func asked(ctx context.Context, socket string, stdout io.Writer, call func(context.Context, *runtime.SocketBridge) (any, error)) int {
	bridge, err := runtime.NewSocketBridge(strings.TrimSpace(socket))
	var answer any
	if err == nil {
		answer, err = call(ctx, bridge)
	}
	if err != nil {
		return failed(stdout, err)
	}
	_ = json.NewEncoder(stdout).Encode(answer)
	return 0
}

// events posts the events of its input, one InboundArrival per line, as HQ's
// host was told of them, in batches of the contract's bound. A line the
// contract refuses is dropped alone, with a line on stderr. reconnected
// says the teller has just begun reading, so HQ reads again what it may have
// missed; input with no events says it is listening. A batch HQ refuses ends
// it with exit 1.
func events(ctx context.Context, reconnected bool, socket string, stdin io.Reader, stdout, stderr io.Writer) int {
	bridge, err := runtime.NewSocketBridge(strings.TrimSpace(socket))
	if err != nil {
		return failed(stdout, err)
	}
	log := mask.Logger(stderr)
	read := []runtime.InboundArrival{}
	reader := bufio.NewReader(stdin)
	for line := 1; ; line++ {
		text, readErr := reader.ReadBytes('\n')
		if text = bytes.TrimSpace(text); len(text) > 0 {
			if event, err := runtime.ReadArrival(text); err != nil {
				log.Warn("event dropped", slog.String("event", "events.unreadable"), slog.Int("line", line), slog.Any("error", err))
			} else {
				read = append(read, event)
			}
		}
		if readErr == io.EOF {
			break
		}
		if readErr != nil {
			return failed(stdout, readErr)
		}
	}
	batches := slices.Collect(slices.Chunk(read, runtime.MaxInboundEvents))
	if len(batches) == 0 {
		batches = [][]runtime.InboundArrival{read}
	}
	for i, batch := range batches {
		if err := bridge.Events(ctx, runtime.InboundBatch{Source: runtime.InboundSourceHost, Events: batch, Reconnected: reconnected && i == 0}); err != nil {
			return failed(stdout, err)
		}
	}
	_ = json.NewEncoder(stdout).Encode(struct {
		OK     bool `json:"ok"`
		Posted int  `json:"posted"`
	}{true, len(read)})
	return 0
}

// listen runs the listener on the events connection the launcher lent, until
// ctx ends. One that cannot start is exit 1, so its unit starts it again.
func listen(ctx context.Context, stdout io.Writer) int {
	env, supplied, err := load(os.Environ())
	if err != nil {
		return failed(stdout, err)
	}
	bridge, err := runtime.NewSocketBridge(env.EventsBridgeSocket)
	if err != nil {
		return failed(stdout, err)
	}
	listeners, err := eventListeners(env, supplied, bridge, mask.Logger(os.Stderr))
	if err != nil {
		return failed(stdout, err)
	}
	var wg sync.WaitGroup
	for _, listener := range listeners {
		wg.Go(func() { listener.Run(ctx) })
	}
	wg.Wait()
	return 0
}

// eventListeners is a listener for each Worker the launcher lent a way to:
// Cloudflare's, by the events connection, and this host's, by its socket.
func eventListeners(env runtime.Environment, supplied runtime.Connections, hq runtime.EventsBridge, log *slog.Logger) ([]*runtime.Listener, error) {
	var listeners []*runtime.Listener
	if len(supplied.Refs(runtime.ConnectionProviderCloudflareEvents)) > 0 {
		connection, err := supplied.For(runtime.ConnectionProviderCloudflareEvents, "")
		if err != nil {
			return nil, err
		}
		roots, err := x509.SystemCertPool()
		if err != nil {
			return nil, err
		}
		transport := runtime.NewHTTPClient(roots)
		client := &http.Client{Transport: transport.Transport, Timeout: transport.Timeout}
		listener, err := runtime.NewListener(connection, client, hq, log)
		if err != nil {
			return nil, err
		}
		listeners = append(listeners, listener)
	}
	if env.LocalEventsSocket != "" {
		token, err := os.ReadFile(env.LocalEventsToken)
		if err != nil {
			return nil, err
		}
		listener, err := runtime.NewLocalListener(env.LocalEventsSocket, secret.New(strings.TrimSpace(string(token))), hq, log)
		if err != nil {
			return nil, err
		}
		listeners = append(listeners, listener)
	}
	if len(listeners) == 0 {
		return nil, errors.New("neither an events connection nor this host's events Worker was lent")
	}
	return listeners, nil
}

// readyTimeout is under the healthcheck's own timeout, so a slow answer is
// reported here as not ready rather than killed by Docker.
const readyTimeout = 3 * time.Second

// ready is exit 0 when the address answers 200 itself. A redirect is not
// followed, no proxy is consulted, and the body is not read. Given a
// socket, the request goes to it, whatever host the address names. It is asked
// for HQ's own name, where the container is told one, as a browser's request
// arrives from the proxy: an HQ that refuses its name is not ready.
func ready(ctx context.Context, socket, address string, stdout io.Writer) int {
	transport := &http.Transport{Proxy: nil, DisableKeepAlives: true}
	if socket != "" {
		transport.DialContext = func(ctx context.Context, _, _ string) (net.Conn, error) {
			return (&net.Dialer{}).DialContext(ctx, "unix", socket)
		}
	}
	ctx, cancel := context.WithTimeout(ctx, readyTimeout)
	defer cancel()
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, address, http.NoBody) //nolint:gosec // G704: the URL is the image's own HEALTHCHECK command line, a loopback address the Dockerfile fixes
	if err != nil {
		failed(stdout, err)
		return 2
	}
	if at, err := url.Parse(os.Getenv("SEVERINO_ADDRESS")); err == nil {
		request.Host = cmp.Or(at.Host, request.Host)
	}
	client := &http.Client{
		Transport:     transport,
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
	response, err := client.Do(request) //nolint:gosec // G704: the request built above, to the healthcheck's own loopback URL
	if err != nil {
		return failed(stdout, err)
	}
	response.Body.Close()
	if response.StatusCode != http.StatusOK {
		return failed(stdout, errors.New(response.Status))
	}
	return 0
}

// try is a probe pass on what the launcher lent alone. No probe reads what HQ
// declares, so it is given an empty registry and needs no bridge.
func try(ctx context.Context, stdout io.Writer) int {
	env, supplied, err := load(os.Environ())
	if err != nil {
		return failed(stdout, err)
	}
	roots, err := x509.SystemCertPool()
	if err != nil {
		return failed(stdout, err)
	}
	registry := providers.New(env, supplied, runtime.NewHTTPClient(roots), roots)
	registry.Commands.Log = mask.Logger(os.Stderr)
	worker := runtime.Worker{Providers: providers.NewController(registry, runtime.ControllerRegistry{}), Output: stdout}
	code, err := worker.Probe(ctx)
	if err != nil {
		return failed(stdout, err)
	}
	return code
}

// pass is what a run of the controller does with what HQ holds.
type pass int

const (
	probed pass = iota
	applied
	glanced
)

func run(ctx context.Context, kind pass, env runtime.Environment, supplied runtime.Connections, stdout, stderr io.Writer) int {
	controllerID := env.ControllerID()
	log := mask.Logger(stderr)
	slog.SetDefault(log)

	// The bridge carries no credential in either direction, and a secret
	// only sealed to this controller: HQ persists, it does not reach
	// providers, and the socket itself is the authorization.
	bridge, err := runtime.NewSocketBridge(env.BridgeSocket)
	if err != nil {
		return failed(stdout, err)
	}
	declared, err := bridge.Registry(ctx)
	if err != nil {
		if kind == applied {
			_ = bridge.Steps(ctx, controllerID, []runtime.StepFailure{})
		}
		return failed(stdout, err)
	}
	roots, err := x509.SystemCertPool()
	if err != nil {
		return failed(stdout, err)
	}
	registry := providers.New(env, supplied, runtime.NewHTTPClient(roots), roots)
	registry.ControllerID = controllerID
	registry.Commands.Log = log
	controller := providers.NewController(registry, declared)
	controller.Log = log
	if uncovered := controller.Uncovered(); len(uncovered) > 0 && kind != glanced {
		log.Info("actions left for another controller", slog.String("event", "controller.uncovered"),
			slog.String("actions", strings.Join(uncovered, ", ")))
	}
	worker := runtime.Worker{ID: controllerID, Bridge: bridge, Providers: controller, Output: stdout, Log: log}
	if kind == applied && env.Doorbell != "" {
		// A pass that cannot hear the doorbell claims what it rings for after
		// its sweep, as the path unit starts the next pass for it.
		if worker.Bell, err = runtime.Rings(ctx, env.Doorbell); err != nil {
			log.Warn("doorbell unheard", slog.String("event", "controller.doorbell"), slog.Any("error", err))
		}
	}
	// Keys that cannot be read refuse each reading that needs one, with the
	// reason, and leave the rest of the pass to run.
	if opener, err := runtime.NewOpener(env.SealKeyDir); err != nil {
		log.Warn("sealing keys unreadable", slog.String("event", "controller.seal_keys"), slog.Any("error", err))
		registry.Opener = runtime.Unopenable{Err: err}
	} else {
		registry.Opener = opener
	}
	var code int
	switch kind {
	case probed:
		code, err = worker.Probe(ctx)
	case applied:
		// Before the queue and the sweep, so a token root is waiting on is
		// not held up by them; a grant that fails is a step of this pass.
		registry.HandOffGrants(ctx)
		code, err = worker.Run(ctx)
	case glanced:
		code, err = worker.Glances(ctx)
	}
	if err != nil {
		return failed(stdout, err)
	}
	return code
}
