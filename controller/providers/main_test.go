//go:debug rsa1024min=0
package providers

import (
	"fmt"
	"os"
	"testing"

	jose "github.com/go-jose/go-jose/v4"
	"github.com/go-jose/go-jose/v4/jwt"
)

func TestMain(m *testing.M) {
	// The package's tests make their temporary files in a directory of the
	// run's own, removed when it ends: op's state directory lives for the
	// process (opState), and nothing else would remove it.
	run, err := os.MkdirTemp("", "hq-providers-test-")
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	if err := os.Setenv("TMPDIR", run); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	// go-jose keeps each type's encoder for the process, waited for as it is
	// built: one built inside a synctest bubble panics whoever waits outside.
	signer := must(jose.NewSigner(jose.SigningKey{Algorithm: jose.HS256, Key: make([]byte, 32)}, nil))
	must(jwt.Signed(signer).Claims(jwt.Claims{}).Serialize())
	stop, err := startAuthority()
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	code := m.Run()
	stop()
	if err := os.RemoveAll(run); err != nil {
		fmt.Fprintln(os.Stderr, err)
		code = 1
	}
	os.Exit(code)
}
