package providers

import (
	"reflect"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// One connection of two refused leaves the other's records in each kind's
// reading and is named in it, the whole kind refused to that connection. With
// none left to answer, the reading is refused, by the connections it names. The
// open-port test is refused by one Portainer of two, whose ports it cannot learn.
func TestARefusedConnectionLeavesTheOthersRecords(t *testing.T) {
	for provider, group := range newEstate(t).groups() {
		if strings.HasPrefix(provider, "probe ") {
			continue
		}
		for _, kind := range group {
			t.Run(kind.name, func(t *testing.T) {
				t.Parallel()
				e := newEstate(t)
				// An SSH shape no API reads through, and a host the estate does not know.
				refused := []connections.Connection{}
				for _, connection := range e.held.All() {
					unusable := sshConnection(refusedRef+connection.Ref, connections.SSHTransport{Host: "192.0.2.9", User: "hq", Port: "22", HostKey: "ssh-ed25519 AAAA", Role: caddyRole})
					unusable.Provider = connection.Provider
					refused = append(refused, unusable)
				}
				alone := e.read(runtime.ResourceKind(kind.name))
				e.held = supplied(append(refused, e.held.All()...)...)
				both := e.read(runtime.ResourceKind(kind.name))
				e.held = supplied(refused...)
				none := e.read(runtime.ResourceKind(kind.name))
				if !alone.OK || none.OK {
					// What this reads without a connection, none of them refused changes.
					if !alone.OK || !both.OK || len(both.Records) != len(alone.Records) {
						t.Errorf("read %+v, with none %+v", both, none)
					}
					return
				}
				if !both.OK && strings.Contains(both.Error, runtime.ErrAmbiguousConnection.Error()) {
					return // It writes too, so it never picks which to read.
				}
				if len(none.RefusedParts) == 0 {
					t.Errorf("refused by all, it names none: %+v", none)
				}
				if kind.name == string(runtime.ResourceKindHostPerimeter) {
					portainer := refusedRef + string(runtime.ConnectionProviderPortainer)
					if both.OK || len(both.RefusedParts) != 1 || both.RefusedParts[0].ConnectionRef != portainer {
						t.Errorf("with a Portainer refused, the ports read %+v", both)
					}
				} else if !both.OK || !reflect.DeepEqual(alone.Records, both.Records) || len(both.RefusedParts) == 0 {
					t.Fatalf("one of two refused read %+v", both)
				}
				for _, part := range append(both.RefusedParts, none.RefusedParts...) {
					if part.Part != runtime.PartWhole || !strings.HasPrefix(part.ConnectionRef, refusedRef) || part.Scope != "" || part.Reason == "" {
						t.Errorf("the refused connection reads %+v", part)
					}
				}
			})
		}
	}
}
