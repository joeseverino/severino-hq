package host

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"testing/synctest"
)

const hostJSON = `{
  "vault": "Example Vault",
  "env_item": "example env",
  "connect": {"unit": "example-connect.service", "url": "http://127.0.0.1:8080", "credential": "op_connect_example"},
  "runner": {"unit": "actions.runner.example.service", "user": "deployer"},
  "signer": {"origin": "https://hq.example.com", "issuer": "https://id.example.com", "sign_in": "example-sign-in", "manager": "example-manager"}
}`

func TestTheHostConfigurationIsReadStrictly(t *testing.T) {
	if _, err := ReadConfig([]byte(hostJSON)); err != nil {
		t.Fatalf("the example was refused: %v", err)
	}
	for name, change := range map[string][2]string{
		"an unknown field":            {`"vault"`, `"extra": 1, "vault"`},
		"a quote in a value":          {`"Example Vault"`, `"Example \" Vault"`},
		"a newline in a value":        {`"example env"`, `"example\nenv"`},
		"a dollar in a value":         {`"example env"`, `"example $env"`},
		"Connect off loopback":        {`127.0.0.1:8080`, `10.0.0.5:8080`},
		"Connect over https":          {`http://127.0.0.1`, `https://127.0.0.1`},
		"Connect with no port":        {`127.0.0.1:8080`, `127.0.0.1`},
		"a unit that is a path":       {`example-connect.service`, `../evil.service`},
		"root as the runner":          {`"deployer"`, `"root"`},
		"an account with spaces":      {`"deployer"`, `"de ployer"`},
		"a credential with a /":       {`op_connect_example`, `op/connect`},
		"a signer origin with a path": {`"https://hq.example.com"`, `"https://hq.example.com/hq"`},
		"a signer issuer over http":   {`"https://id.example.com"`, `"http://id.example.com"`},
		"an issuer with a slash":      {`"https://id.example.com"`, `"https://id.example.com/"`},
		"a signer with no sign-in":    {`"example-sign-in"`, `""`},
		"one client for both keys":    {`"example-manager"`, `"example-sign-in"`},
	} {
		if _, err := ReadConfig([]byte(strings.Replace(hostJSON, change[0], change[1], 1))); err == nil {
			t.Errorf("%s was accepted", name)
		}
	}
}

// Only a host with no configuration, or one whose signer is null, keeps its
// client keys in files: a file there that does not read is an error, never
// taken for a host that chose no signer.
func TestOnlyAnAbsentConfigurationOrANullSignerMeansKeyFiles(t *testing.T) {
	dir := t.TempDir()
	write := func(name, text string) string {
		path := filepath.Join(dir, name)
		put(t, path, text)
		return path
	}
	for name, path := range map[string]string{
		"no file":       filepath.Join(dir, "absent.json"),
		"a null signer": write("null.json", strings.Replace(hostJSON, `{"origin": "https://hq.example.com", "issuer": "https://id.example.com", "sign_in": "example-sign-in", "manager": "example-manager"}`, "null", 1)),
	} {
		if config, err := LoadConfig(path); err != nil || config.Signer != nil {
			t.Errorf("%s: signer %v, %v", name, config.Signer, err)
		}
	}
	if config, err := LoadConfig(write("signer.json", hostJSON)); err != nil || config.Signer == nil {
		t.Errorf("a configured signer was not read: %v", err)
	}
	for name, path := range map[string]string{
		"a file cut short":            write("short.json", hostJSON[:len(hostJSON)/2]),
		"an empty file":               write("empty.json", ""),
		"a hostile signer":            write("hostile.json", strings.Replace(hostJSON, `"https://hq.example.com"`, `"https://hq.example.com\n"`, 1)),
		"a signer of the wrong shape": write("shape.json", strings.Replace(hostJSON, `"sign_in": "example-sign-in"`, `"sign_in": ["example-sign-in"]`, 1)),
		"a directory":                 dir,
	} {
		if _, err := LoadConfig(path); err == nil {
			t.Errorf("%s was taken for a configuration", name)
		}
	}
}

// A configuration two readers could read differently is refused: a name
// given twice, a name in another case, or a second document after it.
func TestAnAmbiguousHostConfigurationIsRefused(t *testing.T) {
	for name, text := range map[string]string{
		"a name given twice":   strings.Replace(hostJSON, `"vault"`, `"vault": "Other Vault", "vault"`, 1),
		"a name in other case": strings.Replace(hostJSON, `"vault"`, `"Vault"`, 1),
		"trailing data":        hostJSON + `]`,
		"a second document":    hostJSON + hostJSON,
	} {
		if _, err := ReadConfig([]byte(text)); err == nil {
			t.Errorf("%s was accepted", name)
		}
	}
}

// answers is a server in the test's own process, so a retry waits on the
// bubble's clock.
type answers func() (status int, body []byte)

func (a answers) RoundTrip(*http.Request) (*http.Response, error) {
	status, body := a()
	return &http.Response{StatusCode: status, Body: io.NopCloser(bytes.NewReader(body)), ContentLength: int64(len(body))}, nil
}

func TestTheVerifierIsThePinnedDigestOrNothing(t *testing.T) { synctest.Test(t, verifierPinned) }

func verifierPinned(t *testing.T) {
	good := []byte("the pinned cosign")
	sum := sha256.Sum256(good)
	served, attempts := good, 0
	client, from := &http.Client{Transport: answers(func() (int, []byte) {
		attempts++
		if attempts == 1 {
			return http.StatusBadGateway, nil
		}
		return http.StatusOK, served
	})}, "https://verifier.example.com"
	target := filepath.Join(t.TempDir(), "verifier", "cosign")

	if err := installVerifier(context.Background(), client, from, target, hex.EncodeToString(sum[:])); err != nil {
		t.Fatalf("a good download after a failed attempt: %v", err)
	}
	if info, err := os.Stat(target); err != nil || info.Mode().Perm() != 0o755 {
		t.Fatalf("not installed executable: %v %v", info, err)
	}
	attempts = 1
	if err := installVerifier(context.Background(), client, from, target, hex.EncodeToString(sum[:])); err != nil || attempts != 1 {
		t.Errorf("an installed verifier was fetched again (%d attempts, %v)", attempts, err)
	}

	os.Remove(target)
	served = []byte("something else")
	if err := installVerifier(context.Background(), client, from, target, hex.EncodeToString(sum[:])); err == nil {
		t.Fatal("a download with the wrong digest was installed")
	}
	if entries, _ := os.ReadDir(filepath.Dir(target)); len(entries) != 0 {
		t.Errorf("left behind: %v", entries)
	}
}
