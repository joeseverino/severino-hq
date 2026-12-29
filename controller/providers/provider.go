// Package providers contains native controller integrations. It has no database
// access; desired state and policy arrive through HQ's bridge contract.
package providers

import (
	"cmp"
	"context"
	"crypto/x509"
	"encoding/json"
	jsonv2 "encoding/json/v2"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"reflect"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/joeseverino/severino-hq/controller/host"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

type Object = runtime.Object
type Result = runtime.Result
type Condition = runtime.Condition
type ProviderError = runtime.ProviderError

// decodeAs decodes one answer into T; an answer of another shape is a
// ProviderError carrying message, so each provider words its own refusal.
func decodeAs[T any](raw []byte, message string) (T, error) {
	var out T
	if err := json.Unmarshal(raw, &out); err != nil {
		return out, &ProviderError{Message: message, Err: err}
	}
	return out, nil
}

// readRefused is why what could not be read, with the permission it needs where
// one was refused.
func readRefused(err error, what, needs string) error {
	if refused, ok := errors.AsType[*ProviderError](err); !ok {
		return &ProviderError{Message: what, Err: err}
	} else if refused.Failure == runtime.FailureClassPermission {
		lacking := *refused
		lacking.Message += ": it needs " + needs
		err = &lacking
	}
	return fmt.Errorf("%s: %w", what, err)
}

// recast is an answer as the contract's type that names the same JSON.
func recast[T any](from any) (T, error) {
	var found T
	data, err := json.Marshal(from)
	if err == nil {
		err = json.Unmarshal(data, &found)
	}
	return found, err
}

// recordsOf is each entry of a list as its record, or the first entry's
// refusal: a list with a malformed entry is not read at all.
func recordsOf[T, R any](items []T, record func(T) (R, error)) ([]R, error) {
	out := make([]R, 0, len(items))
	for _, item := range items {
		rec, err := record(item)
		if err != nil {
			return nil, err
		}
		out = append(out, rec)
	}
	return out, nil
}

// Transport answers with validated, undecoded JSON; each provider decodes it
// into its own response type. The payload is a provider request struct, url.Values or a string.
type Transport interface {
	Request(context.Context, string, string, map[string]string, any) (json.RawMessage, error)
	// Exchange is Request with the answer's status and headers, which a
	// refusal keeps too: the ETag of the version read, what a rate limit has left.
	Exchange(ctx context.Context, address, method string, headers map[string]string, payload any) (runtime.Answer, error)
	// Download reads the body behind a signed link address hands out, cut at
	// limit bytes, with none of headers sent past the link.
	Download(ctx context.Context, address string, headers map[string]string, limit int64, read func(io.Reader) error) (runtime.Answer, error)
}

// Action is a registered handler as the controller dispatches it: the
// resource's spec and observed payloads, opaque in the bridge contract. Handlers
// are written against their kind's types and registered through act, which
// decodes once, here at the boundary.
type Action func(context.Context, Object, Object) (Result, error)

// act registers handler for one of the actions the contract names. The spec
// decodes into S, the contract's type for the kind's, and the observed payload
// into O. A spec that does not decode is refused with the decoder's own error.
// An observed payload is what HQ stored of an earlier read, so one that does
// not decode is read as far as it goes, as an unobserved resource is.
func act[S, O any](r *Registry, action runtime.ResourceAction, handler func(context.Context, S, O) (Result, error)) {
	actRefusing(r, action, handler, "")
}

// actRefusing is act with a spec that does not decode refused in invalid's
// words.
func actRefusing[S, O any](r *Registry, action runtime.ResourceAction, handler func(context.Context, S, O) (Result, error), invalid string) {
	name, verb, _ := strings.Cut(string(action), ":")
	kind := runtime.ResourceKind(name)
	mustSpec(kind, reflect.TypeFor[S]())
	r.action(kind, verb, func(ctx context.Context, rawSpec, rawObserved Object) (Result, error) {
		spec, err := decodePayload[S](rawSpec)
		if err != nil {
			if invalid != "" {
				return Result{}, &ProviderError{Message: invalid}
			}
			return Result{}, err
		}
		return handler(ctx, spec, lastSeen[O](rawObserved))
	})
}

// Reader returns one kind's records, each the contract's type for the kind (read).
type Reader func(context.Context) ([]any, error)
type Probe func(context.Context, string) (ProbeResult, error)

// counted is n and the word that agrees with it.
func counted(n int, one, many string) string {
	if n == 1 {
		return "1 " + one
	}
	return strconv.Itoa(n) + " " + many
}

type ProbeResult struct {
	Detail    string   `json:"detail"`
	Reaches   []string `json:"reaches"`
	ExpiresAt *string  `json:"expires_at,omitempty"` // credential expiry, where the probe reads one
}

type actionKey struct {
	kind   runtime.ResourceKind
	action string
}

type Registry struct {
	Env runtime.Environment
	// Supplied is every connection this run was given, each a typed value.
	Supplied runtime.Connections
	HTTP     Transport
	// Roots is what a server's certificate is trusted by;
	// nil is the system's, as the host lent them (SSL_CERT_FILE).
	Roots    *x509.CertPool
	Now      func() time.Time
	Commands *Commands
	TLS      TLSDialer
	// Resolve returns a name's IPv4 address; nil resolves through DNS.
	Resolve func(ctx context.Context, host string) (string, error)
	// Dial reports whether a TCP connection to address:port is accepted.
	Dial func(ctx context.Context, address string, port int) bool
	// Addresses are this machine's own interface addresses; nil asks the kernel.
	Addresses func() ([]net.Addr, error)
	// Units acts on the systemd unit a container's label names; nil reaches
	// no machine, and a container a unit runs is then left alone.
	Units UnitControl
	// TailnetURL is where the tailnet API lives; empty is the public one.
	TailnetURL string
	// ControllerID names this installation; empty uses HQ_CONTROLLER_ID or the host name.
	ControllerID string
	// Extensions is each extension the running image composes, from HQ's registry.
	Extensions []runtime.AdmittedExtension
	// Opener opens what HQ sealed to this controller; nil opens nothing.
	Opener runtime.Unsealer
	// FeedFetch GETs a calendar feed of at most limit bytes; nil reaches
	// public addresses alone (fetchFeed).
	FeedFetch func(ctx context.Context, address string, limit int64) ([]byte, error)
	// subjects is what of a kind was asked for by itself
	// (runtime.SweepRead), handed to Inventory.
	subjects map[string][]string
	// Picture GETs an image of at most limit bytes: its kind and its bytes. Nil fetches over HTTPS.
	Picture func(ctx context.Context, address string, limit int) (string, []byte, error)
	// ACMEHTTP reaches the certificate authority; nil trusts the controller's roots.
	ACMEHTTP *http.Client
	actions  map[actionKey]Action
	readers  map[string]Reader
	// turns is where in its provider's turn each kind is read, when not first.
	turns  map[string]readTurn
	held   map[string]heldSource
	probes map[runtime.ConnectionProvider]Probe
	// appKeys is each GitHub App's signing key read so far, by its file (appKey).
	appKeys    sync.Map
	snapshotMu sync.Mutex
	// githubLedger is what this sweep has spent of each GitHub App
	// installation's hourly allowance (github_limit.go).
	githubLedger *githubLedger
	// refusedCredentials holds, for this sweep, each Cloudflare credential
	// refused outright, by its ref, and its refusal; nil outside a sweep.
	refusedCredentials map[string]error
	// zoneIDs maps a Cloudflare zone name to its id for the controller's life.
	zoneIDs map[string]string
	// analyticsSites keeps each measured site's account and host between
	// AnalyticsSites and Analytics.
	analyticsSites map[runtime.AnalyticsSiteIdentity]CloudflareAnalyticsSite
}
type cachedRead struct {
	ready chan struct{}
	value any
	err   error
}

func New(env runtime.Environment, held runtime.Connections, transport Transport, roots *x509.CertPool) *Registry {
	r := &Registry{
		Env: env, Supplied: held, HTTP: transport, Roots: roots, Commands: &Commands{Env: env, Supplied: held}, TLS: NetTLSDialer{Roots: roots}, Now: time.Now,
		actions: map[actionKey]Action{}, readers: map[string]Reader{}, turns: map[string]readTurn{}, held: map[string]heldSource{}, probes: map[runtime.ConnectionProvider]Probe{}, zoneIDs: map[string]string{},
	}
	r.admitAdGuard()
	r.admitTailscale()
	r.admitHostReadings()
	r.admitPortainer()
	r.admitHostUnits()
	r.admitCloudflare()
	r.admitTLS()
	r.admitCaddy()
	r.admitGitHub()
	r.admitGitHubProfile()
	r.admitGitHubDependencyRun()
	r.admitForgejo()
	r.admitR2()
	r.admitCalendarFeeds()
	r.admitPocketID()
	return r
}

func (r *Registry) action(kind runtime.ResourceKind, action string, handler Action) {
	key := actionKey{kind, action}
	if _, exists := r.actions[key]; exists {
		panic("duplicate native controller action: " + string(kind) + "/" + action)
	}
	r.actions[key] = handler
}

// mustSpec panics unless held is the spec the contract names for the kind, or
// embeds it first.
func mustSpec(kind runtime.ResourceKind, held reflect.Type) {
	if held.Name() != "" && held.NumField() > 0 && held.Field(0).Anonymous {
		held = held.Field(0).Type
	}
	runtime.MustBe(kind, "Spec", held)
}

// read declares the kind's reader by the type its records are, which is the
// one the contract names for the kind: HQ drops what any other holds beside it.
func read[T any](r *Registry, kind runtime.ResourceKind, records func(context.Context) ([]T, error)) {
	runtime.MustRecord[T](kind)
	if _, exists := r.readers[string(kind)]; exists {
		panic("duplicate native controller reader: " + string(kind))
	}
	r.readers[string(kind)] = func(ctx context.Context) ([]any, error) {
		found, err := records(ctx)
		if err != nil {
			return nil, err
		}
		sent := make([]any, len(found))
		for i, record := range found {
			sent[i] = record
		}
		return sent, nil
	}
}

// readTurn is where in its provider's turn a kind is read: one whose cost is
// its own first, so a reader that spends what a round leaves never starves
// it, then that reader, then the tallies of what both did.
type readTurn int

const (
	_ readTurn = iota // the zero turn, every reader not declared otherwise
	readLeftover
	readTally
)

// leftover declares that the kind's reader spends what its provider's round
// leaves of a limit and carries what the limit stops to the next round, which
// reads it first: it is read after every reader whose cost is its own.
func (r *Registry) leftover(kind runtime.ResourceKind) { r.turns[string(kind)] = readLeftover }

// tally declares that the kind's reader tells what this sweep's other readers
// of its provider did: it is read after them, and whenever any of them is.
func (r *Registry) tally(kind runtime.ResourceKind) { r.turns[string(kind)] = readTally }

// heldSource is a kind read from something this controller was given, not
// only through a connection: a file mounted for it, a plan HQ sent.
type heldSource struct {
	has func(context.Context) bool
	// only is a kind no connection reads: what is held is its whole source.
	only bool
}

// readsHeld declares, beside the kind's reader, that it can also be read
// from what root read on the machine when no connection reads it.
func (r *Registry) readsHeld(kind runtime.ResourceKind) {
	r.declareHeld(kind, heldSource{has: func(context.Context) bool { return host.Holds(r.Env.Held, string(kind)) }})
}

// readsOnlyHeld declares that the kind is read from what this controller
// holds and from nothing else, whatever connections exist.
func (r *Registry) readsOnlyHeld(kind runtime.ResourceKind, has func(context.Context) bool) {
	r.declareHeld(kind, heldSource{has: has, only: true})
}

// readNamed registers the reader of a kind whose whole source is what HQ
// names in a pass's plan, read whatever connections exist.
func readNamed[T, N any](r *Registry, kind runtime.ResourceKind, records func(context.Context) ([]T, error), named func(runtime.SweepPlan) []N) {
	read(r, kind, records)
	r.readsOnlyHeld(kind, func(ctx context.Context) bool { return len(named(planOf(ctx))) > 0 })
}

func (r *Registry) declareHeld(kind runtime.ResourceKind, source heldSource) {
	if _, exists := r.held[string(kind)]; exists {
		panic("duplicate native controller held source: " + string(kind))
	}
	r.held[string(kind)] = source
}

func (r *Registry) probe(provider runtime.ConnectionProvider, handler Probe) {
	if _, exists := r.probes[provider]; exists {
		panic("duplicate native controller probe: " + string(provider))
	}
	r.probes[provider] = handler
}

// BeginSnapshot starts a sweep by HQ's plan: what is read through the context it returns
// is read once for the sweep (cached), and the sweep's ledgers start empty.
// The snapshot rides that context alone, so an operation applied while the
// sweep reads, on a context of its own, neither reads what the sweep cached
// nor leaves its own reads there.
func (r *Registry) BeginSnapshot(ctx context.Context, plan runtime.SweepPlan) (context.Context, func()) {
	r.snapshotMu.Lock()
	r.refusedCredentials = map[string]error{}
	r.githubLedger = nil
	r.snapshotMu.Unlock()
	return context.WithValue(ctx, snapshotKey{}, &snapshot{plan: plan, reads: map[string]*cachedRead{}}), func() {
		r.snapshotMu.Lock()
		r.refusedCredentials = nil
		r.snapshotMu.Unlock()
	}
}

type snapshotKey struct{}

// sweeping is whether ctx is a sweep's, which BeginSnapshot made, rather than
// an operation's.
func sweeping(ctx context.Context) bool { return ctx.Value(snapshotKey{}) != nil }

// planOf is what HQ says the sweep that ctx is of reads by; nothing outside one.
func planOf(ctx context.Context) runtime.SweepPlan {
	if sweep, _ := ctx.Value(snapshotKey{}).(*snapshot); sweep != nil {
		return sweep.plan
	}
	return runtime.SweepPlan{}
}

// snapshot is one sweep's plan, and its reads, by key.
type snapshot struct {
	plan  runtime.SweepPlan
	mu    sync.Mutex
	reads map[string]*cachedRead
}

// cached is load's answer, read once per sweep under key, which names the
// type it holds; outside a sweep's context, read each time.
func cached[T any](ctx context.Context, key string, load func() (T, error)) (T, error) {
	cache, _ := ctx.Value(snapshotKey{}).(*snapshot)
	if cache == nil {
		return load()
	}
	cache.mu.Lock()
	if found := cache.reads[key]; found != nil {
		cache.mu.Unlock()
		select {
		case <-found.ready:
			value, _ := found.value.(T)
			return value, found.err
		case <-ctx.Done():
			var zero T
			return zero, ctx.Err()
		}
	}
	found := &cachedRead{ready: make(chan struct{})}
	cache.reads[key] = found
	cache.mu.Unlock()
	value, err := load()
	found.value, found.err = value, err
	cache.mu.Lock()
	if err != nil {
		delete(cache.reads, key)
	}
	close(found.ready)
	cache.mu.Unlock()
	return value, err
}

// everyRefused is a reading's own refusal when each of the parts asked refused:
// the first one's reason, led by all unless it is empty. Fewer is none.
func everyRefused(all string, failures []error, asked int) error {
	switch {
	case asked == 0 || len(failures) < asked:
		return nil
	case all == "":
		return failures[0]
	}
	return fmt.Errorf("%s: %w", all, failures[0])
}

// gather reads each of parts in turn, keeping what each read, one that refused
// included. Each refusal is handed to refused, unless every part refused: that
// is the reading refused, said once by its error (everyRefused).
func gather[P, T any](parts []P, all string, read func(P) ([]T, error), refused func(P, error)) ([]T, error) {
	found := []T{}
	failures, failed := []error{}, []P{}
	for _, part := range parts {
		records, err := read(part)
		found = append(found, records...)
		if err != nil {
			failures, failed = append(failures, err), append(failed, part)
		}
	}
	if err := everyRefused(all, failures, len(parts)); err != nil {
		return nil, err
	}
	for i, part := range failed {
		refused(part, failures[i])
	}
	return found, nil
}

// together makes each of reads at once and is the first's error, in their
// order. What bounds GitHub's is their installation's turns (githubAtOnce).
func together(reads ...func() error) error {
	failed := make([]error, len(reads))
	var group sync.WaitGroup
	for i, read := range reads {
		group.Go(func() { failed[i] = read() })
	}
	group.Wait()
	return cmp.Or(failed...)
}

// eachTogether is together for each index of n things.
func eachTogether(n int, read func(int) error) error {
	reads := make([]func() error, n)
	for i := range reads {
		reads[i] = func() error { return read(i) }
	}
	return together(reads...)
}

// into has a request's answer kept at found.
func into[T any](found *T, ask func() (T, error)) func() error {
	return func() (err error) {
		*found, err = ask()
		return err
	}
}

// eachConnection is one kind read through each connection of refs. A refused
// connection is the whole kind refused to it, whose last records HQ keeps. Each
// is named even when all refused, so HQ lays the failure on them alone.
func eachConnection[T any](ctx context.Context, refs []string, read func(ref string) ([]T, error)) ([]T, error) {
	return gather(refs, "", func(ref string) ([]T, error) {
		records, err := read(ref)
		if err != nil {
			refuse(ctx, runtime.PartWhole, ref, "", err)
			return nil, err
		}
		return records, nil
	}, func(string, error) {})
}

// eachItem reads one part, a connection or a piece of one, as what it lists: a
// record of each item.
func eachItem[P, I, T any](ctx context.Context, list func(context.Context, P) ([]I, error), record func(P, I) T) func(P) ([]T, error) {
	return func(part P) ([]T, error) {
		items, err := list(ctx, part)
		found := make([]T, len(items))
		for i, item := range items {
			found[i] = record(part, item)
		}
		return found, err
	}
}

// oneRecord reads one part as the single record it is.
func oneRecord[P, T any](ctx context.Context, read func(context.Context, P) (T, error)) func(P) ([]T, error) {
	return func(part P) ([]T, error) {
		record, err := read(ctx, part)
		if err != nil {
			return nil, err
		}
		return []T{record}, nil
	}
}

type refusalKey struct{}

// refusals is one kind's ledger of refused parts, and of the subjects left
// unread for a spent allowance. A reader may refuse from several goroutines at
// once, so appends are locked.
type refusals struct {
	mu      sync.Mutex
	entries []runtime.RefusedPart
	unread  []string
}

// leave reports that a kind's subjects were left unread, by an allowance that
// ran low or a pass with nowhere to hand a run off to: they are still owed.
func leave(ctx context.Context, subjects ...string) {
	if ledger, _ := ctx.Value(refusalKey{}).(*refusals); ledger != nil {
		ledger.mu.Lock()
		defer ledger.mu.Unlock()
		ledger.unread = append(ledger.unread, subjects...)
	}
}

func refuse(ctx context.Context, part runtime.ReadingPartName, ref, scope string, err error) {
	refuseAt(ctx, part, ref, scope, "", err)
}

// refuseAt reports a refused part whose scope is a machine, with its address.
func refuseAt(ctx context.Context, part runtime.ReadingPartName, ref, scope, address string, err error) {
	ledger, _ := ctx.Value(refusalKey{}).(*refusals)
	if ledger == nil {
		return
	}
	failure, _ := runtime.Classify(err)
	reason, detail := runtime.Said(err)
	ledger.mu.Lock()
	defer ledger.mu.Unlock()
	ledger.entries = append(ledger.entries, runtime.RefusedPart{
		Part: part, ConnectionRef: ref, Scope: scope, Refusal: failure, Address: address,
		Reason: runtime.Clip(reason, runtime.ReasonLimit), Detail: runtime.Clip(detail, runtime.ReasonLimit),
		RetryAt: runtime.RetryAt(err),
	})
}

// said is a value whose zero is a service's way of saying nothing, as a record
// carries it: nil, which is unread, for that zero.
func said[T comparable](value T) *T {
	var nothing T
	if value == nothing {
		return nil
	}
	return &value
}

// decodePayload decodes a resource's opaque spec into its kind's type. A member
// the type does not name is an error.
func decodePayload[T any](src Object) (T, error) {
	var target T
	if src == nil {
		return target, nil
	}
	data, err := json.Marshal(src)
	if err != nil {
		return target, err
	}
	err = jsonv2.Unmarshal(data, &target, jsonv2.RejectUnknownMembers(true))
	return target, err
}

// lastSeen is a resource's observed payload in its kind's type, holding every
// member that decodes and nothing of one that does not.
func lastSeen[T any](src Object) T {
	var target T
	if data, err := json.Marshal(src); err == nil {
		_ = json.Unmarshal(data, &target)
	}
	return target
}

// deref reads an optional field, or the zero value when it is absent.
func deref[T any](p *T) T {
	var zero T
	if p == nil {
		return zero
	}
	return *p
}

// mapped is what each makes of every value, never nil, so a list of none is
// told as one.
func mapped[A, B any](values []A, each func(A) B) []B {
	made := make([]B, 0, len(values))
	for _, value := range values {
		made = append(made, each(value))
	}
	return made
}

func hostname(value string) string {
	return strings.TrimRight(strings.ToLower(strings.TrimSpace(value)), ".")
}

// distinctNames is the name read makes of each value, once each in the order
// first seen; a value read finds no name in is left out.
func distinctNames(values []string, read func(string) string) []string {
	out := []string{}
	seen := map[string]bool{}
	for _, value := range values {
		if name := read(value); name != "" && !seen[name] {
			seen[name] = true
			out = append(out, name)
		}
	}
	return out
}

func condition(kind runtime.ConditionType, reason, message string) Condition {
	return Condition{Type: kind, Status: true, Reason: reason, Message: message}
}
func result(changed bool, status any, reason, detail, message string) Result {
	return Result{Changed: changed, Status: status, Conditions: []Condition{condition(runtime.ConditionReady, reason, detail)}, Message: message}
}

// degraded is work that ended and left something wrong. Its one line is its
// condition too, so HQ never says it is done.
func degraded(changed bool, status any, reason, said string) Result {
	return Result{Changed: changed, Status: status, Conditions: []Condition{condition(runtime.ConditionDegraded, reason, said)}, Message: said}
}

// refs is every connection of provider, or one that names none, whose read
// says what is missing.
func (r *Registry) refs(provider runtime.ConnectionProvider) []string {
	refs := r.Supplied.Refs(provider)
	if len(refs) == 0 {
		return []string{""}
	}
	return refs
}
