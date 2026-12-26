package host

import (
	"cmp"
	"context"
	"crypto/rand"
	"errors"
	"fmt"
	"log/slog"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/joeseverino/severino-hq/controller/internal/atomicfile"
	"github.com/joeseverino/severino-hq/controller/internal/clock"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
)

// A reload of the web unit is a handover: another web is started, and takes
// HQ's port once it is healthy and has visited its pages, while the one that
// serves goes on. Its supervisor starts itself again as the program the tree
// holds now, since only the release that ships a web knows how to run it, and
// keeps its process id, its port and its place under the service manager. Whatever
// fails before the port is handed on leaves the web that serves as it was.
//
// `hq-host hand-over` is the unit's ExecReload=, a command that asks and then
// waits for the answer, as systemd.service(5) has a reload do, so systemctl
// reports a handover that failed.

// HandoverEnv tells run-web, started again, which handover it does.
const HandoverEnv = "SEVERINO_HANDOVER"

// Handover is one a supervisor was asked for: Nonce is the ask it answers, Web
// the container that serves, and Since when it stopped writing out its output.
type Handover struct {
	Nonce, Web string
	Since      time.Time
}

func (h Handover) String() string {
	return h.Since.UTC().Format(time.RFC3339Nano) + " " + h.Nonce + " " + h.Web
}

// HandoverOf reads HandoverEnv's value, and is nil for none.
func HandoverOf(value string) (*Handover, error) {
	if value == "" {
		return nil, nil
	}
	said := strings.Fields(value)
	if len(said) != 3 {
		return nil, fmt.Errorf("%s=%q is no handover", HandoverEnv, value)
	}
	since, err := time.Parse(time.RFC3339Nano, said[0])
	if err != nil {
		return nil, fmt.Errorf("%s=%q is no handover", HandoverEnv, value)
	}
	return &Handover{Nonce: said[1], Web: said[2], Since: since}, nil
}

// Asks is the directory a handover is asked for and answered in (WebAsksDir on
// a host), root's alone. It is the web unit's RuntimeDirectory, so it goes
// with the supervisor that opened it.
type Asks string

func (a Asks) supervisor() string { return filepath.Join(string(a), "supervisor") }
func (a Asks) asked() string      { return filepath.Join(string(a), "asked") }
func (a Asks) answered() string   { return filepath.Join(string(a), "answered") }

// open is whether a supervisor takes asks.
func (a Asks) open() bool { return fileSize(a.supervisor()) > 0 }

// take says this process takes asks, which one of an earlier release does not.
func (a Asks) take() error {
	return atomicfile.WriteFile(a.supervisor(), []byte(strconv.Itoa(os.Getpid())), 0o600)
}

// waiting takes the ask that waits, or empty: each is taken once.
func (a Asks) waiting() string {
	nonce, err := os.ReadFile(a.asked())
	if err == nil {
		err = os.Remove(a.asked())
	}
	if err != nil {
		return ""
	}
	return string(nonce)
}

// answer is what was answered to nonce, or empty.
func (a Asks) answer(nonce string) string {
	said, _ := os.ReadFile(a.answered())
	if to, answer, found := strings.Cut(string(said), " "); found && to == nonce {
		return answer
	}
	return ""
}

// The answer to a handover that went through; any other says why not.
const handedOver = "handed over"

// Ask asks the supervisor whose process id is pid for a handover, and returns
// once it has handed over, or why it did not. systemd runs one reload of a unit
// at a time, and the answer carries the ask's own nonce, so one that comes for
// a reload that was killed is never read as the next one's.
func (a Asks) Ask(ctx context.Context, pid int, poll time.Duration) error {
	ctx, cancel := context.WithTimeoutCause(ctx, AskBound, fmt.Errorf("HQ's supervisor answered nothing in %s", AskBound))
	defer cancel()
	// Held before its marker is read, so the process whose end is watched for is
	// the one the marker names, even where its id is used again (pidfd_open(2)).
	supervisor, err := os.FindProcess(pid)
	if err != nil {
		return err
	}
	defer supervisor.Release() //nolint:errcheck // it is only let go of
	if held, err := os.ReadFile(a.supervisor()); err != nil || string(held) != strconv.Itoa(pid) {
		return errors.New("HQ's supervisor hands over to no other web: restart " + hostcore.WebUnit)
	}
	nonce := rand.Text()
	if err := atomicfile.WriteFile(a.asked(), []byte(nonce), 0o600); err != nil {
		return err
	}
	for {
		// No signal, only whether it could be sent one (kill(2)).
		if err := supervisor.Signal(syscall.Signal(0)); err != nil {
			return fmt.Errorf("HQ's supervisor ended before it answered: %w", err)
		}
		if clock.Sleep(ctx, poll) != nil {
			return context.Cause(ctx)
		}
		switch answer := a.answer(nonce); answer {
		case "":
		case handedOver:
			return nil
		default:
			return errors.New("HQ did not hand over: " + answer)
		}
	}
}

// Each web container's name: the one that serves, one that is starting beside
// it, and one that has handed its port on and is stopping.
const (
	nextWeb     = hostcore.Container + "-next"
	retiringWeb = hostcore.Container + "-retiring"
)

var webNames = []string{hostcore.Container, nextWeb, retiringWeb}

