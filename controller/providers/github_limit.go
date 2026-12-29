package providers

import (
	"cmp"
	"context"
	"errors"
	"fmt"
	"maps"
	"net/http"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/joeseverino/severino-hq/controller/providers/githubapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// GitHub allows each App installation an hour's worth of requests, shared by
// everything that runs under it: this controller's readings, the deploy
// pipeline's reports and the dependency update run. The controller spends its
// share of each through a fuse. It counts every answer GitHub counts against
// the installation (a 304 and a GraphQL query are not). Once an answer says
// the installation has fewer than githubFloor requests left, it reads nothing
// more under that installation this pass; once a sweep's count passes
// githubSweepCeiling, the sweep reads nothing more under it, and every reading
// still to come says until when. An operation's reads pass the ceiling, as
// Kubernetes' API Priority and Fairness keeps a flood of list calls from
// starving a controller's writes: an operation is one act, bounded by the
// queue, and its writes wait on what it reads. A request authenticated as the
// App itself (minting a token, listing installations) is on the App's own
// allowance and passes untouched; so does a write.

const (
	// githubSweepCeiling is the most a sweep's reads spend. The one reader
	// that spends what a round leaves (leftover) reads last, and carries what
	// the ceiling stops to the next round, which reads it first.
	githubSweepCeiling = 150
	// githubWaitsPast is what a round spends before it leaves what can wait to
	// a later one: a repository read only because it is due, and why a job
	// failed, which no record holds yet and so the next read asks again.
	githubWaitsPast = githubSweepCeiling / 2
	// githubAtOnce is how many of a sweep's requests an installation has
	// under way at once, whichever repositories they read: GitHub asks for few.
	githubAtOnce = 6
	// githubFloor is what the controller leaves an installation's other users:
	// the deploy pipeline needs a few requests a deploy, the dependency update
	// run some hundreds a day.
	githubFloor = 1000
	// githubCore is the allowance REST requests spend, as GitHub names it in
	// X-RateLimit-Resource.
	githubCore = "core"
)

// githubLedger is this sweep's budget for each installation, which
// installation each token it minted spends, and when the sweep began.
type githubLedger struct {
	mu      sync.Mutex
	began   time.Time
	budgets map[int]*githubBudget
	tokens  map[string]int
}

// githubBudget is what this sweep has spent of one installation's allowance,
// what GitHub last said is left, and why the floor tripped, if it did.
type githubBudget struct {
	mu        sync.Mutex
	spent     int
	remaining int
	known     bool
	resets    time.Time
	tripped   error
	// The installation as the sweep's record names it, and the hour as it
	// stood before the sweep's first request: set by the first /rate_limit
	// answer, less what the sweep had spent before asking.
	ref, account string
	start        *githubStart
	// turns holds each request a sweep has under way.
	turns chan struct{}
}

type githubStart struct {
	limit, used, remaining int
	resets                 time.Time
}

// githubSpend is the sweep's ledger, made on first use.
func (r *Registry) githubSpend() *githubLedger {
	r.snapshotMu.Lock()
	defer r.snapshotMu.Unlock()
	if r.githubLedger == nil {
		r.githubLedger = &githubLedger{began: r.Now().UTC(), budgets: map[int]*githubBudget{}, tokens: map[string]int{}}
	}
	return r.githubLedger
}

// minted records which installation a token spends, and the connection it
// was minted through.
func (l *githubLedger) minted(token, ref string, installation int) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.tokens[token] = installation
	budget := l.budget(installation)
	budget.mu.Lock()
	budget.ref = ref
	budget.mu.Unlock()
}

// named records the account an installation is on.
func (l *githubLedger) named(installation int, account string) {
	l.mu.Lock()
	defer l.mu.Unlock()
	budget := l.budget(installation)
	budget.mu.Lock()
	budget.account = account
	budget.mu.Unlock()
}

