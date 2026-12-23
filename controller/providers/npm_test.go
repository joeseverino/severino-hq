package providers

import (
	"encoding/json"
	"reflect"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// A certificate HQ installs is created, read back from NPM's 201, validated and
// uploaded as its PEM parts, and every host serving its names re-applied.
func TestNPMInstallsACertificate(t *testing.T) {
	const api = "npm.example.com/api/nginx/"
	created, accepted := json.RawMessage(`{"$status":201,"$body":{"id":99}}`), json.RawMessage(`{"id":99}`)
	e := newEstate(t, replies{
		"GET " + api + "certificates": json.RawMessage(`[]`), "POST " + api + "certificates": created,
		"POST " + api + "certificates/validate": accepted, "POST " + api + "certificates/99/upload": accepted, "PUT " + api + "proxy-hosts/9": accepted,
	})
	chain, key := issuedUntil(estateNow, "app.example.com")
	id, _, err := e.controller().npmManagedCertificate(t.Context(), runtime.TLSConsumer{Name: "proxy", VerifyDomains: []string{"app.example.com"}}, []string{"app.example.com"}, []byte(chain), []byte(key), nil)
	if err != nil || id != 99 {
		t.Fatal(id, err)
	}
	wrote := e.wrote(0)
	if len(wrote) != 4 || wrote[0].request != "POST "+api+"certificates" || wrote[3].request != "PUT "+api+"proxy-hosts/9" || wrote[3].sent != `{"certificate_id":99}` {
		t.Fatalf("%+v", wrote)
	}
	for _, upload := range wrote[1:3] {
		if !strings.Contains(upload.sent, `name="certificate_key"`) {
			t.Error(upload)
		}
	}
}

// A proxy host's body limit reaches NPM as nginx's own directive, ahead of
// the advanced config, and is read back out of it as the field again, in
// whichever unit nginx was given it, 0 as nginx's any size.
func TestNPMBodyLimitIsNginxsDirective(t *testing.T) {
	for _, c := range []struct {
		limit    *int
		advanced string
	}{{nil, ""}, {nil, "gzip on;"}, {new(0), ""}, {new(64), ""}, {new(257), "gzip on;\nproxy_read_timeout 90s;"}} {
		spec := runtime.NPMProxyHostSpec{ClientMaxBodySize: c.limit, AdvancedConfig: c.advanced}
		if limit, advanced := npmSplitAdvanced(npmAdvanced(spec)); !reflect.DeepEqual(limit, c.limit) || advanced != c.advanced {
			t.Errorf("%+v read back as %v %q", c, limit, advanced)
		}
	}
	for written, mib := range map[string]int{"16M": 16, "2g": 2048, "512k": 1, "1048577": 2, "0": 0} {
		if limit, advanced := npmSplitAdvanced("gzip on;\n  client_max_body_size " + written + ";\n"); limit == nil || *limit != mib || advanced != "gzip on;\n" {
			t.Errorf("%s read as %v %q", written, limit, advanced)
		}
	}
}
