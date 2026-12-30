// Package runtime implements the controller's one-shot execution contract.
package runtime

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"reflect"
	"strconv"
	"strings"
	"time"
)

// MustRecord panics unless T is the record the contract names for the kind:
// HQ drops what any other holds beside it.
func MustRecord[T any](kind ResourceKind) { MustBe(kind, "Record", reflect.TypeFor[T]()) }

var inKindsName = strings.NewReplacer(".", "", "_", "")

// MustBe panics unless held is what the contract names for the kind, its Record
// or its Spec.
func MustBe(kind ResourceKind, named string, held reflect.Type) {
	if !strings.EqualFold(held.Name(), inKindsName.Replace(string(kind))+named) || held.PkgPath() != reflect.TypeFor[Inventory]().PkgPath() {
		panic(held.String() + " is not the contract's " + named + " of " + string(kind))
	}
}

type Object = map[string]any

type Result struct {
	Changed    bool        `json:"changed"`
	Status     any         `json:"status"` // kind-specific; marshaled as the report's status
	Conditions []Condition `json:"conditions"`
	Message    string      `json:"message"`
}

// ProviderError is a failure a provider answered with, or one met reaching it.
// Failure is the contract's class; a credential or permission failure is also
// a refusal. Wrap it with context (fmt.Errorf("...: %w", err)); Classify reads
// it back at the report boundary.
type ProviderError struct {
	Message    string
	Failure    FailureClass
	Status     any    // a partial status an action reports with its failure
	HTTPStatus int    // the provider's non-2xx answer, when it gave one
	Body       []byte // that answer's body, bounded; some providers explain a refusal there
	Err        error  // the cause, when there is one
	Unsent     bool   // no connection opened, so the provider was asked nothing
	// Limited is a stop for an allowance spent, the provider's or the
	// controller's own budget for it: nothing is wrong, the last reading
	// stands and the next sweep reads again.
	Limited bool
	// RetryAt is the moment the provider named for asking again, zero where
	// it named none.
	RetryAt time.Time
}

func (e *ProviderError) Error() string {
	switch {
	case e.Err == nil:
		return e.Message
	case e.Message == "":
		return e.Err.Error()
	}
	return e.Message + ": " + e.Err.Error()
}

func (e *ProviderError) Unwrap() error { return e.Err }

// Told is the refusal with the provider's own words for it as its cause, so
// a page says HQ's Message and keeps the provider's a click deeper (Said):
// what a provider says never stands as HQ's sentence. No words keep it as it is.
func (e *ProviderError) Told(words string) *ProviderError {
	told := *e
	if words != "" {
		told.Err = errors.New(words)
	}
	return &told
}

// Of is what a provider's answer means, by its status: the one place HQ words
// one. who is the provider's name and asked what was asked of it; needs is
// what HQ knows a refusal takes to lift, "" for nothing. The status and what
// the provider said are the detail behind the sentence (Told).
func (e *ProviderError) Of(who, asked, needs, said string) *ProviderError {
	answer := *e
	switch {
	case e.HTTPStatus >= 500 || strings.HasPrefix(strings.ToLower(said), "internal error"):
		answer.Message = who + " failed to answer " + asked
	case e.HTTPStatus == http.StatusTooManyRequests:
		answer.Message = who + " asked HQ to slow down"
	default:
		if e.Failure == FailureClassCredential {
			asked = "HQ's credential"
		}
		answer.Message = who + " refused " + asked
		if needs != "" {
			answer.Message += ": " + needs
		}
	}
	if e.HTTPStatus != 0 {
		said = strings.TrimSuffix(fmt.Sprintf("HTTP %d: %s", e.HTTPStatus, said), ": ")
	}
	return answer.Told(said)
}

// Refusal is the failure as a refusal, or unclassified when it is not one.
func (e *ProviderError) Refusal() Refusal {
	switch e.Failure {
	case FailureClassCredential:
		return RefusalCredential
	case FailureClassPermission:
		return RefusalPermission
	}
	return RefusalUnclassified
}

// Classify is the one place an error becomes the contract's failure fields:
// its class and its refusal. An error with no ProviderError in its chain is
// unclassified.
func Classify(err error) (FailureClass, Refusal) {
	var provider *ProviderError
	if !errors.As(err, &provider) {
		return FailureClassUnclassified, RefusalUnclassified
	}
	return provider.Failure, provider.Refusal()
}

// Words is a failure HQ states in its own words, matched with errors.Is. As a
// ProviderError's cause it is the reason, never the detail.
type Words string

func (w Words) Error() string { return string(w) }

// Said is an error as the report carries it: HQ's words for what failed, and
// the cause's own text apart, so a page draws the first and keeps the second a
// click deeper. An error with no ProviderError wrapping a cause of another's
// making is all reason.
func Said(err error) (reason, detail string) {
	whole := err.Error()
	var provider *ProviderError
	var words Words
	if !errors.As(err, &provider) || provider.Message == "" || provider.Err == nil || errors.As(provider.Err, &words) {
		return whole, ""
	}
	cause := provider.Err.Error()
	if reason, ok := strings.CutSuffix(whole, ": "+cause); ok {
		return reason, cause
	}
	return whole, ""
}

