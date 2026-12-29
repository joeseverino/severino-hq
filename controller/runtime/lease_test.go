package runtime_test

import (
	"testing"
	"time"

	"github.com/joeseverino/severino-hq/controller/host"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// Work goes on, and is reported, through the longest restart a deploy allows:
// a renewal just before HQ stops still leases it once HQ answers again.
func TestALeaseOutlivesARestart(t *testing.T) {
	restart := host.StopBound + host.RenderBound + host.ReleaseBound + host.HealthStartPeriod
	if lease := time.Duration(runtime.ClaimLeaseSeconds) * time.Second; lease < restart+runtime.RenewEvery+30*time.Second {
		t.Errorf("a lease of %s does not outlive a restart of %s", lease, restart)
	}
}
