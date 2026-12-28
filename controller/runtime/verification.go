package runtime

import "context"

type verificationKey struct{}

// WithVerification carries the claimed operation's verification policy to the
// action that applies it.
func WithVerification(ctx context.Context, policy *Verification) context.Context {
	if policy == nil {
		return ctx
	}
	return context.WithValue(ctx, verificationKey{}, *policy)
}

// VerificationFrom is the policy the operation declared, if any.
func VerificationFrom(ctx context.Context) (Verification, bool) {
	policy, ok := ctx.Value(verificationKey{}).(Verification)
	return policy, ok
}

type inputKey struct{}

// WithInput carries what the claimed operation binds to, to the action that
// is held to it.
func WithInput(ctx context.Context, input *Pending_Input) context.Context {
	return context.WithValue(ctx, inputKey{}, input)
}

// AskedFrom is what the operation was asked for, read by the input's own As
// method, nil where it names nothing, which the action refuses.
func AskedFrom[T any](ctx context.Context, as func(Pending_Input) (T, error)) (*T, error) {
	input, _ := ctx.Value(inputKey{}).(*Pending_Input)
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
