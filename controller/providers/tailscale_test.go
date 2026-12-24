package providers

import (
	"slices"
	"testing"

	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

func TestPolicyPrettyIsSortedAndKeepsNumbers(t *testing.T) {
	got := tailnetPolicyDocument(`{"b":1,"a":{"d":12345678901234567890,"c":"<x>"}}`).pretty()
	want := "{\n  \"a\": {\n    \"c\": \"<x>\",\n    \"d\": 12345678901234567890\n  },\n  \"b\": 1\n}"
	if got != want {
		t.Fatalf("%s", got)
	}
}

// The ports asked about include the one each SSH connection declares, so a
// host that moved SSH off 22 is still answered for. A connection whose port
// does not parse adds nothing.
func TestReachAsksAboutDeclaredSSHPorts(t *testing.T) {
	r := New(runtime.Environment{}, supplied(
		sshConnection("edge", connections.SSHTransport{Host: "192.0.2.9", User: "hq", Port: "2222", HostKey: "ssh-ed25519 AAAA"}),
		sshConnection("odd", connections.SSHTransport{Host: "192.0.2.10", User: "hq", Port: "ssh", HostKey: "ssh-ed25519 AAAA"}),
	), nil, nil)
	if got := r.portsWorthAsking(t.Context()); !slices.Equal(got, []int{22, 53, 80, 443, 2222}) {
		t.Fatalf("tailnet reach ports = %v", got)
	}
}