// budget is one installation's, made on first use; the caller holds l.mu.
func (l *githubLedger) budget(installation int) *githubBudget {
	if l.budgets[installation] == nil {
		l.budgets[installation] = &githubBudget{turns: make(chan struct{}, githubAtOnce)}
	}
	return l.budgets[installation]
}

// of is the budget a token spends; a token this sweep did not mint shares one
// budget with every other such token.
func (l *githubLedger) of(token string) *githubBudget {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.budget(l.tokens[token])
}

// GitHubSpent is how many requests this sweep has spent of its installations'
// allowances, by GitHub's own count of each answer.
func (r *Registry) GitHubSpent() int {
	ledger := r.githubSpend()
	ledger.mu.Lock()
	defer ledger.mu.Unlock()
	spent := 0
	for _, budget := range ledger.budgets {
		budget.mu.Lock()
		spent += budget.spent
		budget.mu.Unlock()
	}
	return spent
}

// admit refuses a read once the floor has tripped, and a sweep's read once
// what the sweep has spent and has under way reaches its ceiling.
func (b *githubBudget) admit(sweeping bool) error {
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.tripped == nil && sweeping && b.spent+max(len(b.turns), 1) > githubSweepCeiling {
		return &ProviderError{Message: fmt.Sprintf("this round of reads spent %d GitHub requests, HQ's limit for one round: rate limited until the next round, the last reading is kept", b.spent), Limited: true}
	}
	return b.tripped
}

