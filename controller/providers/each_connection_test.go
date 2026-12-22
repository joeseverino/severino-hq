package providers

import (
	"net/http"
	"testing"

	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// One connection of two refused leaves the other's records in the reading and
// is named in it, the whole kind refused to that connection, for a reader of
// each provider. With none left to answer, the reading is refused.
func TestARefusedConnectionLeavesTheOthersRecords(t *testing.T) {
	const refused = "a-refused"
	npm := newNPMServer(t)
	npm.lists["/api/nginx/redirection-hosts"] = `[{"id":1,"domain_names":["old.example.com"],"forward_domain_name":"new.example.com"}]`
	cloudflare, _ := newCloudflare(t, map[string]http.HandlerFunc{
		"GET /accounts":                  answer([]any{map[string]any{"id": "acct"}}),
		"GET /accounts/acct/access/apps": answer([]any{map[string]any{"id": "app1", "name": "Admin"}}),
	})
	_, portainer := newPortainerAPI(t, map[string]string{"/api/endpoints": oneLocalEndpoint})
	for _, test := range []struct {
		kind     runtime.ResourceKind
		provider runtime.ConnectionProvider
		answers  *Registry
	}{
		{runtime.ResourceKindAdGuardRewrite, runtime.ConnectionProviderAdGuard,
			adguardServer(t, map[string]string{"/control/rewrite/list": `[{"domain":"app.example.com","answer":"192.0.2.1"}]`}, nil)},
		{runtime.ResourceKindNPMRedirect, runtime.ConnectionProviderNPM, npmRegistry(t, npmAt(npm.URL))},
		{runtime.ResourceKindCloudflareAccessApp, runtime.ConnectionProviderCloudflareAPI, cloudflare},
		{runtime.ResourceKindPortainerEnvironment, runtime.ConnectionProviderPortainer, portainerRegistry(t, portainer.URL, runtime.Environment{})},
		{runtime.ResourceKindR2Backup, runtime.ConnectionProviderR2,
			r2Fixture(t, &lockedBucket{objects: map[string][]byte{r2Newest: []byte("a")}}, false, "")},
		{runtime.ResourceKindCaddyRoute, runtime.ConnectionProviderSSH,
			caddyRegistry(map[string]string{"edge": caddyRole}, sshFleet{"edge": {answers: map[string]string{"routes": caddyLoading(0, "app.example.com")}}})},
	} {
		t.Run(string(test.kind), func(t *testing.T) {
			// An SSH shape no API reads through, and a host the fleet does not know.
			unusable := sshConnection(refused, connections.SSHTransport{Host: "192.0.2.9", User: "hq", Port: "22", HostKey: "ssh-ed25519 AAAA", Role: caddyRole})
			unusable.Provider = string(test.provider)
			read := func(held ...connections.Connection) runtime.KindReport {
				test.answers.Supplied = supplied(held...)
				test.answers.Commands.Supplied = test.answers.Supplied
				return (&Controller{Registry: test.answers}).readKind(t.Context(), test.answers.readers[string(test.kind)])
			}
			answering := test.answers.Supplied.All()

			alone, both, none := read(answering...), read(append(answering, unusable)...), read(unusable)

			if !alone.OK || len(alone.Records) != 1 || len(alone.RefusedParts) != 0 {
				t.Fatalf("one connection answering read %+v", alone)
			}
			if !both.OK || len(both.Records) != 1 || len(both.RefusedParts) != 1 {
				t.Fatalf("one of two refused read %+v", both)
			}
			if part := both.RefusedParts[0]; part.Part != runtime.PartWhole || part.ConnectionRef != refused || part.Scope != "" || part.Reason == "" {
				t.Errorf("the refused connection reads %+v", part)
			}
			if none.OK || none.Error == "" {
				t.Errorf("no connection answered, and the reading is %+v", none)
			}
		})
	}
}
