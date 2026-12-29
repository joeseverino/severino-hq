package runtime

import (
	"bytes"
	"context"
	"encoding/json"
	jsonv2 "encoding/json/v2"
	"errors"
	"fmt"
	"io"
	"mime"
	"net/http"
	"os"
	"time"

	"github.com/joeseverino/severino-hq/controller/internal/bounded"
	"github.com/joeseverino/severino-hq/controller/internal/mask"
)

// SocketBridge keeps Django as the transaction and persistence owner. It
// reaches the bridge application HQ's running process serves on a private
// Unix socket, so a call costs the work it asks for: nothing is started.
//
// Requests are built by the client generated from the contract. Every
// connection is made through DialTrusted, which refuses a socket this account
// should not trust; there is no other way to reach HQ and no fallback.
type SocketBridge struct {
	client  *Client
	Timeout time.Duration
}

type BridgeError struct{ Message string }

func (e *BridgeError) Error() string { return e.Message }

// BridgeRefusal is a call HQ will not take, however often it is made.
type BridgeRefusal struct{ BridgeError }

func (e *BridgeRefusal) Unwrap() error { return &e.BridgeError }

// bridgeOrigin is the URL the generated client builds on. The socket decides
// where a request goes; the name only fills the Host header.
const bridgeOrigin = "http://hq-bridge"

// problemLimit bounds what is read of a refusal.
const problemLimit = 64 << 10

// NewSocketBridge is the bridge at a socket path, reached as this account.
func NewSocketBridge(path string) (*SocketBridge, error) {
	if path == "" {
		return nil, &BridgeError{"SEVERINO_BRIDGE_SOCKET must name HQ's bridge socket"}
	}
	transport := &http.Transport{
		DialContext: DialTrusted(path, os.Geteuid()),
		// One connection per call: each is checked as it is made, and none is
		// held idle for HQ to close under a request.
		DisableKeepAlives:  true,
		DisableCompression: true,
		Proxy:              nil,
	}
	client, err := NewClient(bridgeOrigin, WithHTTPClient(&http.Client{
		Transport: transport,
		// The bridge answers; it never sends the controller elsewhere.
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}))
	if err != nil {
		return nil, &BridgeError{"bridge client could not be built"}
	}
	return &SocketBridge{client: client}, nil
}

// send is one generated request method, bound to its parameters. A method that
// takes a body and no parameters is one as it stands.
type send func(ctx context.Context, contentType string, body io.Reader, editors ...RequestEditorFn) (*http.Response, error)

// posting is a method that takes parameters and a body, bound to params.
func posting[P any](params *P, method func(context.Context, *P, string, io.Reader, ...RequestEditorFn) (*http.Response, error)) send {
	return func(ctx context.Context, contentType string, body io.Reader, editors ...RequestEditorFn) (*http.Response, error) {
		return method(ctx, params, contentType, body, editors...)
	}
}

// asking is a method that takes parameters alone, bound to params.
func asking[P any](params *P, method func(context.Context, *P, ...RequestEditorFn) (*http.Response, error)) send {
	return func(ctx context.Context, _ string, _ io.Reader, editors ...RequestEditorFn) (*http.Response, error) {
		return method(ctx, params, editors...)
	}
}

// plain is a method that takes neither.
func plain(method func(context.Context, ...RequestEditorFn) (*http.Response, error)) send {
	return func(ctx context.Context, _ string, _ io.Reader, editors ...RequestEditorFn) (*http.Response, error) {
		return method(ctx, editors...)
	}
}

// EncodePayload is a payload as HQ receives it: in encoding/json's shape,
// except that an empty list or map is [] or {}, never null, since HQ's models
// take a list or a map where a status or record declares one and refuse null.
func EncodePayload(payload any) ([]byte, error) {
	return jsonv2.Marshal(payload, json.DefaultOptionsV1(), jsonv2.FormatNilSliceAsNull(false), jsonv2.FormatNilMapAsNull(false))
}

