package providers

import (
	"context"
	"fmt"
	"strings"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// admitHostUnits registers each verb HQ may ask of its own units. Root's
// socket checks the name against the installed set and refuses while a
// deploy holds the units, so nothing here decides which unit is HQ's.
func (r *Registry) admitHostUnits() {
	for _, action := range []runtime.ResourceAction{
		runtime.ActionHostUnitStart, runtime.ActionHostUnitRestart, runtime.ActionHostUnitResetFailed, runtime.ActionHostUnitEnable,
	} {
		_, verb, _ := strings.Cut(string(action), ":")
		act(r, action, r.hostUnitActor(verb))
	}
	r.Units = r.unitControl()
}

// hostUnitActor asks the unit socket for verb on one unit. The next unit
// reading says where it stands, so a plan only checks the socket is there.
func (r *Registry) hostUnitActor(verb string) func(context.Context, runtime.HostUnitSpec, struct{}, bool) (Result, error) {
	return func(ctx context.Context, spec runtime.HostUnitSpec, _ struct{}, apply bool) (Result, error) {
		if r.Units == nil {
			return Result{}, &ProviderError{Message: "HQ cannot act on units on this machine: no unit socket is mounted"}
		}
		if apply {
			if err := r.Units.Act(ctx, r.controllerID(), verb, spec.Unit); err != nil {
				return Result{}, fmt.Errorf("%s %s: %w", verb, spec.Unit, err)
			}
		}
		said := fmt.Sprintf("Asked systemd to %s %s.", verb, spec.Unit)
		return result(apply, runtime.HostUnitStatus{Unit: spec.Unit}, "Asked", said, said), nil
	}
}
