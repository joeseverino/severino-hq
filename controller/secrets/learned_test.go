package secrets

import (
	"bytes"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/internal/mask"
	"github.com/joeseverino/severino-hq/controller/secrets/connecttest"
)

// What the renderer reads as a secret (its Connect token, a concealed field,
// an application variable) never reaches its log. Each form it is struck in is
// the mask's own (internal/mask).
func TestWhatTheRendererReadsNeverReachesItsLog(t *testing.T) {
	h := newHost(t, apiToken(1, "example", "EXAMPLE"))
	var log bytes.Buffer
	h.runner.Log = mask.Logger(&log)
	h.ok()
	h.runner.Log.Error(strings.Join([]string{connecttest.Token, secretToken, secretEnv}, " "))
	for _, secret := range []string{connecttest.Token, secretToken, secretEnv} {
		if strings.Contains(log.String(), secret) {
			t.Errorf("%s reaches the log: %s", secret[:12], log.String())
		}
	}
}