// call runs one action under the bridge's deadline and decodes its answer.
func call(ctx context.Context, b *SocketBridge, payload, result any, request send) error {
	var body io.Reader
	if payload != nil {
		encoded, err := EncodePayload(payload)
		if err != nil {
			return fmt.Errorf("encode bridge payload: %w", err)
		}
		// Everything this process reports reaches HQ here, so every learned
		// secret is struck here, in its JSON form among the others.
		encoded = []byte(mask.Text(string(encoded)))
		if !json.Valid(encoded) {
			// Only a secret that spans the payload's own quotes or braces
			// strikes JSON apart; such a payload is not sent.
			return &BridgeRefusal{BridgeError{"bridge payload could not be sent without a secret it holds"}}
		}
		if len(encoded) > MaxBridgeOutput {
			return &BridgeRefusal{BridgeError{"bridge payload is too large"}}
		}
		body = bytes.NewReader(encoded)
	}
	timeout := b.Timeout
	if timeout == 0 {
		timeout = BridgeTimeout
	}
	ctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	response, err := request(ctx, "application/json", body)
	if err != nil {
		return bridgeFailure(ctx, err)
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusOK {
		return refusal(response)
	}
	if kind, _, _ := mime.ParseMediaType(response.Header.Get("Content-Type")); kind != "application/json" {
		return &BridgeError{"bridge answer does not match the contract: not JSON"}
	}
	answer, err := bounded.Read(response.Body, MaxBridgeOutput, &BridgeError{"bridge returned too much data"})
	if err != nil {
		return bridgeFailure(ctx, err)
	}
	if result == nil {
		result = new(any)
	}
	// Strict: a field the contract does not declare is drift, refused here
	// rather than dropped. This stays on v1 because the generated types hold
	// `any` and map fields whose numbers must stay exact, and v2 has no
	// UseNumber.
	decoder := json.NewDecoder(bytes.NewReader(answer))
	decoder.UseNumber()
	decoder.DisallowUnknownFields() //nolint:forbidigo // UseNumber is v1's alone; see above.
	if err := decoder.Decode(result); err != nil {
		return &BridgeError{"bridge answer does not match the contract: " + err.Error()}
	}
	if err := decoder.Decode(new(any)); err != io.EOF {
		return &BridgeError{"bridge returned trailing data"}
	}
	return nil
}

// fetch runs one action whose answer is a T.
func fetch[T any](ctx context.Context, b *SocketBridge, payload any, request send) (T, error) {
	var answered T
	err := call(ctx, b, payload, &answered, request)
	return answered, err
}

// bridgeFailure names why a call got no answer: the deadline, a socket this
// account will not trust, or a bridge that is not there.
func bridgeFailure(ctx context.Context, err error) error {
	if ctx.Err() != nil {
		return &BridgeError{"bridge did not complete before its deadline"}
	}
	if refused, ok := errors.AsType[*BridgeError](err); ok {
		return refused
	}
	return &BridgeError{"bridge call failed before HQ answered"}
}

// refusal is HQ's problem document as the error the worker reports.
func refusal(response *http.Response) error {
	var problem Problem
	raw, _ := io.ReadAll(io.LimitReader(response.Body, problemLimit))
	if json.Unmarshal(raw, &problem) != nil || problem.Detail == "" {
		problem.Detail = http.StatusText(response.StatusCode)
	}
	said := BridgeError{"bridge failed: " + Clip(problem.Detail, VerdictLimit)}
	if response.StatusCode < http.StatusInternalServerError {
		return &BridgeRefusal{said}
	}
	return &said
}

func (b *SocketBridge) Registry(ctx context.Context) (ControllerRegistry, error) {
	return fetch[ControllerRegistry](ctx, b, nil, plain(b.client.Registry))
}

// PassDue answers whether a controller pass would find anything to do.
func (b *SocketBridge) PassDue(ctx context.Context) (PassDue, error) {
	return fetch[PassDue](ctx, b, nil, plain(b.client.PassDue))
}

// Waiting answers which of profiles have queued work their worker would claim.
func (b *SocketBridge) Waiting(ctx context.Context, profiles []string) ([]string, error) {
	waiting, err := fetch[Waiting](ctx, b, nil, asking(&WaitingParams{Profile: profiles}, b.client.Waiting))
	return waiting.Profiles, err
}

func (b *SocketBridge) Claim(ctx context.Context, controllerID string, capabilities []string) (Pending, error) {
	return fetch[Pending](ctx, b, nil, asking(&ClaimParams{ControllerID: controllerID, LeaseSeconds: ClaimLeaseSeconds, Capability: capabilities}, b.client.Claim))
}

// Renew extends the lease on an operation this controller claimed, and says
// what it did so far where progress does.
func (b *SocketBridge) Renew(ctx context.Context, controllerID, operation string, progress RunProgress) error {
	return call(ctx, b, progress, nil, posting(&RenewParams{ControllerID: controllerID, Operation: operation, LeaseSeconds: ClaimLeaseSeconds}, b.client.RenewWithBody))
}

func (b *SocketBridge) Report(ctx context.Context, controllerID, operation string, report ControllerReport) error {
	return call(ctx, b, report, nil, posting(&ReportParams{ControllerID: controllerID, Operation: operation}, b.client.ReportWithBody))
}

// KeepGrant hands HQ a person's GitHub grant, and answers why where HQ does not
// keep it, "" where it does.
func (b *SocketBridge) KeepGrant(ctx context.Context, controllerID, operation string, kept GitHubGrantKept) (string, error) {
	answer, err := fetch[GitHubGrantAnswer](ctx, b, kept, posting(&KeepGrantParams{ControllerID: controllerID, Operation: operation}, b.client.KeepGrantWithBody))
	return answer.Refused, err
}

func (b *SocketBridge) Schedule(ctx context.Context, controllerID string) error {
	return call(ctx, b, nil, nil, asking(&ScheduleParams{ControllerID: controllerID}, b.client.Schedule))
}

// Job asks HQ to do one piece of scheduled work and answers how it ended.
func (b *SocketBridge) Job(ctx context.Context, name string) (JobOutcome, error) {
	return fetch[JobOutcome](ctx, b, nil, asking(&JobParams{Name: name}, b.client.Job))
}

// Events tells HQ what one source was told happened. A batch with no events
// says the source is listening.
func (b *SocketBridge) Events(ctx context.Context, batch InboundBatch) error {
	return call(ctx, b, batch, nil, b.client.EventsWithBody)
}

// LastEvent is the last event HQ took of source's log, zero for none.
func (b *SocketBridge) LastEvent(ctx context.Context, source InboundSource) (LastEvent, error) {
	return fetch[LastEvent](ctx, b, nil, asking(&LastEventParams{Source: source}, b.client.LastEvent))
}

func (b *SocketBridge) SweepDue(ctx context.Context, controllerID string) (SweepVerdict, error) {
	return fetch[SweepVerdict](ctx, b, nil, asking(&SweepDueParams{ControllerID: controllerID}, b.client.SweepDue))
}

func (b *SocketBridge) GlancePlan(ctx context.Context, controllerID string) (GlancePlan, error) {
	return fetch[GlancePlan](ctx, b, nil, asking(&GlancePlanParams{ControllerID: controllerID}, b.client.GlancePlan))
}

func (b *SocketBridge) Glance(ctx context.Context, controllerID string, observations GlanceObservations) error {
	return call(ctx, b, observations, nil, posting(&GlanceParams{ControllerID: controllerID}, b.client.GlanceWithBody))
}

func (b *SocketBridge) Connections(ctx context.Context, controllerID string, records []ConnectionRecord) error {
	return call(ctx, b, records, nil, posting(&ConnectionsParams{ControllerID: controllerID}, b.client.ConnectionsWithBody))
}

func (b *SocketBridge) Inventory(ctx context.Context, controllerID string, inventory Inventory) error {
	return call(ctx, b, inventory, nil, posting(&InventoryParams{ControllerID: controllerID}, b.client.InventoryWithBody))
}

func (b *SocketBridge) AnalyticsPlan(ctx context.Context, sites []AnalyticsSiteIdentity) (AnalyticsPlan, error) {
	return fetch[AnalyticsPlan](ctx, b, sites, b.client.AnalyticsPlanWithBody)
}

func (b *SocketBridge) Analytics(ctx context.Context, controllerID string, readings AnalyticsReadings) error {
	return call(ctx, b, readings, nil, posting(&AnalyticsParams{ControllerID: controllerID}, b.client.AnalyticsWithBody))
}

func (b *SocketBridge) Steps(ctx context.Context, controllerID string, failures []StepFailure) error {
	return call(ctx, b, failures, nil, posting(&StepsParams{ControllerID: controllerID}, b.client.StepsWithBody))
}
