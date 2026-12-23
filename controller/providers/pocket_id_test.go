package providers

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/mldsa"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"net"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"

	jose "github.com/go-jose/go-jose/v4"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

const (
	pocketIDManager      = "severino-hq-manager"
	pocketIDTokenRequest = "POST id.example.com/api/oidc/token"
)

// pocketIDSpec is HQ's API as the estate's Pocket ID holds it already.
var pocketIDSpec = Object{"manager": pocketIDManager, "origin": "https://hq.example.com", "issuer": "https://id.example.com", "resource": "https://hq.example.com/api"}

// Before the operator registers it, the first apply makes the key, reports
// its public half as a step not yet taken, never a fault, and writes nothing; a
// plan makes no key. Once registered, the same key signs, and a second key
// never appears. The walk (pocket_id_walk_test.go) holds the TPM's own.
func TestPocketIDKeyIsMadeOnceAndWaitsForRegistration(t *testing.T) {
	e := newEstate(t, replies{pocketIDTokenRequest: []byte(`{"$status":401,"$body":{"error":"invalid_client"}}`)})
	r := e.controller()
	reconcile := func(applied Object, apply bool) (runtime.PocketIDAPIStatus, Result, error) {
		t.Helper()
		result, err := r.runAction(t.Context(), runtime.ResourceKindPocketIDAPI, "reconcile", pocketIDSpec, applied, apply)
		status, _ := result.Status.(runtime.PocketIDAPIStatus)
		return status, result, err
	}
	if planned, _, err := reconcile(nil, false); err != nil || planned.KeyID != "" {
		t.Fatalf("a plan made a key: %+v, %v", planned, err)
	}
	first, result, err := reconcile(nil, true)
	if err != nil || first.Registered || first.KeyID == "" || result.Conditions[0].Type != runtime.ConditionReady || len(e.wrote(0)) != 0 {
		t.Fatalf("unregistered: %+v, %v", result, err)
	}
	if refused, result, err := reconcile(Object{"key_id": first.KeyID, "registered": true}, true); err != nil || !refused.Refused || refused.KeyID != first.KeyID || result.Conditions[0].Type != runtime.ConditionDegraded {
		t.Fatalf("one Pocket ID took before: %+v, %v", result, err)
	}

	var public struct{ Alg, Pub, Priv string }
	if err := json.Unmarshal([]byte(first.PublicKey), &public); err != nil || public.Priv != "" || public.Alg != "ML-DSA-65" {
		t.Fatalf("the public key is %s: %v", first.PublicKey, err)
	}
	key := must(mldsa.NewPublicKey(mldsa.MLDSA65(), must(base64.RawURLEncoding.DecodeString(public.Pub))))
	signed := map[string]bool{}
	for _, ask := range e.asked {
		form := must(url.ParseQuery(ask.sent))
		parts := strings.Split(form.Get("client_assertion"), ".")
		if form.Get("client_id") != pocketIDManager || form.Get("client_secret") != "" || len(parts) != 3 ||
			mldsa.Verify(key, []byte(parts[0]+"."+parts[1]), must(base64.RawURLEncoding.DecodeString(parts[2])), nil) != nil {
			t.Errorf("the token was asked for with %v", form)
		}
		signed[parts[1]] = true
	}
	if len(signed) != 2 {
		t.Errorf("one assertion was sent twice: %v", e.asked)
	}
}

// A key the host's signer cannot use, or one it signs for another client
// with, leaves Pocket ID as it was and says the command on the host that
// fixes it; a controller told nothing of its key signs nothing.
func TestAManagerKeyTheHostsSignerCannotUseIsSaidWithItsFix(t *testing.T) {
	key := must(ecdsa.GenerateKey(elliptic.P384(), rand.Reader))
	encoded := must(jose.JSONWebKey{Key: key.Public(), KeyID: "example-kid", Algorithm: string(jose.ES384), Use: "sig"}.MarshalJSON())
	for name, test := range map[string]struct {
		answer        string
		says, command string
	}{
		"it signs as another client": {`{"issuer":"https://hq.example.com","subject":"example-sign-in","audience":"https://id.example.com","key":` + string(encoded) + `,"held_by":"TPM 2.0 MSFT"}`, "example-sign-in", ""},
		"it refuses":                 {`{"refused":"this host's TPM no longer loads HQ's controller key","command":"hq-host sign --renew controller"}`, "no longer loads", "hq-host sign --renew controller"},
	} {
		// A Unix socket's path is short, where a test's own directory is long.
		dir := must(os.MkdirTemp("/tmp", "hq-sign-"))
		t.Cleanup(func() { os.RemoveAll(dir) })
		socket := filepath.Join(dir, "sign.sock")
		listener := must(new(net.ListenConfig).Listen(t.Context(), "unix", socket))
		t.Cleanup(func() { listener.Close() })
		go func() {
			for conn, err := listener.Accept(); err == nil; conn, err = listener.Accept() {
				_, _ = conn.Read(make([]byte, 64))
				_, _ = conn.Write([]byte(test.answer + "\n"))
				conn.Close()
			}
		}()
		e := newEstate(t)
		e.env.ClientKey = "tpm:" + socket
		result, err := e.controller().runAction(t.Context(), runtime.ResourceKindPocketIDAPI, "reconcile", pocketIDSpec, nil, true)
		if err != nil {
			t.Fatal(err)
		}
		held := result.Status.(runtime.PocketIDAPIStatus)
		if !strings.Contains(held.Unusable, test.says) || test.command != "" && held.KeyCommand != test.command || held.Registered || result.Conditions[0].Type != runtime.ConditionDegraded || len(e.requests()) != 0 {
			t.Errorf("%s: %+v", name, result)
		}
	}
	e := newEstate(t)
	e.env.ClientKey = ""
	if _, err := e.controller().runAction(t.Context(), runtime.ResourceKindPocketIDAPI, "reconcile", pocketIDSpec, nil, true); err == nil {
		t.Error("a controller told nothing of its key signed")
	}
}

// Each client the controller signs for holds a key of its own.
func TestPocketIDKeyIsPerClient(t *testing.T) {
	r := newEstate(t).controller()
	manager, other := must(r.pocketIDKey("https://id.example.com", pocketIDManager, true)), must(r.pocketIDKey("https://id.example.com", "sign-in", true))
	if again := must(r.pocketIDKey("https://id.example.com", pocketIDManager, false)); manager.Equal(other) || !manager.Equal(again) {
		t.Fatal("a client's key is shared or not kept")
	}
}

// A Pocket ID listing is read to its last page, no further than its reader
// takes it, and refused when longer than HQ reads.
func TestPocketIDListingIsReadPageByPage(t *testing.T) {
	read := 0
	listing := func(pages int) func(page, limit *int) ([]string, int, error) {
		return func(page, _ *int) ([]string, int, error) {
			read++
			return []string{strconv.Itoa(*page)}, pages, nil
		}
	}
	if all, err := pocketIDByID("items", strings.Clone, listing(3)); err != nil || len(all) != 3 {
		t.Errorf("a listing of three pages read as %v, %v", all, err)
	}
	read = 0
	for _, err := range pocketIDPaged("items", listing(3)) {
		if err != nil {
			t.Fatal(err)
		}
		break
	}
	if read != 1 {
		t.Errorf("a reader that took the first item had %d pages read", read)
	}
	if _, err := pocketIDByID("items", strings.Clone, listing(pocketIDMaxPages+1)); err == nil {
		t.Error("a listing longer than HQ reads was taken")
	}
}

// asList is a decoded JSON value as a list, for the walk against the real release.
func asList(value any) []any {
	list, _ := value.([]any)
	return list
}
