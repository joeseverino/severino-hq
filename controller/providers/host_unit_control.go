package providers

import (
	"context"
	"time"

	"github.com/joeseverino/severino-hq/controller/host/unit"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// unitWait bounds one request: systemd's own stop and start timeouts, for
// a unit given its default ninety seconds each way.
const unitWait = 4 * time.Minute

// unitSocket reaches `hq-host unit --serve` on the machine this controller
// runs on, through the socket the launcher mounts (Env.UnitSocket). A
// machine reached over SSH would be a second carrier of the same request
// line; until one exists, every other machine is out of reach.
type unitSocket struct{ path, machine string }

func (r *Registry) unitControl() UnitControl {
	if r.Env.UnitSocket == "" {
		return nil
	}
	return unitSocket{path: r.Env.UnitSocket, machine: r.controllerID()}
}

func (s unitSocket) Reaches(host string) bool { return host != "" && host == s.machine }

// Act sends one request and reads its answer; anything but done is an error
// carrying hq-host's reason.
func (s unitSocket) Act(ctx context.Context, _, verb, name string) error {
	var result unit.Result
	if err := runtime.AskLine(ctx, s.path, unitWait, unit.Request(verb, name), &result); err != nil {
		return &ProviderError{Message: "the unit socket gave no answer", Err: err}
	}
	if result.Outcome != unit.Done {
		return &ProviderError{Message: verb + " " + name + " " + result.Outcome + ": " + result.Reason}
	}
	return nil
}
