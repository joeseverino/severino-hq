package providers

import (
	"context"
	"encoding/json"
	"maps"
	"os"
	"slices"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// The readers registered are exactly the contract's SweptKind, which Django
// holds to the kinds HQ expects a sweep to read.
func TestReadersAreTheContractsSweptKinds(t *testing.T) {
	data, err := os.ReadFile("../api/hq-controller.openapi.json")
	if err != nil {
		t.Fatal(err)
	}
	var contract struct {
		Components struct {
			Schemas struct {
				SweptKind struct {
					Enum []string `json:"enum"`
				} `json:"SweptKind"`
			} `json:"schemas"`
		} `json:"components"`
	}
	if err := json.Unmarshal(data, &contract); err != nil {
		t.Fatal(err)
	}
	swept := slices.Sorted(slices.Values(contract.Components.Schemas.SweptKind.Enum))
	readers := slices.Sorted(maps.Keys(New(runtime.Environment{}, supplied(), nil).readers))
	if !slices.Equal(readers, swept) {
		t.Errorf("readers %v\nSweptKind %v", readers, swept)
	}
}

// runAction runs a registered action the way the controller dispatches it: the
// spec and observed payloads arrive opaque and decode at the boundary.
func (r *Registry) runAction(ctx context.Context, kind runtime.ResourceKind, action string, spec, observed Object, apply bool) (Result, error) {
	handler, ok := r.actions[actionKey{kind, action}]
	if !ok {
		return Result{}, &ProviderError{Message: "no action " + string(kind) + "/" + action}
	}
	return handler(ctx, spec, observed, apply)
}

// An action is refused a spec with a member the contract does not name, never
// run without it.
func TestActionsDecodeOnceAtTheBoundary(t *testing.T) {
	r := New(runtime.Environment{}, supplied(), nil)
	for key := range r.actions {
		_, err := r.runAction(t.Context(), key.kind, key.action, Object{"unnamed": 7}, nil, true)
		if err == nil || !strings.Contains(err.Error(), "unnamed") && err.Error() != certificateSpecInvalid {
			t.Errorf("%v: %v", key, err)
		}
	}
}
