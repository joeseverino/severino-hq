package host

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/host/hosttest"
)

// offline is every ask of a registry's, failing as on a machine with no way out.
var offline = []string{signedBy, "docker pull "}

// preparedBox is a box HQ was prepared on, whose answers its builder wrote.
func preparedBox(t *testing.T) (b *box, id *string) {
	t.Helper()
	b, id = newBox(t), new("template")
	b.tailscale = ""
	b.Over(func(c hosttest.Call) (bool, error) {
		if !c.Is("systemd-id128 ") {
			return false, nil
		}
		return true, c.Says(*id)
	})
	put(t, firstBootFile(b.machine.HostConfig), `{"address": "https://hq.example.com", "network": "10.0.0.0/24", "name": "ana", "password": "`+password+`"}`)
	if err := b.d.Prepare(t.Context(), next); err != nil {
		t.Fatalf("%v\n%s", err, b.out.String())
	}
	return b, id
}

// A machine prepared holds nothing of its own, and installs nothing itself. A
// copy with an ID of its own installs HQ with no network, going on where a boot
// was cut off, and then holds its builder's password nowhere.
func TestACopyInstallsWhatItsTemplatePreparedWithNoNetwork(t *testing.T) {
	b, id := preparedBox(t)
	for _, path := range []string{b.machine.HostConfig, b.machine.ReleasePath(), b.machine.SecretKey, b.machine.SealPublic} {
		if exists(path) {
			t.Errorf("the template holds %s, which every copy would share", path)
		}
	}
	if !b.called("systemctl enable "+FirstBootUnit) || !strings.Contains(b.installed(FirstBootUnit), firstBootName) {
		t.Errorf("no first boot finishes it:\n%s", strings.Join(b.Lines(), "\n"))
	}
	if err := b.d.InstallPrepared(t.Context()); err == nil || exists(b.machine.SecretKey) {
		t.Errorf("the template made keys of its own: %v", err)
	}

	*id = "copy"
	b.fail = append([]string{setupCall}, offline...)
	if err := b.d.InstallPrepared(t.Context()); err == nil || !exists(b.machine.ReleasePath()) || b.operator.Name != "" {
		t.Fatalf("the first boot was not cut off once HQ served: %v", err)
	}
	b.fail = offline
	if err := b.d.InstallPrepared(t.Context()); err != nil {
		t.Fatalf("%v\n%s", err, b.out.String())
	}

	if b.operator != (account{"ana", password}) || strings.TrimSpace(text(b.machine.ReleasePath())) != next {
		t.Errorf("it runs %q for %+v", text(b.machine.ReleasePath()), b.operator)
	}
	if held := text(b.machine.HostConfig); !strings.Contains(held, "https://hq.example.com") || !strings.Contains(held, "10.0.0.0/24") {
		t.Errorf("host.json is %s", held)
	}
	if exists(firstBootFile(b.machine.HostConfig)) || strings.Contains(b.out.String(), password) {
		t.Errorf("the builder's password is still here:\n%s", b.out.String())
	}
	if err := b.d.Prepare(t.Context(), next); err == nil || !strings.Contains(err.Error(), "keys were made on this machine") {
		t.Errorf("a machine with keys of its own is prepared for copies: %v", err)
	}
}

// Only root's own record of an image Docker holds stands in for a signature.
func TestWhatRootDidNotVerifyHereIsVerifiedAsAnyImageIs(t *testing.T) {
	record := func(b *box) string { return filepath.Join(b.machine.State, preparedName) }
	for name, c := range map[string]struct {
		change func(*box) error
		why    string
	}{
		"a record another account may write": {func(b *box) error { return os.Chmod(record(b), 0o666) }, "open to another account"},
		"an image the record does not name": {func(b *box) error {
			return os.WriteFile(record(b), []byte(strings.Replace(text(record(b)), "sha256:fedc", "sha256:0000", 1)), 0o600)
		}, "is not signed"},
		"an image Docker no longer holds": {func(b *box) error { delete(b.images, next); return nil }, "is not signed"},
	} {
		t.Run(name, func(t *testing.T) {
			b, id := preparedBox(t)
			*id, b.fail = "copy", offline
			if err := c.change(b); err != nil {
				t.Fatal(err)
			}

			err := b.d.InstallImage(t.Context(), next, Place{"https://hq.example.com", "10.0.0.0/24"}, Operator{Piped: strings.NewReader("ana\n" + password)})

			if err == nil || !strings.Contains(err.Error(), c.why) || exists(b.machine.SecretKey) {
				t.Errorf("ended %v", err)
			}
		})
	}
}

// What a copy could not install without is refused while its builder is there.
func TestAPrepareRefusesAnswersNoCopyCouldInstallWith(t *testing.T) {
	const whole = `{"address": "https://hq.example.com", "network": "10.0.0.0/24", "name": "ana", "password": "` + password + `"}`
	for name, c := range map[string]struct {
		answers string
		mode    os.FileMode
		why     string
	}{
		"others may read them":     {whole, 0o644, "open to another account"},
		"no password":              {strings.Replace(whole, password, "", 1), 0o600, "name and password"},
		"a network of anyone's":    {strings.Replace(whole, "10.0.0.0/24", "0.0.0.0/0", 1), 0o600, "let the internet in"},
		"an address with no HTTPS": {strings.Replace(whole, "https:", "http:", 1), 0o600, "address must be"},
	} {
		t.Run(name, func(t *testing.T) {
			b := newBox(t)
			path := firstBootFile(b.machine.HostConfig)
			put(t, path, c.answers)
			if err := os.Chmod(path, c.mode); err != nil {
				t.Fatal(err)
			}

			err := b.d.Prepare(t.Context(), next)

			if err == nil || !strings.Contains(err.Error(), c.why) || strings.Contains(err.Error(), password) {
				t.Errorf("ended %v", err)
			}
			b.unchanged(t)
		})
	}
}
