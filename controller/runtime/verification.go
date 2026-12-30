package runtime

import "context"

type pendingKey struct{}

// WithPending carries the claimed operation to the action that applies it.
func WithPending(ctx context.Context, pending Pending) context.Context {
	return context.WithValue(ctx, pendingKey{}, pending)
}

func pendingFrom(ctx context.Context) Pending {
	pending, _ := ctx.Value(pendingKey{}).(Pending)
	return pending
}

// VerificationFrom is the policy the operation declared, if any.
func VerificationFrom(ctx context.Context) (Verification, bool) {
	if policy := pendingFrom(ctx).Verification; policy != nil {
		return *policy, true
	}
	return Verification{}, false
}

// OperationFrom is the operation's id, the same each time it is claimed.
func OperationFrom(ctx context.Context) string { return pendingFrom(ctx).Operation.ID }

// AskedFrom is what the operation was asked for, read by the input's own As
// method, nil where it names nothing, which the action refuses.
func AskedFrom[T any](ctx context.Context, as func(Pending_Input) (T, error)) (*T, error) {
	input := pendingFrom(ctx).Input
	if input == nil {
		return nil, nil
	}
	asked, err := as(*input)
	return &asked, err
}

// AuthorFrom is the person whose decision the claimed change to git is, nil
// where HQ's App merges it.
func AuthorFrom(ctx context.Context) *GitHubAuthor { return pendingFrom(ctx).Author }

// OptedInFrom is the repositories the claimed change to git may be made in,
// as HQ named them with the claim; none for any other work.
func OptedInFrom(ctx context.Context) []string { return pendingFrom(ctx).OptedIn }

// AsApp has what HQ does alone within a claimed change be its App's.
func AsApp(ctx context.Context) context.Context {
	pending := pendingFrom(ctx)
	pending.Author = nil
	return WithPending(ctx, pending)
}

// RenewalFrom is when HQ was last told the claimed certificate is due, nil
// before that and for any other work.
func RenewalFrom(ctx context.Context) *CertificateRenewal { return pendingFrom(ctx).Renewal }

// CallbacksFrom is the callback URLs the claimed apply of HQ's API in Pocket ID
// keeps on each sign-in proxy's client, by its id; none for any other work.
func CallbacksFrom(ctx context.Context) map[string][]string { return pendingFrom(ctx).Callbacks }

type renewalKey struct{}

// WithRenewal carries what hears when the certificate the action is on is due.
func WithRenewal(ctx context.Context, heard func(*CertificateRenewal)) context.Context {
	return context.WithValue(ctx, renewalKey{}, heard)
}

// RenewalDue says when the certificate the action is on is due.
func RenewalDue(ctx context.Context, due *CertificateRenewal) {
	if heard, ok := ctx.Value(renewalKey{}).(func(*CertificateRenewal)); ok {
		heard(due)
	}
}

type madeAsKey struct{}

// WithMadeAs carries what hears whom the action merged on GitHub as.
func WithMadeAs(ctx context.Context, heard func(GitHubMadeAs)) context.Context {
	return context.WithValue(ctx, madeAsKey{}, heard)
}

// MadeAs says a change was merged on GitHub as as.
func MadeAs(ctx context.Context, as GitHubMadeAs) {
	if heard, ok := ctx.Value(madeAsKey{}).(func(GitHubMadeAs)); ok {
		heard(as)
	}
}

type reachedKey struct{}

// WithReached carries what hears each step the action ends to that action.
func WithReached(ctx context.Context, heard func(status any)) context.Context {
	return context.WithValue(ctx, reachedKey{}, heard)
}

// Reached says what the action has done so far, as its report will say it, to
// whoever watches. Nothing waits on it being heard.
func Reached(ctx context.Context, status any) {
	if heard, ok := ctx.Value(reachedKey{}).(func(any)); ok {
		heard(status)
	}
}

type keepingKey struct{}

// WithKeeping carries what hands HQ a person's GitHub grant to the action that
// made it.
func WithKeeping(ctx context.Context, keep func(GitHubGrantKept) error) context.Context {
	return context.WithValue(ctx, keepingKey{}, keep)
}

// KeepGrant hands HQ kept, which is HQ's once this returns nil: until then
// nothing uses it.
func KeepGrant(ctx context.Context, kept GitHubGrantKept) error {
	keep, ok := ctx.Value(keepingKey{}).(func(GitHubGrantKept) error)
	if !ok {
		return &ProviderError{Message: "nothing here keeps a GitHub grant"}
	}
	return keep(kept)
}
