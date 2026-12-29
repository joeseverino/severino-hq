package providers

import (
	"cmp"
	"context"
	"errors"
	"fmt"
	"log/slog"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// Controller is the native runtime.Providers: the registry's handlers,
// dispatched by HQ's provider declarations, which arrive through the bridge.
type Controller struct {
	*Registry
	Declared runtime.ControllerRegistry
	Log      *slog.Logger
}

var _ runtime.Providers = (*Controller)(nil)

// Why Execute refused; match with errors.Is.
var (
	ErrUnsupported = runtime.Words("no handler for this kind and action")
	// ErrUndeclared fails closed: a write nothing declares a connection for
	// has no manages switch an operator could have set.
	ErrUndeclared        = runtime.Words("nothing declares which connections act for this kind")
	ErrForeignConnection = runtime.Words("not a connection for this kind")
	ErrNoManager         = runtime.Words("no connection this controller holds acts for this kind")
	ErrObserveOnly       = runtime.Words("only observes; set manages on the connection to act through it")
)

func NewController(r *Registry, declared runtime.ControllerRegistry) *Controller {
	r.Extensions = declared.Extensions
	r.Profiles = declared.GithubProfiles
	r.Repositories = declared.GithubRepositories
	r.Updates = declared.DependencyUpdates
	r.Feeds = declared.CalendarFeeds
	return &Controller{Registry: r, Declared: declared}
}

func (c *Controller) logger() *slog.Logger {
	return cmp.Or(c.Log, slog.Default())
}

// Capabilities is the declared actions this controller implements. An action it
// has no handler for is left for a controller that does, never claimed and failed.
func (c *Controller) Capabilities() []runtime.Capability {
	found := []runtime.Capability{}
	for _, capability := range c.Declared.Capabilities {
		if _, ok := c.actions[actionKey{capability.Kind, capability.Action}]; ok {
			found = append(found, capability)
		}
	}
	return found
}

// Uncovered is the declared actions this controller has no handler for.
func (c *Controller) Uncovered() []string {
	found := []string{}
	for _, capability := range c.Declared.Capabilities {
		if _, ok := c.actions[actionKey{capability.Kind, capability.Action}]; !ok {
			found = append(found, string(capability.Kind)+":"+capability.Action)
		}
	}
	return found
}

func (c *Controller) locked(kind runtime.ResourceKind, action string) (string, bool) {
	for _, entry := range c.Declared.Locked {
		if entry.Kind == kind && entry.Action == action {
			return entry.Reason, true
		}
	}
	return "", false
}

// Execute runs one action. A locked action is refused with the registry's own
// reason; a write goes only through connections that declare manages, or on
// this controller's own machine for a kind the registry says acts there.
func (c *Controller) Execute(ctx context.Context, resource runtime.Resource, action string) (runtime.Result, error) {
	if reason, locked := c.locked(resource.Kind, action); locked {
		return runtime.Result{}, &ProviderError{Message: reason}
	}
	handler, ok := c.actions[actionKey{resource.Kind, action}]
	if !ok {
		return runtime.Result{}, &ProviderError{Message: string(resource.Kind) + "/" + action, Err: ErrUnsupported}
	}
	if err := c.refuseUnlessManaged(resource.Kind, resource.Spec); err != nil {
		return runtime.Result{}, err
	}
	observed := resource.Observed
	if observed == nil {
		observed = Object{}
	}
	return handler(ctx, resource.Spec, observed)
}

func (c *Controller) sshRefs() map[string]bool {
	refs := map[string]bool{}
	for _, ref := range c.Supplied.SSHRefs() {
		refs[ref] = true
	}
	return refs
}

// providerOfConnection is the provider a connection is for, as its document
// states it: the renderer has already settled what an item that names none is.
func (c *Controller) providerOfConnection(ref string) runtime.ConnectionProvider {
	connection, _ := c.Supplied.Get(ref)
	return runtime.ConnectionProvider(connection.Provider)
}

// namedRef is the connection a spec names, or "" for the kind's default. The
// manages gate checks this one and the write uses it.
func namedRef(spec Object) string {
	value, _ := spec["connection_ref"].(string)
	return value
}

func (c *Controller) refuseUnlessManaged(kind runtime.ResourceKind, spec Object) error {
	// A credential the controller enrolled exists only by a person's approval
	// at the provider, which is its manages switch.
	if slices.Contains(c.Declared.ControllerMachine, kind) || slices.Contains(c.Declared.Enrolled, kind) {
		return nil
	}
	providers := c.Declared.ConnectionProviders[string(kind)]
	if len(providers) == 0 {
		return &ProviderError{Message: string(kind), Err: ErrUndeclared}
	}
	named := namedRef(spec)
	refs := []string{}
	if named != "" {
		if !slices.Contains(providers, c.providerOfConnection(named)) {
			return &ProviderError{Message: named, Err: ErrForeignConnection}
		}
		refs = append(refs, named)
	} else {
		for _, connection := range c.Supplied.All() {
			if slices.Contains(providers, runtime.ConnectionProvider(connection.Provider)) {
				refs = append(refs, connection.Ref)
			}
		}
	}
	if len(refs) == 0 {
		return &ProviderError{Message: string(kind), Err: ErrNoManager}
	}
	observing := []string{}
	for _, ref := range refs {
		if !c.Supplied.Manages(ref) {
			observing = append(observing, ref)
		}
	}
	if len(observing) > 0 {
		return &ProviderError{Message: strings.Join(observing, ", "), Err: ErrObserveOnly}
	}
	return nil
}

// endpoint is where a connection points: a URL or a host, never a secret. A
// connection that states no address points where its provider's API lives.
func (c *Controller) endpoint(connection connections.Connection) string {
	switch {
	case connection.Login != nil:
		return connection.Login.URL
	case connection.APIToken != nil:
		return connection.APIToken.URL
	case connection.ACME != nil:
		return connection.ACME.DirectoryURL
	case connection.SSHTransport != nil && connection.SSHTransport.Host != "":
		if port := connection.SSHTransport.Port; port != "" {
			return connection.SSHTransport.Host + ":" + port
		}
		return connection.SSHTransport.Host
	}
	return c.defaultEndpoints()[runtime.ConnectionProvider(connection.Provider)]
}

// store is where the connection's credential is kept: references only.
func store(kept connections.Store) map[string]string {
	found := map[string]string{}
	for key, value := range map[string]string{"vault": kept.Vault, "item": kept.Item, "bootstrap": kept.Bootstrap} {
		if value = strings.TrimSpace(value); value != "" {
			found[key] = value
		}
	}
	return found
}

func (c *Controller) probeSSH(ctx context.Context, ref string) (ProbeResult, error) {
	if _, err := c.Commands.SSH(ctx, ref, "preflight", nil); err != nil {
		return ProbeResult{}, err
	}
	target, err := c.Supplied.SSH(ref)
	if err != nil {
		return ProbeResult{}, err
	}
	return ProbeResult{Detail: fmt.Sprintf("%s@%s:%d", target.User, target.Host, target.Port), Reaches: []string{target.Host}}, nil
}

func failureOf(err error) runtime.FailureClass {
	failure, _ := runtime.Classify(err)
	return failure
}

// Connections is every connection the environment carries and whether it
// answers. One failure is that connection's failure, reported rather than raised.
// An SSH connection HQ says is recently good is carried, not logged in to again.
func (c *Controller) Connections(ctx context.Context, carry []string) ([]runtime.ConnectionRecord, error) {
	carried := map[string]bool{}
	for _, ref := range carry {
		carried[ref] = true
	}
	ssh := c.sshRefs()
	reported := []runtime.ConnectionRecord{}
	for _, supplied := range c.Supplied.All() {
		ref, provider := supplied.Ref, runtime.ConnectionProvider(supplied.Provider)
		probe := c.probes[provider]
		viaSSH := false
		if probe == nil && ssh[ref] {
			probe, viaSSH = c.probeSSH, true
		}
		connection := runtime.ConnectionRecord{
			ConnectionRef: ref, Provider: string(provider), Endpoint: c.endpoint(supplied),
			Manages: supplied.Manages, Probed: probe != nil, OK: true, Reaches: []string{},
		}
		if kept := store(supplied.Store); len(kept) > 0 {
			connection.Store = kept
		}
		failed := func(err error) {
			reason, cause := runtime.Said(err)
			connection.OK, connection.Detail, connection.Cause, connection.Failure = false, runtime.ReportText(reason), runtime.ReportText(cause), failureOf(err)
		}
		switch {
		case viaSSH && carried[ref]:
			connection.Carried, connection.Probed, connection.Detail = true, false, "Not asked again this sweep."
		case probe == nil:
			if provider == runtime.ConnectionProviderCloudflareEvents && supplied.APIToken != nil {
				if err := runtime.EventsAddress(supplied.APIToken.URL); err != nil {
					failed(err)
				}
			}
		default:
			result, err := probe(ctx, ref)
			if err != nil {
				failed(err)
			} else {
				connection.Detail, connection.Reaches = result.Detail, result.Reaches
				if result.ExpiresAt != nil {
					connection.ExpiresAt = *result.ExpiresAt
				}
				if connection.Reaches == nil {
					connection.Reaches = []string{}
				}
			}
		}
		reported = append(reported, connection)
	}
	return reported, nil
}

func (c *Controller) logsIn(kind string) bool {
	return slices.Contains(c.Declared.LoggingIn, runtime.ResourceKind(kind))
}

// providerOf is whose kind this is, so one provider's kinds are read in turn:
// every kind read by logging in to a machine is the ssh group.
func (c *Controller) providerOf(kind string) string {
	if c.logsIn(kind) {
		return string(runtime.ConnectionProviderSSH)
	}
	vendor, _, _ := strings.Cut(kind, ".")
	return vendor
}

// hasSource is whether anything this controller holds can read the kind.
func (c *Controller) hasSource(kind string, connected map[runtime.ConnectionProvider]bool) bool {
	held, local := c.held[kind]
	if local && held.only {
		return held.has()
	}
	var needs []runtime.ConnectionProvider
	if provider, ok := c.Declared.Observations[kind]; ok {
		needs = []runtime.ConnectionProvider{runtime.ConnectionProvider(provider)}
	} else if providers, ok := c.Declared.ConnectionProviders[kind]; ok {
		needs = providers
	} else {
		return true
	}
	credentials := map[runtime.ConnectionProvider]bool{}
	for _, provider := range c.Declared.ConnectionCredentials {
		credentials[provider] = true
	}
	return slices.ContainsFunc(needs, func(provider runtime.ConnectionProvider) bool {
		return credentials[provider] && connected[provider]
	}) || local && held.has()
}

// readKind is one kind's report: its records and any parts refused while they
// were read, or the refusal of the whole read.
func (c *Controller) readKind(ctx context.Context, reader Reader) runtime.KindReport {
	ledger := &refusals{}
	records, err := reader(context.WithValue(ctx, refusalKey{}, ledger))
	if errors.Is(err, errCarried) {
		return runtime.KindReport{OK: true, Records: []any{}, Carried: true, RefusedParts: ledger.entries, LeftUnread: ledger.unread}
	}
	if err != nil {
		_, refusal := runtime.Classify(err)
		said, detail := runtime.Said(err)
		return runtime.KindReport{OK: false, Records: []any{}, Error: runtime.ReportText(said), Detail: runtime.ReportText(detail), Refusal: refusal, RefusedParts: ledger.entries, RetryAt: runtime.RetryAt(err)}
	}
	if records == nil {
		records = []any{}
	}
	return runtime.KindReport{OK: true, Records: records, RefusedParts: ledger.entries, LeftUnread: ledger.unread}
}

// Inventory is what each provider holds of the kinds read names, each of its
// subjects read whether or not it moved.
// Providers are read at once, one provider's kinds in turn, so a credential it
// refuses is refused once and not by every kind asking at the same moment.
// Reads that give way (runtime.GivesWay) end with the kind each provider is on,
// its first at least, so rings one after another never starve them. Those left
// are in no report, but for a tally, which costs nothing.
// An unreachable provider reports as unreachable rather than failing the sweep.
func (c *Controller) Inventory(ctx context.Context, read runtime.SweepRead) (runtime.Inventory, error) {
	c.subjects = read.Subjects
	wanted := map[string]bool{}
	for _, kind := range read.Kinds {
		wanted[string(kind)] = true
	}
	connected := map[runtime.ConnectionProvider]bool{}
	for _, connection := range c.Supplied.All() {
		connected[runtime.ConnectionProvider(connection.Provider)] = true
	}
	// A tally is read with any kind of its group, so a sweep of only some
	// kinds still says what it did.
	for tally, turn := range c.turns {
		for _, kind := range read.Kinds {
			if turn == readTally && c.providerOf(tally) == c.providerOf(string(kind)) {
				wanted[tally] = true
			}
		}
	}
	found := runtime.Inventory{}
	groups := map[string][]string{}
	ordered := sortedKeys(c.readers)
	slices.SortStableFunc(ordered, func(a, b string) int { return cmp.Compare(c.turns[a], c.turns[b]) })
	for _, kind := range ordered {
		if !wanted[kind] {
			continue
		}
		if !c.hasSource(kind, connected) {
			found[kind] = runtime.KindReport{OK: true, Records: []any{}, Unconnected: true}
			continue
		}
		group := c.providerOf(kind)
		groups[group] = append(groups[group], kind)
	}
	started := time.Now()
	took := map[string]time.Duration{}
	var mu sync.Mutex
	var wg sync.WaitGroup
	for _, kinds := range groups {
		wg.Go(func() {
			cut := false
			for i, kind := range kinds {
				// A provider's leftover kinds are one read, never parted.
				turn := c.turns[kind]
				if i > 0 && (turn != readLeftover || c.turns[kinds[i-1]] != readLeftover) {
					cut = cut || runtime.GivesWay(ctx)
				}
				if cut && turn != readTally {
					continue
				}
				began := time.Now()
				reading := ctx
				if !c.logsIn(kind) {
					reading = context.WithValue(ctx, shellRefusedKey{}, kind) // Commands.SSH refuses it
				}
				report := c.readKind(reading, c.readers[kind])
				mu.Lock()
				found[kind], took[kind] = report, time.Since(began)
				mu.Unlock()
			}
		})
	}
	wg.Wait()
	c.sayIfSlow(took, time.Since(started))
	return found, nil
}

// sayIfSlow logs the slowest readers when a sweep ran long: kinds, never records.
func (c *Controller) sayIfSlow(took map[string]time.Duration, elapsed time.Duration) {
	if elapsed < runtime.SlowSweep {
		return
	}
	kinds := sortedKeys(took)
	slices.SortStableFunc(kinds, func(a, b string) int { return cmp.Compare(took[b], took[a]) })
	if len(kinds) > 5 {
		kinds = kinds[:5]
	}
	parts := make([]string, len(kinds))
	for i, kind := range kinds {
		parts[i] = fmt.Sprintf("%s %.0fs", kind, took[kind].Seconds())
	}
	c.logger().Warn(fmt.Sprintf("sweep read %d kinds in %.0fs; slowest: %s", len(took), elapsed.Seconds(), strings.Join(parts, ", ")),
		slog.String("event", "controller.sweep.slow"))
}

func (c *Controller) StepFailures() []runtime.StepFailure { return c.Commands.StepFailures() }
