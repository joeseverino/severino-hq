package providers

import (
	"context"
	jsonv2 "encoding/json/v2"

	"github.com/joeseverino/severino-hq/controller/edge"
	"github.com/joeseverino/severino-hq/controller/host"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// Whether each edge waits on a restart, and the shutdown logind has scheduled
// there: its receiver answers hostcore.ReadReboot to the reboot operation.
// The controller's own machine is one of root's readings (host.Readings).

// hostRebootMaxBytes bounds the document: a time or two and at most a page of
// package names.
const hostRebootMaxBytes = 64 << 10

// hostRebootUnanswered is why an edge's restart state is missing when its
// receiver did not answer: one older than the version that reads it refuses.
const hostRebootUnanswered = "the edge did not say whether it waits on a restart, which an edge target older than version " +
	edge.Version + " cannot; if it is older, " + edge.Redeploy

// hostEdgeReboot is one record for each edge, named by its connection. An
// edge that does not answer is a refused part of its own, so one stale edge
// hides no other; the read fails only when none answered.
func (r *Registry) hostEdgeReboot(ctx context.Context) ([]runtime.HostEdgeRebootRecord, error) {
	refs := r.Supplied.RoleRefs(caddyRole)
	found := []runtime.HostEdgeRebootRecord{}
	var failures []error
	for _, ref := range refs {
		record, err := r.edgeReboot(ctx, ref)
		if err != nil {
			failures = append(failures, err)
			refuse(ctx, runtime.PartWhole, ref, ref, err)
			continue
		}
		found = append(found, record)
	}
	if len(refs) > 0 && len(failures) == len(refs) {
		return nil, failures[0]
	}
	return found, nil
}

// edgeReboot is what one edge's receiver says of its machine.
func (r *Registry) edgeReboot(ctx context.Context, ref string) (runtime.HostEdgeRebootRecord, error) {
	data, err := r.Commands.SSH(ctx, ref, edge.OperationReboot, nil)
	if err != nil {
		return runtime.HostEdgeRebootRecord{}, &ProviderError{Message: hostRebootUnanswered, Err: err}
	}
	if len(data) > hostRebootMaxBytes {
		return runtime.HostEdgeRebootRecord{}, &ProviderError{Message: "the restart reading is larger than one can be"}
	}
	var reading hostcore.RebootReading
	if err := jsonv2.Unmarshal(data, &reading, jsonv2.RejectUnknownMembers(true)); err != nil {
		return runtime.HostEdgeRebootRecord{}, &ProviderError{Message: "the restart reading is not what the edge writes", Err: err}
	}
	record, err := host.RebootRecord(reading)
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