// RetryAt is the moment the provider behind err named for asking again, zero
// where it named none.
func RetryAt(err error) time.Time {
	if provider, ok := errors.AsType[*ProviderError](err); ok {
		return provider.RetryAt
	}
	return time.Time{}
}

// RetryAfter is the moment an answer's Retry-After header asks to wait until,
// in either of its forms (RFC 9110 10.2.3), zero where it asks for no wait.
func RetryAfter(header http.Header, now time.Time) time.Time {
	asked := header.Get("Retry-After")
	if seconds, err := strconv.Atoi(asked); err == nil && seconds >= 0 {
		return now.Add(time.Duration(seconds) * time.Second).UTC()
	}
	if at, err := http.ParseTime(asked); err == nil {
		return at.UTC()
	}
	return time.Time{}
}

// RefusedAnswer is a provider's non-2xx answer, with the moment its header
// names for asking again.
func RefusedAnswer(response *http.Response) *ProviderError {
	refusal := HTTPRefusal(response.StatusCode)
	refusal.RetryAt = RetryAfter(response.Header, time.Now())
	return refusal
}

// HTTPRefusal is a provider's non-2xx answer: 401 refuses the credential, 403
// the permission, and another status says nothing of either.
func HTTPRefusal(code int) *ProviderError {
	failure := map[int]FailureClass{401: FailureClassCredential, 403: FailureClassPermission}[code]
	return (&ProviderError{Failure: failure, HTTPStatus: code}).Of("the service", "the request", "", "")
}

// Bridge is HQ as the worker sees it: one method per action of the contract
// the worker calls, and nothing else.
type Bridge interface {
	Claim(ctx context.Context, controllerID string, capabilities []string) (Pending, error)
	Renew(ctx context.Context, controllerID, operation string, progress RunProgress) error
	Report(ctx context.Context, controllerID, operation string, report ControllerReport) error
	KeepGrant(ctx context.Context, controllerID, operation string, kept GitHubGrantKept) (GitHubGrantAnswer, error)
	Schedule(ctx context.Context, controllerID string) error
	SweepDue(ctx context.Context, controllerID string) (SweepVerdict, error)
	GlancePlan(ctx context.Context, controllerID string) (GlancePlan, error)
	Glance(ctx context.Context, controllerID string, observations GlanceObservations) error
	Connections(ctx context.Context, controllerID string, records []ConnectionRecord) error
	Inventory(ctx context.Context, controllerID string, inventory Inventory) error
	AnalyticsPlan(ctx context.Context, sites []AnalyticsSiteIdentity) (AnalyticsPlan, error)
	Analytics(ctx context.Context, controllerID string, readings AnalyticsReadings) error
	Steps(ctx context.Context, controllerID string, failures []StepFailure) error
}

// Providers owns external I/O. The worker owns order, claims and reports.
type Providers interface {
	Capabilities() []Capability
	Execute(context.Context, Resource, string) (Result, error)
	Connections(context.Context, []string) ([]ConnectionRecord, error)
	// Inventory reads the kinds HQ named, and each of its subjects whether or
	// not it moved. Once GivesWay, it starts no more and answers with those it read.
	Inventory(ctx context.Context, read SweepRead) (Inventory, error)
	AnalyticsSites(context.Context) ([]AnalyticsSiteIdentity, error)
	Analytics(context.Context, []AnalyticsSiteIdentity, []AnalyticsWindow) (AnalyticsReadings, error)
	Glance(context.Context, GlancePlan) (GlanceObservations, error)
	StepFailures() []StepFailure
	// BeginSnapshot starts a sweep's reads by plan: what is read through the
	// context it returns is read once for the sweep, and the function ends it.
	BeginSnapshot(context.Context, SweepPlan) (context.Context, func())
}

// Unsealer opens a value HQ sealed to this controller, and seals one to it
// again: an *Opener, or
// Unopenable when the run's keys could not be read.
type Unsealer interface {
	Open(sealed, resourceKey, slot string) ([]byte, error)
	Seal(like string, plaintext []byte, resourceKey, slot string) (string, error)
}

// Unopenable opens nothing, and says why with Err.
type Unopenable struct{ Err error }

func (u Unopenable) Open(string, string, string) ([]byte, error) { return nil, u.Err }

func (u Unopenable) Seal(string, []byte, string, string) (string, error) { return "", u.Err }

func isNetworkFailure(c ConnectionRecord) bool { return !c.OK && c.Failure == FailureClassNetwork }

func probeHealth(connections []ConnectionRecord) (bool, []string) {
	tried, network := 0, 0
	warnings := []string{}
	for _, connection := range connections {
		if !connection.Probed {
			continue
		}
		tried++
		if connection.OK {
			continue
		}
		if !isNetworkFailure(connection) {
			return false, []string{}
		}
		network++
		warnings = append(warnings, connection.ConnectionRef+": "+connection.Detail)
	}
	if network > 0 && network == tried {
		return false, []string{}
	}
	return true, warnings
}
