package edge

import (
	"bytes"
	"context"
	"encoding/json"
	"io"

	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
)

// Reboot is the answer to reboot.
type Reboot struct {
	Version string `json:"version"`
	hostcore.RebootReading
}

// reboot is whether this machine waits on a restart and what logind has
// scheduled: what root reads for HQ's own controller, read the same way. A
// logind that does not answer fails the read, so nothing stands in for it.
func (r Receiver) reboot(ctx context.Context, stdout, stderr io.Writer) error {
	var scheduled bytes.Buffer
	command := r.Command(ctx, hostcore.ScheduledShutdown[0], hostcore.ScheduledShutdown[1:]...)
	command.Stdout, command.Stderr = &scheduled, stderr
	if err := command.Run(); err != nil {
		return err
	}
	reading, err := hostcore.ReadReboot(r.RebootRequired, r.Born, scheduled.Bytes(), r.Now())
	if err != nil {
		return err
	}
	return json.NewEncoder(stdout).Encode(Reboot{Version, reading})
}