// again starts this process again to do the handover that was asked for, and
// returns only where nothing was or it could not.
func (r *WebRunner) again(web *serving) {
	nonce := r.Asks.waiting()
	if nonce == "" {
		return
	}
	web.leave()
	since := time.Now()
	err := r.Again(Handover{Nonce: nonce, Web: web.id, Since: since})
	r.follow(web, since)
	r.answer(nonce, fmt.Errorf("its supervisor was not started again: %w", err))
}

// answer says how the handover nonce asked for ended.
func (r *WebRunner) answer(nonce string, err error) {
	said := handedOver
	if err != nil {
		said = strings.ReplaceAll(err.Error(), "\n", "; ")
		r.Log.Error("HQ did not hand over.", slog.String("event", "host.web.kept"), slog.String("error", said))
	} else {
		r.Log.Info("HQ handed over.", slog.String("event", "host.web.handed"))
	}
	_ = r.Notify("STATUS=HQ is healthy.")
	if err := atomicfile.WriteFile(r.Asks.answered(), []byte(nonce+" "+said), 0o600); err != nil {
		r.Log.Error("The handover's answer was not written.", slog.String("event", "host.web.unanswered"), slog.String("error", err.Error()))
	}
}

// handingOver is a handover under way: taken is the web that has the port, and
// done how it ended, sent once and last.
type handingOver struct {
	taken chan *serving
	done  chan error
}

// handOver starts another web beside web, hands it HQ's port once it is
// healthy and has visited its pages, and then stops web, which finishes what
// it was asked first.
func (r *WebRunner) handOver(ctx context.Context, web *serving) *handingOver {
	under := &handingOver{taken: make(chan *serving), done: make(chan error, 1)}
	go func() {
		bounded, cancel := context.WithTimeoutCause(ctx, HandoverBound, fmt.Errorf("it took longer than %s", HandoverBound))
		defer cancel()
		next, err := r.next(bounded, web)
		if err != nil {
			if bounded.Err() != nil {
				err = context.Cause(bounded)
			}
			under.done <- err
			return
		}
		// It has the port, so only a stop of HQ ends it now, and how the web
		// before it stops changes nothing.
		select {
		case under.taken <- next:
			if err := r.stop(web); err != nil {
				r.Log.Error("The web that handed over did not stop.", slog.String("event", "host.web.lingers"), slog.String("error", err.Error()))
			}
		case <-ctx.Done():
			err = errors.Join(ctx.Err(), r.stop(next))
		}
		under.done <- err
	}()
	return under
}

// next is the web that took over from web: it has HQ's name and port.
func (r *WebRunner) next(ctx context.Context, web *serving) (*serving, error) {
	next, err := r.web(ctx)
	if err != nil {
		return nil, err
	}
	_ = r.Docker(ctx, removal(nextWeb, retiringWeb)...).Run()
	// The image that serves migrated before it started.
	if next.Image != web.image {
		if overlaps, _ := os.ReadFile(r.Overlaps); strings.TrimSpace(string(overlaps)) != next.Image {
			return nil, errors.New("no deploy found that its release may serve beside the one before it: restart " + hostcore.WebUnit)
		}
		next.Overlaps = true
		if err := r.migrate(ctx, next); err != nil {
			return nil, err
		}
	}
	next.Name = nextWeb
	// The one the serving web does not mount, so neither answers for the other.
	if next.Handoff = r.Handoffs[0]; next.Handoff == web.handoff {
		next.Handoff = r.Handoffs[1]
	}
	started, err := r.start(next)
	if err != nil {
		return nil, err
	}
	if err = r.healthy(ctx, started); err == nil {
		r.visited(ctx, started)
		err = r.takeOver(ctx, web, started)
	}
	if err != nil {
		return nil, errors.Join(err, r.stop(started))
	}
	return started, nil
}

// VisitsBound is how long the web that serves goes on past the moment another
// could, for that one to have visited the listed pages.
const VisitsBound = time.Minute

var visitsSaid = regexp.MustCompile(webVisited + `[^"\\]*`)

// visited waits for next to end its first visits, however they do, so no
// reader meets it cold, and says how. It fails nothing: past VisitsBound, or
// the handover's own, next takes over as it is.
func (r *WebRunner) visited(ctx context.Context, next *serving) {
	ctx, cancel := context.WithTimeout(ctx, VisitsBound)
	defer cancel()
	began := time.Now()
	said, _ := awaitSaid(ctx, r.Docker, next.id, webVisited)
	r.Log.Info("The next web's first visits were waited for.", slog.String("event", "host.web.visited"),
		slog.String("said", cmp.Or(visitsSaid.FindString(said), "not ended")), slog.Duration("took", time.Since(began)))
}

// takeOver gives next the name every other program finds HQ by, then the port,
// which it answers for HQ from (hq/config/serve.py take). Where either fails,
// web has that name again, and the port, which it never let go of. No bound
// cuts it between the two.
func (r *WebRunner) takeOver(ctx context.Context, web, next *serving) error {
	ctx = context.WithoutCancel(ctx)
	rename := func(id, name string) error {
		if err := r.Docker(ctx, "rename", id, name).Run(); err != nil {
			return fmt.Errorf("a web was not renamed %s: %w", name, err)
		}
		return nil
	}
	if err := rename(web.id, retiringWeb); err != nil {
		return err
	}
	err := rename(next.id, hostcore.Container)
	if err == nil {
		if err = r.Hand(ctx, next.handoff); err == nil {
			return nil
		}
		err = errors.Join(err, rename(next.id, nextWeb))
	}
	return errors.Join(err, rename(web.id, hostcore.Container))
}
