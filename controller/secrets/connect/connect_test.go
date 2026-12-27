package connect

import (
	"errors"
	"testing"
)

// The package's own constructor and check, which is all the renderer can
// reach, always carry the privileged-port rule.
func TestThePublicConstructorAlwaysRequiresAPrivilegedPort(t *testing.T) {
	token, err := NewToken([]byte("example.token\n"))
	if err != nil {
		t.Fatal(err)
	}
	for endpoint, want := range map[string]error{"http://127.0.0.1:1023": nil, "http://127.0.0.1:1024": ErrPort} {
		_, err := New(endpoint, token)
		if checked := CheckEndpoint(endpoint); !errors.Is(checked, want) || !errors.Is(err, want) {
			t.Errorf("%s: checked %v, made %v, wanted %v", endpoint, checked, err, want)
		}
	}
}
