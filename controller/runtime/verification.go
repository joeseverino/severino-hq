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
