package providers

import (
	"context"
	jsonv2 "encoding/json/v2"

	"github.com/joeseverino/severino-hq/controller/edge"
	"github.com/joeseverino/severino-hq/controller/host"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// Whether each server whose Caddy HQ manages waits on a restart, and the
// shutdown logind has scheduled there: its receiver answers hostcore.ReadReboot to the reboot operation.
// The controller's own machine is one of root's readings (host.Readings).

// hostRebootMaxBytes bounds the document: a time or two and at most a page of
// package names.
const hostRebootMaxBytes = 64 << 10

// hostRebootUnanswered is why a server's restart state is missing when its
// receiver did not answer: one older than the version that reads it refuses.
var hostRebootUnanswered = "the server did not say whether it waits on a restart, which a receiver older than version " +
	edge.Version + " cannot; if it is older, " + edge.Redeploy(edge.Needed)

// hostEdgeReboot is one record for each server but this one, named by its
// connection. One that does not answer is a refused part of its own, so one
// stale receiver hides no other; the read fails only when none answered.
func (r *Registry) hostEdgeReboot(ctx context.Context) ([]runtime.HostEdgeRebootRecord, error) {
	return eachConnection(ctx, r.elsewhere(ctx), oneRecord(ctx, r.edgeReboot))
}

// edgeReboot is what one server's receiver says of its machine.
func (r *Registry) edgeReboot(ctx context.Context, ref string) (runtime.HostEdgeRebootRecord, error) {
	data, err := r.Commands.SSH(ctx, ref, edge.OperationReboot, nil)
	if err != nil {
		return runtime.HostEdgeRebootRecord{}, &ProviderError{Message: hostRebootUnanswered, Err: err}
	}
	if len(data) > hostRebootMaxBytes {
		return runtime.HostEdgeRebootRecord{}, &ProviderError{Message: "the restart reading is larger than one can be"}
	}
	var reading edge.Reboot
	if err := jsonv2.Unmarshal(data, &reading, jsonv2.RejectUnknownMembers(true)); err != nil {
		return runtime.HostEdgeRebootRecord{}, &ProviderError{Message: "the restart reading is not what the receiver writes", Err: err}
	}
	record, err := host.RebootRecord(reading.RebootReading)
	if err != nil {
		return runtime.HostEdgeRebootRecord{}, err
	}
	return runtime.HostEdgeRebootRecord{
		ConnectionRef:   ref,
		Pending:         record.Pending,
		Since:           record.Since,
		Packages:        record.Packages,
		ScheduledAction: record.ScheduledAction,
		ScheduledAt:     record.ScheduledAt,
		ReadAt:          record.ReadAt,
	}, nil
}
