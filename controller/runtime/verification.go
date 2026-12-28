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
func OperationFrom(ctx context.Context) string {
	if operation := pendingFrom(ctx).Operation; operation != nil {
		return operation.ID
	}
	return ""
}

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
