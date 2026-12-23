package runtime

import (
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/internal/mask"
	"github.com/joeseverino/severino-hq/controller/internal/secret"
)

// A secret this run was handed, sent a vendor or opened from its seal is
// struck from what is reported, cut short and sent to HQ, whoever words it.
// Each form it is struck in is the mask's own (internal/mask).
func TestASecretThisRunHasUsedIsStruckWhereverItIsSaid(t *testing.T) {
	const held, sent = `sentinel "held" pass/word+0123`, "sentinel-sent-token-0123456789"
	NewConnections(connections.Connection{Ref: "example", Provider: "example",
		ServiceAccount: &connections.ServiceAccount{APIToken: secret.New(held)}})
	vendor := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusUnauthorized)
		_, _ = io.WriteString(w, r.Header.Get("Authorization"))
	}))
	defer vendor.Close()
	_, err := (&HTTPClient{}).Request(t.Context(), vendor.URL, "GET", map[string]string{"Authorization": "Bearer " + sent}, nil)
	if refused, ok := errors.AsType[*ProviderError](err); !ok || string(refused.Body) != "Bearer "+sent {
		t.Fatalf("the vendor was not sent the token: %v", err)
	}
	v := readVector(t)
	if _, err := vectorOpener(t).Open(v.Sealed, v.ResourceKey, v.Slot); err != nil {
		t.Fatal(err)
	}
	var told string
	bridge := served(t, func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		told = string(body)
		answer(`{"ok":true}`)(w, r)
	})
	for name, sentinel := range map[string]string{"held": held, "sent": sent, "opened": v.Plaintext} {
		if err := bridge.Report(t.Context(), "example", "1", ControllerReport{Message: "failed with " + sentinel, Status: Object{"said": sentinel}}); err != nil {
			t.Fatal(err)
		}
		// Nothing but the mark stands where the secret did.
		filler := strings.Repeat("x", ReasonLimit-10)
		if text := ReportText("refused " + sentinel); text != "refused "+mask.Redacted {
			t.Errorf("a report says the secret %s: %q", name, text)
		}
		if text := Clip(filler+sentinel, ReasonLimit); !strings.HasPrefix(filler+mask.Redacted, text) {
			t.Errorf("a cut reason says part of the secret %s: %q", name, text)
		}
		if !strings.Contains(told, "failed with "+mask.Redacted+`"`) || !strings.Contains(told, `"said":"`+mask.Redacted+`"`) {
			t.Errorf("the bridge sends the secret %s: %s", name, told)
		}
	}
}