// note counts one answer and trips the floor when GitHub says it is passed.
// GitHub names the allowance an answer spent in its headers; an answer
// without them is counted as REST, so a missing header never spends free.
func (b *githubBudget) note(header http.Header, err error, now time.Time) {
	if header == nil {
		return
	}
	resource := strings.ToLower(cmp.Or(header.Get("X-RateLimit-Resource"), githubCore))
	if resource != githubCore || httpStatus(err) == http.StatusNotModified {
		return
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	b.spent++
	if left, parsed := strconv.Atoi(header.Get("X-RateLimit-Remaining")); parsed == nil {
		b.remaining, b.known, b.resets = left, true, githubResets(header, now)
	}
	b.check(now)
}

// left records what /rate_limit says the installation has, which costs
// nothing to ask. The first answer of a sweep is also where its hour stood
// before the sweep began: what the sweep had spent by then is GitHub's count
// already, so it is taken back out.
func (b *githubBudget) left(core githubapi.RateLimit, now time.Time) {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.remaining, b.known, b.resets = core.Remaining, true, time.Unix(int64(core.Reset), 0).UTC()
	if b.start == nil {
		b.start = &githubStart{limit: core.Limit, used: max(core.Used-b.spent, 0), remaining: min(core.Remaining+b.spent, core.Limit), resets: b.resets}
	}
	b.check(now)
}

func (b *githubBudget) check(now time.Time) {
	if b.tripped == nil && b.known && b.remaining < githubFloor {
		b.tripped = githubLimited(fmt.Sprintf("GitHub allows the app's installation %d more requests, under the %d HQ leaves its other users", b.remaining, githubFloor), b.resets, now)
	}
}

// githubResets is when an answer says to ask again: now plus the wait a
// secondary limit asks for, which outranks the hour's reset beside it, or
// that reset.
func githubResets(header http.Header, now time.Time) time.Time {
	if at := runtime.RetryAfter(header, now); !at.IsZero() {
		return at
	}
	if seconds, err := strconv.ParseInt(header.Get("X-RateLimit-Reset"), 10, 64); err == nil && seconds > 0 {
		return time.Unix(seconds, 0).UTC()
	}
	return time.Time{}
}

// githubLimited is a read refused for the allowance, saying until when. It is
// never a permission to grant, so it carries no refusal class.
func githubLimited(why string, resets, now time.Time) error {
	until := "rate limited until GitHub's hour starts over"
	switch {
	case resets.IsZero():
	case resets.UTC().Format(time.DateOnly) == now.UTC().Format(time.DateOnly):
		until = "rate limited until " + resets.UTC().Format("15:04 UTC")
	default:
		until = "rate limited until " + resets.UTC().Format("2006-01-02 15:04 UTC")
	}
	return &ProviderError{Message: why + ": " + until + ", the last reading is kept", Limited: true, RetryAt: resets}
}

// githubRefusal is a refusal GitHub gave, its own words kept as the cause
// behind HQ's (Told): a plan that lacks a feature or a setting that leaves one
// off is GitHub's to say, a click deeper. One for an allowance, primary or secondary, is
// the limit and when it lifts. GitHub answers a spent allowance with 403 or
// 429, and says which by an allowance left at zero, a wait to keep, or its
// message.
func githubRefusal(header http.Header, err error, now time.Time) error {
	answered := refusedBy(err)
	if answered == nil {
		return err
	}
	said := messageSaid(answered.Body)
	spent := header.Get("X-RateLimit-Remaining") == "0"
	limits := answered.HTTPStatus == http.StatusForbidden || answered.HTTPStatus == http.StatusTooManyRequests
	if !limits || (!spent && header.Get("Retry-After") == "" && !strings.Contains(strings.ToLower(said), "rate limit")) {
		return answered.Of("GitHub", "the request", "", said)
	}
	why := "GitHub refused the request for a secondary rate limit"
	if spent {
		why = "GitHub's hourly allowance for the app's installation is spent"
	}
	return githubLimited(why, githubResets(header, now), now)
}

// githubExchange is GitHub's rule around every request to its API. Under
// token, a read passes the fuse of the installation it spends, and every
// answer is counted there; a refusal for a limit is named as one either way.
func (r *Registry) githubExchange(token string) func(context.Context, string, string, map[string]string, any) (runtime.Answer, error) {
	return func(ctx context.Context, address, method string, headers map[string]string, payload any) (runtime.Answer, error) {
		return r.githubSpending(ctx, token, method == http.MethodGet || address == githubAPI+githubGraphQL, func() (runtime.Answer, error) {
			return r.HTTP.Exchange(ctx, address, method, headers, payload)
		})
	}
}

// githubReadEnd is why one repository's read ended before it was whole, nil
// while it has not: a spent allowance, or a request it cannot do without that
// failed. Its reads run beside each other, and none asks GitHub after it.
type githubReadEnd struct{ why atomic.Pointer[error] }

type githubReadEndKey struct{}

// endingRead is the end of the repository's read ctx is of, nil for none.
func endingRead(ctx context.Context) *githubReadEnd {
	end, _ := ctx.Value(githubReadEndKey{}).(*githubReadEnd)
	return end
}

func (e *githubReadEnd) by(err error) {
	if e != nil && err != nil {
		e.why.CompareAndSwap(nil, &err)
	}
}

func (e *githubReadEnd) err() error {
	if e == nil || e.why.Load() == nil {
		return nil
	}
	return *e.why.Load()
}

// githubSpending is one call to GitHub's API under token: a sweep's waits its
// turn, a read passes the installation's fuse, and its answer is counted there.
// A limit ends the repository's read it is part of.
func (r *Registry) githubSpending(ctx context.Context, token string, reads bool, call func() (runtime.Answer, error)) (runtime.Answer, error) {
	var budget *githubBudget
	end := endingRead(ctx)
	if token != "" {
		budget = r.githubSpend().of(token)
		if sweeping(ctx) {
			budget.turns <- struct{}{}
			defer func() { <-budget.turns }()
		}
		if err := end.err(); err != nil {
			return runtime.Answer{}, err
		}
		if reads {
			if err := budget.admit(sweeping(ctx)); err != nil {
				end.by(err)
				return runtime.Answer{}, err
			}
		}
	}
	answer, err := call()
	if budget != nil {
		budget.note(answer.Header, err, r.Now())
	}
	err = githubRefusal(answer.Header, err, r.Now())
	if limited, ok := errors.AsType[*ProviderError](err); ok && limited.Limited {
		end.by(err)
	}
	return answer, err
}

// githubUnanswered is why GitHub answered part of a query with nothing, and
// where in the answer that is; no path is the query refused whole.
type githubUnanswered struct {
	Message string `json:"message"`
	Path    []any  `json:"path"`
}

// githubUnread is a query GitHub answered with these errors.
func githubUnread(what string, unanswered []githubUnanswered) error {
	said := []string{}
	for _, each := range unanswered {
		said = append(said, each.Message)
	}
	return (&ProviderError{}).Of("GitHub", "the "+what, "", strings.Join(said, "; "))
}

// githubQuery is one GraphQL query for what under token, which passes the
// fuse as a read does: its data, and each error beside it. GraphQL is outside
// GitHub's REST description, so it has no generated client.
func githubQuery[T any](ctx context.Context, r *Registry, token, query string, variables map[string]any, what string) (T, []githubUnanswered, error) {
	type envelope struct {
		Data   T                  `json:"data"`
		Errors []githubUnanswered `json:"errors"`
	}
	var answer envelope
	headers := githubHeaders(token)
	if !strings.HasPrefix(query, "mutation") {
		headers[runtime.OnlyReads] = ""
	}
	reply, err := r.githubExchange(token)(ctx, githubAPI+githubGraphQL, http.MethodPost, headers, struct {
		Query     string         `json:"query"`
		Variables map[string]any `json:"variables"`
	}{query, variables})
	if err == nil {
		answer, err = decodeAnswer[envelope](reply.Body, "GitHub "+what)
	}
	return answer.Data, answer.Errors, err
}

// queried is what one query for the repository answers of it, under a token
// for it alone; one that answers with an error, or nothing, is refused.
func queried[T any](ctx context.Context, g *githubRepository, permissions githubapi.AppPermissions, query string, variables map[string]any, what string) (T, error) {
	token, err := g.tokenFor(ctx, permissions)
	if err != nil {
		var nothing T
		return nothing, err
	}
	variables["owner"], variables["name"] = g.owner, g.repo
	answer, unanswered, err := githubQuery[struct {
		Repository *T `json:"repository"`
	}](ctx, g.r, token, query, variables, what)
	if err == nil && (len(unanswered) > 0 || answer.Repository == nil) {
		err = githubUnread(what+" query", unanswered)
	}
	return deref(answer.Repository), err
}

// githubAllowance asks what a token's installation has left of its REST
// allowance, which spends none of it, and holds that installation's fuse to
// it before the sweep spends any.
func (r *Registry) githubAllowance(ctx context.Context, token string) error {
	limit, err := json200(r.githubClient(token, false, nil).RateLimitGetWithResponse(ctx))
	if err != nil {
		return err
	}
	budget := r.githubSpend().of(token)
	budget.left(limit.Resources.Core, r.Now())
	return budget.admit(sweeping(ctx))
}

// githubAllowances is each installation's hour as this sweep found it and
// what the sweep spent of it, from the fuse's own count: nothing is asked of
// GitHub again. An installation the sweep never asked after is not reported,
// since where its hour stood is not known. HQ derives from consecutive
// records what everything else holding the App's key spent between them.
func (r *Registry) githubAllowances(context.Context) ([]runtime.GitHubAllowanceRecord, error) {
	ledger := r.githubSpend()
	ledger.mu.Lock()
	defer ledger.mu.Unlock()
	found := []runtime.GitHubAllowanceRecord{}
	for _, installation := range slices.Sorted(maps.Keys(ledger.budgets)) {
		budget := ledger.budgets[installation]
		budget.mu.Lock()
		if installation != 0 && budget.start != nil {
			found = append(found, runtime.GitHubAllowanceRecord{
				ConnectionRef: budget.ref, Installation: installation, Account: budget.account,
				Limit: budget.start.limit, Used: budget.start.used, Remaining: budget.start.remaining,
				ResetsAt: budget.start.resets.Format(time.RFC3339), StartedAt: ledger.began.Format(time.RFC3339), Spent: budget.spent,
			})
		}
		budget.mu.Unlock()
	}
	return found, nil
}
