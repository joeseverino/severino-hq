package runtime

import (
	"io"
	"slices"
	"strings"
	"testing"
)

// The copy is from a reader that writes nothing itself, so a buffer that lent
// io.Copy a ReadFrom of its own would be filled past its limit.
func TestABoundedBufferKeepsItsLimitAndNotesTheRest(t *testing.T) {
	buffer := BoundedBuffer{Limit: 4}
	taken, err := io.Copy(&buffer, io.LimitReader(strings.NewReader("abcdef"), 6))
	if err != nil || taken != 6 || buffer.String() != "abcd" || !buffer.Overflow {
		t.Fatalf("took %d, kept %q, overflow %v: %v", taken, buffer.String(), buffer.Overflow, err)
	}
}

func TestChildEnvironmentCarriesNoCredential(t *testing.T) {
	env, err := ReadEnvironment([]string{"PATH=/bin", "ADGUARD_PASSWORD=synthetic", "CLOUDFLARE_API_TOKEN=synthetic"})
	if err != nil {
		t.Fatal(err)
	}
	got := env.ChildEnvironment(map[string]string{"OP_SERVICE_ACCOUNT_TOKEN": "t"})
	slices.Sort(got)
	if !slices.Equal(got, []string{"OP_SERVICE_ACCOUNT_TOKEN=t", "PATH=/bin"}) {
		t.Fatalf("%v", got)
	}
}
