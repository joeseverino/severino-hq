package providers

import (
	"cmp"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"os"
	"reflect"
	"regexp"
	"slices"
	"strings"
	"testing"
	"testing/synctest"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// actionCase is one resource as HQ declares it, what its provider holds, and
// all that applying it sends there.
type actionCase struct {
	Case string  `json:"case"`
	Spec Object  `json:"spec"`
	Seen Object  `json:"observed"`
	With replies `json:"with"`
	// Input is what the operation binds to, where its action is held to one.
	Input *runtime.Pending_Input `json:"input"`
	// Callbacks is what HQ hands an apply of its API in Pocket ID beside its spec.
	Callbacks map[string][]string `json:"callbacks"`
	// Plan is what HQ plans, where the case is about it.
	Plan json.RawMessage `json:"plan"`
	// Sends is each write in order: its request, its body, and what holds it,
	// if anything: the version it names, or what its GitHub token grants.
	Sends [][]json.RawMessage `json:"sends"`
	// Unchanged is a write that found nothing to change.
	Unchanged bool `json:"unchanged"`
	// Undone is what puts it back when a later request is refused, alone or
	// after all it sends where the refusal is told only once that is sent.
	Undone [][]json.RawMessage `json:"undone"`
	// Without is each request it goes on without when refused, and why, or
	// refuses in its own words.
	Without map[string]string `json:"without"`
	// Apart is that it acts on places that do not wait on each other: a
	// request refused costs its own, put back or left, and the rest go on.
	Apart bool `json:"apart"`
	// Again says why applying it twice acts twice.
	Again string `json:"again"`
	// Error is part of what the refusal says.
	Error  string `json:"error"`
	Status Object `json:"status"`
	// Condition is where it leaves the resource, when not ready.
	Condition runtime.ConditionType `json:"condition"`
}

// asks matches each request that is no GET and changes nothing.
var asks = regexp.MustCompile(`/(oauth|oidc)/token$|/api/tokens$|/access_tokens$|/graphql\?|/acl/preview|\?SELECT|^op read|^op item get|^TLS |^ssh \S+ (preflight|routes|sites|snapshot)$`)

func (a asked) writes() bool {
	return !strings.HasPrefix(a.request, "GET ") && !asks.MatchString(a.request)
}

// wrote is each write the estate was sent since the first after requests.
func (e *estate) wrote(after int) []asked {
	e.mu.Lock()
	defer e.mu.Unlock()
	return slices.DeleteFunc(slices.Clone(e.asked[after:]), func(a asked) bool { return !a.writes() })
}

// casesOf is a table of testdata.
func casesOf[T any](t *testing.T, name string) map[string][]T {
	t.Helper()
	data, err := os.ReadFile("testdata/" + name)
	if err != nil {
		t.Fatal(err)
	}
	var cases map[string][]T
	if err := json.Unmarshal([]byte(certificates().Replace(string(data))), &cases); err != nil {
		t.Fatal(err)
	}
	return cases
}

// Every action the registry holds, for each case of it: applying sends
// exactly what differs, and applying again sends nothing. A request it makes that is refused is its
// error, said as its class, with nothing sent after it.
func TestEveryActionWritesOnlyWhatDiffers(t *testing.T) {
	cases := casesOf[actionCase](t, "actions.json")
	for key := range newEstate(t).controller().actions {
		action := string(key.kind) + ":" + key.action
		t.Run(action, func(t *testing.T) {
			if !slices.ContainsFunc(cases[action], func(c actionCase) bool { return len(c.Sends) > 0 }) {
				t.Error("no case of it writes")
			}
			for _, c := range cases[action] {
				t.Run(c.Case, func(t *testing.T) {
					t.Parallel()
					c.holds(t, key)
				})
			}
		})
	}
}

func (c actionCase) holds(t *testing.T, key actionKey) {
	// The bubble's clock passes whatever an action waits for.
	run := func(e *estate, controller *Controller, seen Object) (result Result, err error) {
		synctest.Test(t, func(t *testing.T) {
			ctx := runtime.WithPending(t.Context(), runtime.Pending{Operation: &runtime.Operation{ID: "asked"}, OptedIn: e.plan.OptedIn, Input: c.Input, Callbacks: c.Callbacks, Verification: &runtime.Verification{TimeoutSeconds: 30, IntervalSeconds: 5}})
			result, err = controller.runAction(ctx, key.kind, key.action, c.Spec, seen)
		})
		return result, err
	}
	// Without's requests by the names the estate gives them.
	without := map[string]bool{}
	for request := range c.Without {
		without[named(request)] = true
	}
	installed := func() *estate {
		e := newEstate(t, c.With)
		e.plans(c.Plan)
		return e
	}
	// What it changes was read before by the same controller, as it stood then.
	e := installed()
	controller, now := e.controller(), e.answers
	e.answers = newEstate(t).answers
	if read := controller.readers[string(key.kind)]; read != nil {
		sweep, done := controller.BeginSnapshot(t.Context(), e.plan)
		if report := controller.readKind(sweep, read); !report.OK {
			t.Fatalf("read %+v", report)
		}
		done()
	}
	e.answers, e.asked = now, nil
	applied, err := run(e, controller, c.Seen)
	if (err == nil) != (c.Error == "") || err != nil && !strings.Contains(err.Error(), c.Error) {
		t.Fatalf("applied: %v, want %q", err, c.Error)
	}
	if strings.Contains(fmt.Sprint(err), neverSaid) {
		t.Errorf("it says a secret: %v", err)
	}
	wrote := e.wrote(0)
	for i := range max(len(wrote), len(c.Sends)) {
		if i >= len(wrote) || i >= len(c.Sends) || !sends(c.Sends[i], wrote[i]) {
			t.Fatalf("sent %v, want %.300s", wrote, c.Sends)
		}
	}
	if refusal, _ := errors.AsType[*ProviderError](err); refusal != nil {
		applied.Status = refusal.Status
	}
	if at := lacks("status", asJSON(c.Status), asJSON(applied.Status)); c.Status != nil && at != "" {
		t.Error(at)
	}
	if err != nil {
		return
	}
	if applied.Changed != (len(wrote) > 0 && !c.Unchanged) {
		t.Errorf("applied %+v", applied)
	}
	if where := applied.Conditions; len(where) > 0 && where[0].Type != cmp.Or(c.Condition, runtime.ConditionReady) {
		t.Errorf("left it %s", where[0].Type)
	}
	made := e.requests()
	if c.Again == "" {
		seen, _ := asJSON(applied.Status).(map[string]any)
		if again, err := run(e, controller, seen); err != nil || again.Changed || len(e.wrote(len(made))) > 0 {
			t.Errorf("applied again: %+v, %v, sent %v", again, err, e.wrote(len(made)))
		}
	}
	for _, request := range slices.Compact(slices.Sorted(slices.Values(made))) {
		for _, bad := range refusalsOf(request) {
			bad.fault.request = request
			own := installed()
			own.fault = &bad.fault
			left, err := run(own, own.controller(), c.Seen)
			if wrote := own.wrote(0); err == nil && without[request] && (len(wrote) == 0 || len(wrote) == len(c.Sends)) {
				continue
			} else if c.Apart && (err != nil || left.Conditions[0].Type == runtime.ConditionDegraded) {
				for _, write := range wrote {
					if !slices.ContainsFunc(slices.Concat(c.Sends, c.Undone), func(said []json.RawMessage) bool { return sends(said, write) }) {
						t.Errorf("%s of %s, and it wrote %v", bad.how, request, write)
					}
				}
				continue
			}
			after := own.requests()[slices.Index(own.requests(), request)+1:]
			if class, _ := runtime.Classify(err); err == nil || bad.classes != nil && !slices.Contains(bad.classes, class) {
				t.Errorf("%s of %s is %q: %v", bad.how, request, class, err)
			}
			wrote := own.wrote(len(own.asked) - len(after))
			undone := c.Undone
			if len(undone) > 0 && len(wrote) > len(undone) {
				undone = slices.Concat(c.Sends, undone)
			}
			for i, wrote := range wrote {
				if i >= len(undone) || !sends(undone[i], wrote) {
					t.Errorf("%s of %s, and it wrote %v", bad.how, request, wrote)
				}
			}
		}
	}
}

// sends is whether write is the one a case says.
func sends(said []json.RawMessage, write asked) bool {
	var request string
	var want, got any
	_ = json.Unmarshal(said[0], &request)
	_ = json.Unmarshal(said[1], &want)
	held := write.holds == ""
	if len(said) > 2 {
		var holds, version any
		_ = json.Unmarshal(said[2], &holds)
		_ = json.Unmarshal([]byte(write.holds), &version)
		held = holds == any(write.holds) || reflect.DeepEqual(holds, version)
	}
	if json.Unmarshal([]byte(write.sent), &got) != nil && write.sent != "" {
		got = write.sent
	}
	return named(request) == write.request && held && reflect.DeepEqual(want, got)
}

// readingCase is what a provider answers and what a kind reads of it.
type readingCase struct {
	Case string          `json:"case"`
	With replies         `json:"with"`
	Plan json.RawMessage `json:"plan"`
	// Records is each record by the members the case is about; one that is
	// null is not said.
	Records []Object `json:"records"`
	Refused []Object `json:"refused"`
	Error   string   `json:"error"`
}

// Each case is what one kind makes of its provider's answers that its types do
// not say: what it joins, normalizes, leaves out, or leaves unread.
func TestAKindReadsWhatItsProviderAnswers(t *testing.T) {
	for kind, cases := range casesOf[readingCase](t, "readings.json") {
		for _, c := range cases {
			t.Run(kind+" "+c.Case, func(t *testing.T) {
				t.Parallel()
				e := newEstate(t, c.With)
				e.plans(c.Plan)
				var report runtime.KindReport
				if provider, probed := strings.CutPrefix(kind, "probe "); probed {
					report = e.probed(provider)
				} else {
					report = e.read(runtime.ResourceKind(kind))
				}
				if report.OK != (c.Error == "") || !strings.Contains(report.Error, c.Error) {
					t.Fatalf("read %+v, want %q", report, c.Error)
				}
				sent, err := runtime.EncodePayload(report)
				if err != nil {
					t.Fatal(err)
				}
				var got readingCase
				var parts struct {
					Refused []Object `json:"refused_parts"`
				}
				if err := json.Unmarshal(sent, &got); err != nil {
					t.Fatal(err)
				}
				_ = json.Unmarshal(sent, &parts)
				if at := lacks("records", asJSON(c.Records), asJSON(got.Records)); c.Records != nil && at != "" {
					t.Error(at)
				}
				refused := parts.Refused
				// A read refused whole says why in its error; who refused it is the connections walk's to hold.
				if (report.OK || c.Refused != nil) && (len(refused) != len(c.Refused) || slices.ContainsFunc(c.Refused, func(want Object) bool {
					return !slices.ContainsFunc(refused, func(got Object) bool { return lacks("", asJSON(want), asJSON(got)) == "" })
				})) {
					t.Errorf("refused %v, want %v", refused, c.Refused)
				}
			})
		}
	}
}

// lacks is where got does not say what want does: each member want names, and
// each item of a list, in order.
func lacks(at string, want, got any) string {
	switch want := want.(type) {
	case map[string]any:
		got, _ := got.(map[string]any)
		for _, name := range slices.Sorted(maps.Keys(want)) {
			if found := lacks(at+"."+name, want[name], got[name]); found != "" {
				return found
			}
		}
		return ""
	case []any:
		if got, _ := got.([]any); len(got) == len(want) {
			for i := range want {
				if found := lacks(at, want[i], got[i]); found != "" {
					return found
				}
			}
			return ""
		}
	}
	if want == nil && got == nil || reflect.DeepEqual(want, got) {
		return ""
	}
	sent, _ := json.Marshal(got)
	wanted, _ := json.Marshal(want)
	return at + " is " + string(sent) + ", not " + string(wanted)
}

// asJSON is v as the generic JSON value it marshals to: what leaves the controller.
func asJSON(v any) any {
	data, _ := json.Marshal(v)
	var out any
	_ = json.Unmarshal(data, &out)
	return out
}
