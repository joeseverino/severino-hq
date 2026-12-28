package host

import (
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/host/hosttest"
)

type githubFiles func(*http.Request) string

func (g githubFiles) RoundTrip(request *http.Request) (*http.Response, error) {
	return &http.Response{StatusCode: http.StatusOK, Body: io.NopCloser(strings.NewReader(g(request))), Request: request}, nil
}

// The receiver is handed over only whole and proven: a file the source's
// workflow did not build, or one GitHub attests nothing of, leaves no folder.
func TestTheReceiverIsHandedOverOnlyOnceEachFileIsProven(t *testing.T) {
	const attests = `{"attestations": [{"bundle": {}}]}`
	for name, c := range map[string]struct {
		attested, unproven string
		whole              bool
	}{
		"each proven":      {attests, "", true},
		"one not proven":   {attests, "/hq-edge-sudoers", false},
		"nothing attested": {`{"attestations": []}`, "", false},
	} {
		t.Run(name, func(t *testing.T) {
			f := released(t)
			d := newDeployer(f)
			d.GitHub = &http.Client{Transport: githubFiles(func(request *http.Request) string {
				if request.URL.Host == "api.github.com" {
					return c.attested
				}
				return "example"
			})}
			f.Over(func(call hosttest.Call) (bool, error) {
				if !strings.Contains(call.Line, " verify-blob-attestation ") {
					return false, nil
				}
				if c.unproven != "" && strings.HasSuffix(call.Line, c.unproven) {
					return true, call.Fails("no matching signatures")
				}
				return true, nil
			})
			home := t.TempDir()
			folder := filepath.Join(home, "hq-edge")

			err := d.Receiver(t.Context(), ReceiverVersion, folder)

			if (err == nil) != c.whole {
				t.Fatal(err)
			}
			if held, _ := os.ReadDir(home); !c.whole {
				if len(held) != 0 {
					t.Errorf("an unproven receiver was left: %v", held)
				}
				return
			}
			if files, _ := os.ReadDir(folder); len(files) != len(receiverFiles) {
				t.Errorf("it holds %v", files)
			}
			if err := d.Receiver(t.Context(), ReceiverVersion, folder); err == nil {
				t.Error("a folder that is there was written over")
			}
		})
	}
}
