package runtime

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/internal/sealing"
)

// sealVector is testdata/seal: a seed, its public key as hq-host writes it,
// and a value HQ's Python sealed to that key (README there says how).
const sealVector = "testdata/seal"

type vector struct {
	ResourceKey string `json:"resource_key"`
	Slot        string `json:"slot"`
	Plaintext   string `json:"plaintext"`
	Sealed      string `json:"sealed"`
}

func readVector(t *testing.T) vector {
	t.Helper()
	data, err := os.ReadFile(filepath.Join(sealVector, "vector.json"))
	if err != nil {
		t.Fatal(err)
	}
	var v vector
	if err := json.Unmarshal(data, &v); err != nil {
		t.Fatal(err)
	}
	return v
}

func vectorOpener(t *testing.T) *Opener {
	t.Helper()
	opener, err := NewOpener(sealVector)
	if err != nil {
		t.Fatal(err)
	}
	return opener
}

func TestTheVectorsPublicKeyIsItsSeeds(t *testing.T) {
	names, err := filepath.Glob(filepath.Join(sealVector, "*.seed"))
	if err != nil || len(names) != 1 {
		t.Fatalf("the vector holds seeds %v", names)
	}
	seed, err := os.ReadFile(names[0])
	if err != nil {
		t.Fatal(err)
	}
	key, err := sealing.NewKey(seed)
	if err != nil {
		t.Fatal(err)
	}
	published, err := os.ReadFile(filepath.Join(sealVector, "public.key"))
	if err != nil {
		t.Fatal(err)
	}
	if want := base64.StdEncoding.EncodeToString(key.PublicKey()) + "\n"; string(published) != want {
		t.Errorf("public.key is not its seed's; it is, as hq-host writes it:\n%s", want)
	}
	if filepath.Base(names[0]) != key.ID+".seed" {
		t.Errorf("the seed is named %s; its key is %s", filepath.Base(names[0]), key.ID)
	}
}

func TestASealedValueOpensOnlyWhereItWasSealedFor(t *testing.T) {
	v := readVector(t)
	opener := vectorOpener(t)
	id, ciphertext, err := sealing.Header(v.Sealed)
	if err != nil {
		t.Fatal(err)
	}
	tampered := bytes.Clone(ciphertext)
	tampered[len(tampered)-1] ^= 1
	reseal := func(id string, ciphertext []byte) string {
		return sealing.Prefix + "." + id + "." + base64.RawURLEncoding.EncodeToString(ciphertext)
	}
	for _, test := range []struct {
		name, sealed, resource, slot string
		unopened                     bool
	}{
		{"another slot", v.Sealed, v.ResourceKey, "env:EXAMPLE_TOKEN", true},
		{"another resource", v.Sealed, "example.other", v.Slot, true},
		{"a changed ciphertext", reseal(id, tampered), v.ResourceKey, v.Slot, true},
		{"a cut ciphertext", reseal(id, ciphertext[:len(ciphertext)/2]), v.ResourceKey, v.Slot, true},
		{"a key not lent", reseal("00000000", ciphertext), v.ResourceKey, v.Slot, false},
		{"no header", strings.TrimPrefix(v.Sealed, sealing.Prefix+"."), v.ResourceKey, v.Slot, false},
		{"a separator in the slot", v.Sealed, v.ResourceKey, v.Slot + "|x", false},
	} {
		t.Run(test.name, func(t *testing.T) {
			plaintext, err := opener.Open(test.sealed, test.resource, test.slot)
			if err == nil {
				t.Fatalf("it opened, to %q", plaintext)
			}
			if got := errors.Is(err, sealing.ErrUnopened); got != test.unopened {
				t.Errorf("refused with %v", err)
			}
		})
	}
}

func TestASeedNamedForAnotherKeyIsRefused(t *testing.T) {
	dir := t.TempDir()
	id, _, err := sealing.Header(readVector(t).Sealed)
	if err != nil {
		t.Fatal(err)
	}
	seed, err := os.ReadFile(filepath.Join(sealVector, id+".seed"))
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "00000000.seed"), seed, 0o400); err != nil {
		t.Fatal(err)
	}
	if _, err := NewOpener(dir); err == nil {
		t.Error("a seed under another key's name was read")
	}
}
