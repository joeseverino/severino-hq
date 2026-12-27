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

// RoutesFrom is the routes the operation was asked to approve: none where it
// names none, which the action refuses.
func RoutesFrom(ctx context.Context) ([]string, error) {
	input, _ := ctx.Value(inputKey{}).(*Pending_Input)
	if input == nil {
		return nil, nil
	}
	asked, err := input.AsRoutesInput()
	return asked.Routes, err
}

// PublishFrom is what the operation was asked to publish, nil where it names
// nothing, which the action refuses.
func PublishFrom(ctx context.Context) (*PublishInput, error) {
	input, _ := ctx.Value(inputKey{}).(*Pending_Input)
	if input == nil {
		return nil, nil
	}
	asked, err := input.AsPublishInput()
	return &asked, err
}

// SaveFrom is the change of a firewall's path the operation was asked for, nil
// where it names none, which the action refuses.
func SaveFrom(ctx context.Context) (*SaveInput, error) {
	input, _ := ctx.Value(inputKey{}).(*Pending_Input)
	if input == nil {
		return nil, nil
	}
	asked, err := input.AsSaveInput()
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
