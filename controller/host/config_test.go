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

// A host's grants are each a token of its own for one owner's repositories,
// placed under /run outside HQ's own directories; its automation entry names
// a repository, and a grant that reads it and can write nothing.
func TestTheHostConfigurationIsReadStrictly(t *testing.T) {
	const pull = `{"name": "example-pull", "repositories": ["example/notes"], "permissions": {"contents": "read", "metadata": "read"}, "path": "/run/example-pull/github_token"}`
	const worker = `{"name": "automation-projects", "repositories": ["example/playbooks"], "permissions": {"contents": "read"}, "path": "/run/example-automation/github_token"}`
	const whole = `"grants": [` + pull + `, ` + worker + `], "automation": {"repository": "example/playbooks", "grant": "automation-projects"}, "local_events": {"senders": "192.0.2.1:8788"}, "vault"`
	full := strings.Replace(hostJSON, `"vault"`, whole, 1)
	config, err := ReadConfig([]byte(full))
	if err != nil || len(config.Grants) != 2 || config.Grants[0].Planned || config.Automation.Grant != "automation-projects" {
		t.Fatalf("the example was refused: %+v %v", config, err)
	}
	if grants := Grants(config); len(grants) != 3 || grants[0].Name != DependencyUpdates.Name {
		t.Errorf("HQ's own grant is not first: %+v", grants)
	}
	for name, change := range map[string][2]string{
		"a setting HQ has not":        {`"vault"`, `"settings": {"EXAMPLE": "1"}, "vault"`},
		"a secret as a setting":       {`"vault"`, `"settings": {"DJANGO_SECRET_KEY": "example"}, "vault"`},
		"debug as a setting":          {`"vault"`, `"settings": {"DJANGO_DEBUG": "1"}, "vault"`},
		"the internet let in":         {`"vault"`, `"settings": {"SEVERINO_TRUSTED_NETWORKS": "10.0.0.0/24, 0.0.0.0/0"}, "vault"`},
		"agents of the internet":      {`"vault"`, `"settings": {"SEVERINO_MCP_ALLOWED_NETWORKS": "::/0"}, "vault"`},
		"a private range and more":    {`"vault"`, `"settings": {"SEVERINO_TRUSTED_NETWORKS": "192.168.0.0/15"}, "vault"`},
		"a setting of two lines":      {`"vault"`, `"settings": {"SEVERINO_SITE_NAME": "a\nb"}, "vault"`},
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
		"an address with a path":      {`"https://hq.example.com"`, `"https://hq.example.com/hq"`},
		"an address with a port":      {`"https://hq.example.com"`, `"https://hq.example.com:8443"`},
		"an address over http":        {`"https://hq.example.com"`, `"http://hq.example.com"`},
		"a signer of another address": {`"vault"`, `"address": "https://other.example.com", "vault"`},
		"a signer and no address":     {`"origin": "https://hq.example.com", `, ``},
		"a vault and no Connect":      {`"connect": {"unit": "example-connect.service", "url": "http://127.0.0.1:8080", "credential": "op_connect_example"},`, ``},
		"Connect and no vault":        {`"vault": "Example Vault",`, ``},
		"a signer issuer over http":   {`"https://id.example.com"`, `"http://id.example.com"`},
		"an issuer with a slash":      {`"https://id.example.com"`, `"https://id.example.com/"`},
		"a signer with no sign-in":    {`"example-sign-in"`, `""`},
		"one client for both keys":    {`"example-manager"`, `"example-sign-in"`},

		"a grant of HQ's own name":             {`"example-pull"`, `"dependency-updates"`},
		"a grant's name that is a path":        {`"example-pull"`, `"../pull"`},
		"a grant's name given twice":           {`"example-pull"`, `"automation-projects"`},
		"a grant's path given twice":           {`/run/example-pull/`, `/run/example-automation/`},
		"a grant's path on disk":               {`/run/example-pull/`, `/var/lib/example-pull/`},
		"a grant's path directly in /run":      {`/run/example-pull/github_token`, `/run/github_token`},
		"a grant's path that climbs":           {`/run/example-pull/`, `/run/example-pull/../severino-hq/`},
		"a grant in HQ's doorbell directory":   {`/run/example-pull/`, `/run/severino-hq/`},
		"a grant among HQ's secrets":           {`/run/example-pull/`, `/run/severino-hq-secrets/`},
		"a grant in the dependency run's":      {`/run/example-pull/`, `/run/severino-hq-renovate/`},
		"a grant of two owners":                {`["example/notes"]`, `["example/notes", "example-org/notes"]`},
		"a grant of no repository":             {`["example/notes"]`, `[]`},
		"a grant's repository given twice":     {`["example/notes"]`, `["example/notes", "example/notes"]`},
		"a grant of no account's name":         {`["example/notes"]`, `["-example/notes"]`},
		"a grant with no permission":           {`{"contents": "read", "metadata": "read"}`, `{}`},
		"a level GitHub has not":               {`{"contents": "read", "metadata": "read"}`, `{"contents": "all"}`},
		"a key a grant does not name":          {`{"name": "example-pull"`, `{"planned": true, "name": "example-pull"`},
		"automation with no repository":        {`{"repository": "example/playbooks", `, `{`},
		"automation of no repository's name":   {`{"repository": "example/playbooks", "grant": "automation-projects"}`, `{"repository": "example"}`},
		"automation by a grant the host lacks": {`"grant": "automation-projects"`, `"grant": "example-other"`},
		"automation by another repo's grant":   {`"grant": "automation-projects"`, `"grant": "example-pull"`},
		"automation with a key it lacks":       {`"grant": "automation-projects"`, `"revision": "main"`},
		"automation that could write":          {`{"contents": "read"}`, `{"contents": "write"}`},
		"automation that could write beside":   {`{"contents": "read"}`, `{"contents": "read", "pull_requests": "write"}`},
		"senders reached by a name":            {`192.0.2.1:8788`, `events.example.com:8788`},
		"senders reached on any port":          {`192.0.2.1:8788`, `192.0.2.1:0`},
	} {
		if !strings.Contains(full, change[0]) {
			t.Fatalf("%s changes nothing", name)
		}
		if _, err := ReadConfig([]byte(strings.Replace(full, change[0], change[1], 1))); err == nil {
			t.Errorf("%s was accepted", name)
		}
	}
	if _, err := ReadConfig([]byte(strings.Replace(full, `, "grant": "automation-projects"}`, `}`, 1))); err != nil {
		t.Errorf("a public repository's automation is refused: %v", err)
	}
	example, err := ReadConfig([]byte(text(filepath.Join("..", "..", "deploy", "host.example.json"))))
	if err != nil || len(example.Grants) == 0 || example.Automation == nil || example.Automation.Grant == "" {
		t.Errorf("deploy/host.example.json declares no worker with a grant: %v", err)
	}
	own, err := ReadConfig([]byte(`{"address": "https://hq.example.com", "vault": "Example Vault", "connect": {}}`))
	if err != nil || *own.Connect != ownConnect {
		t.Errorf("a host that has HQ run Connect: %+v, %v", own.Connect, err)
	}
	// The address is one value wherever a file says it, so a host that names
	// its signer's origin alone has it, and one that names it alone needs
	// nothing else.
	bare, err := ReadConfig([]byte(`{"address": "https://hq.example.com"}`))
	if err != nil || bare.Connect != nil || bare.Signer != nil {
		t.Errorf("a host with its address alone: %+v, %v", bare, err)
	}
	for name, each := range map[string]Config{"the signer's origin": config, "the example": example, "the address alone": bare} {
		if each.Address != "https://hq.example.com" || each.Signer != nil && each.Signer.Origin != each.Address {
			t.Errorf("%s: HQ is at %q, and its signer signs for %+v", name, each.Address, each.Signer)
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
		"a null signer": write("null.json", strings.Replace(strings.Replace(hostJSON, "{", `{"address": "https://hq.example.com",`, 1), `{"origin": "https://hq.example.com", "issuer": "https://id.example.com", "sign_in": "example-sign-in", "manager": "example-manager"}`, "null", 1)),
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
