package providers

import (
	"context"
	"errors"
	"fmt"
	"net"
	"net/url"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"testing/synctest"
	"time"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

const dockerAPI = "GET portainer.example.com/api/endpoints/1/docker/"

func TestAnAddressResolvesNamesAndKeepsAddresses(t *testing.T) {
	r := newEstate(t).controller()
	r.Resolve = func(_ context.Context, host string) (string, error) {
		if host == "named.example" {
			return "192.0.2.7", nil
		}
		return "", errors.New("does not resolve")
	}
	for host, want := range map[string]string{"named.example": "192.0.2.7", "other.example": "other.example", "192.0.2.1": "192.0.2.1", "[::1]:8000": "[::1]:8000"} {
		if got := r.anAddress(t.Context(), host); got != want {
			t.Errorf("anAddress(%q) = %q, want %q", host, got, want)
		}
	}
}

// The sweep leaves out the containers of hq-host's runs in flight, a deploy's
// as well as its own, by the nonces root registered, so a container cannot
// hide by wearing the label with a value of its choosing. A run that ended
// between the list and the look at its nonce removed its container first, so
// one Docker no longer has is left out, and one it still has is reported.
func TestPortainerSweepSkipsOnlyHostRuns(t *testing.T) {
	const pass, rehearsal, ended = "AAAAAAAAAAAAAAAAAAAAAAAAAA", "BBBBBBBBBBBBBBBBBBBBBBBBBB", "CCCCCCCCCCCCCCCCCCCCCCCCCC"
	byID := func(id string) string {
		return dockerAPI + "containers/json?all=1&filters=" + url.QueryEscape(`{"id":["`+id+`"]}`)
	}
	e := newEstate(t, replies{
		dockerAPI + "containers/json?all=1": []byte(`[
			{"Id":"aaaaaaaaaaaaaaaa","Names":["/hq-controller"],"Labels":{"severino-hq.run":"` + pass + `"},"State":"running"},
			{"Id":"bbbbbbbbbbbbbbbb","Names":["/severino-hq-rehearsal"],"Labels":{"severino-hq.run":"` + rehearsal + `"},"State":"running"},
			{"Id":"dddddddddddddddd","Names":["/stranger"],"Labels":{"severino-hq.run":"` + ended + `"},"State":"running"},
			{"Id":"ffffffffffffffff","Names":["/severino-hq-automation-x"],"Labels":{"severino-hq.run":"` + ended + `"},"State":"running"},
			{"Id":"eeeeeeeeeeeeeeee","Names":["/climber"],"Labels":{"severino-hq.run":"../beside"},"State":"running"},
			{"Id":"cccccccccccccccc","Names":["/web"],"State":"running"}]`),
		byID("dddddddddddddddd"): []byte(`[{"Id":"dddddddddddddddd","Names":["/stranger"],"State":"running"}]`),
		byID("ffffffffffffffff"): []byte(`[]`),
	})
	root := t.TempDir()
	e.env.Runs = filepath.Join(root, "runs")
	if err := os.Mkdir(e.env.Runs, 0o711); err != nil {
		t.Fatal(err)
	}
	for _, file := range []string{filepath.Join(e.env.Runs, pass), filepath.Join(e.env.Runs, rehearsal), filepath.Join(root, "beside")} {
		if err := os.WriteFile(file, nil, 0o600); err != nil {
			t.Fatal(err)
		}
	}
	records, err := e.controller().portainerContainerRecords(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	names := []string{}
	for _, record := range records {
		names = append(names, record.Name)
	}
	if !slices.Equal(names, []string{"stranger", "climber", "web"}) {
		t.Fatalf("swept %v", names)
	}
}

// The inspects sleep on a synthetic clock: the bubble advances it only once
// every goroutine is blocked, so the limit is reached exactly and nothing
// waits. One that fails leaves the records before it, in the list's order.
func TestPortainerInspectsRunTogetherInOrder(t *testing.T) {
	const count, failed = 40, 35
	listed, over := []string{}, replies{}
	for i := range count {
		listed = append(listed, fmt.Sprintf(`{"Id":"c%02d","Names":["/n%02d"]}`, i, i))
		over[fmt.Sprintf("%scontainers/c%02d/json", dockerAPI, i)] = []byte(`{}`)
	}
	over[dockerAPI+"containers/json?all=1"] = []byte("[" + strings.Join(listed, ",") + "]")
	e := newEstate(t, over)
	inflight, peak := 0, 0
	e.refuse = func(ask asked) bool {
		if !strings.Contains(ask.request, "/containers/c") || strings.Contains(ask.request, "containers/json") {
			return false
		}
		inflight++
		peak = max(peak, inflight)
		e.mu.Unlock()
		time.Sleep(time.Millisecond)
		e.mu.Lock()
		inflight--
		return strings.Contains(ask.request, fmt.Sprintf("/c%02d/", failed))
	}
	synctest.Test(t, func(t *testing.T) {
		found, err := e.controller().portainerRuntime(t.Context(), portainerSite{ConnectionRef: "portainer", EnvironmentID: 1})
		names := []string{}
		for _, record := range found {
			names = append(names, record.Container)
		}
		if err == nil || len(names) != failed || !slices.IsSorted(names) || peak != portainerInspectLimit {
			t.Fatalf("%v, %v, %d at once", names, err, peak)
		}
	})
}

// A stop or a restart whose answer is lost is what Docker is read to have done
// of it: at its first answer, or, of a container HQ reaches Docker through, by
// its silence after it accepted a stop. One never sent, or not seen done, failed.
func TestALostCycleIsWhatDockerIsReadToHaveDone(t *testing.T) {
	lost, unsent := errors.New("the answer was lost"), &net.OpError{Op: "dial", Err: errors.New("refused")}
	silent := func(int) string { return "" }
	reads := func(state string, after int) func(int) string {
		return func(read int) string {
			if read <= after {
				return ""
			}
			return state
		}
	}
	for name, c := range map[string]struct {
		verb    string
		answer  error
		carries bool
		read    func(int) string
		started time.Duration
		done    bool
		took    time.Duration
	}{
		"a stop of what carries Docker":         {"stop", lost, true, silent, 0, true, 30 * time.Second},
		"answered, then silent":                 {"stop", nil, true, silent, 0, true, 30 * time.Second},
		"a stop of any other, and silence":      {"stop", lost, false, silent, 0, false, 30 * time.Second},
		"a restart of what carries Docker":      {"restart", lost, true, silent, time.Second, false, 30 * time.Second},
		"a stop read as done":                   {"stop", lost, false, reads("exited", 2), 0, true, 10 * time.Second},
		"a stop read as not done":               {"stop", lost, true, reads("running", 0), 0, false, 0},
		"a stop never sent":                     {"stop", unsent, true, silent, 0, false, 0},
		"a restart read as done":                {"restart", lost, true, reads("running", 1), time.Second, true, 5 * time.Second},
		"a restart of one running since before": {"restart", lost, true, reads("running", 0), -time.Second, false, 0},
	} {
		t.Run(name, func(t *testing.T) {
			// Made outside the bubble, since the estate's servers wait on the network.
			e, sent, read := newEstate(t), false, 0
			e.live = func(ask asked) (answered, bool, error) {
				listed := func(state string) (answered, bool, error) {
					return answered{Status: 200, Body: []byte(`[{"Id": "def", "Names": ["/web"], "State": "` + state + `"}]`)}, true, nil
				}
				switch {
				case strings.HasSuffix(ask.request, "/containers/def/"+c.verb):
					sent = true
					return answered{Status: 204}, true, c.answer
				case strings.Contains(ask.request, "/containers/def/json"):
					return answered{Status: 200, Body: []byte(`{"State": {"StartedAt": "` + estateNow.Add(c.started).Format(time.RFC3339Nano) + `"}}`)}, true, nil
				case !strings.Contains(ask.request, "/containers/json"):
					return answered{}, false, nil
				case !sent:
					return listed("running")
				}
				read++
				if c.read(read) == "" {
					return answered{}, true, lost
				}
				return listed(c.read(read))
			}
			input := runtime.Pending_Input{}
			if err := input.FromStopInput(runtime.StopInput{CarriesDocker: c.carries}); err != nil {
				t.Fatal(err)
			}
			controller := e.controller()
			synctest.Test(t, func(t *testing.T) {
				ctx := runtime.WithPending(t.Context(), runtime.Pending{Input: &input, Verification: &runtime.Verification{TimeoutSeconds: 30, IntervalSeconds: 5}})
				from := time.Now()
				_, err := controller.runAction(ctx, runtime.ResourceKindPortainerContainer, c.verb, Object{"connection_ref": "portainer", "host": "edge", "name": "web"}, nil)
				if (err == nil) != c.done || time.Since(from) != c.took {
					t.Errorf("after %s: %v", time.Since(from), err)
				}
			})
		})
	}
}
