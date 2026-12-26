package providers

import (
	"context"
	"maps"
	"slices"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/api"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// The readers registered are exactly the contract's SweptKind, which Django
// holds to the kinds HQ expects a sweep to read.
func TestReadersAreTheContractsSweptKinds(t *testing.T) {
	swept := slices.Sorted(slices.Values(api.MustWords("SweptKind", "enum")))
	readers := slices.Sorted(maps.Keys(New(runtime.Environment{}, supplied(), nil, nil).readers))
	if !slices.Equal(readers, swept) {
		t.Errorf("readers %v\nSweptKind %v", readers, swept)
	}
}

// runAction runs a registered action the way the controller dispatches it: the
// spec and observed payloads arrive opaque and decode at the boundary.
func (r *Registry) runAction(ctx context.Context, kind runtime.ResourceKind, action string, spec, observed Object) (Result, error) {
	handler, ok := r.actions[actionKey{kind, action}]
	if !ok {
		return Result{}, &ProviderError{Message: "no action " + string(kind) + "/" + action}
	}
	return handler(ctx, spec, observed)
}

// An action is refused a spec with a member the contract does not name, never
// run without it.
func TestActionsDecodeOnceAtTheBoundary(t *testing.T) {
	r := New(runtime.Environment{}, supplied(), nil, nil)
	for key := range r.actions {
		_, err := r.runAction(t.Context(), key.kind, key.action, Object{"unnamed": 7}, nil)
		if err == nil || !strings.Contains(err.Error(), "unnamed") && err.Error() != certificateSpecInvalid {
			t.Errorf("%v: %v", key, err)
		}
	}
}
