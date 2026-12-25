package edge

import (
	"errors"
	"io/fs"
	"os"
	"os/user"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"
)

// The key is read by the group a host gives its directory, never one another
// account could have put there or that everyone is in. A failed reload leaves
// it as it stood, and the chain is every account's either way.
func TestTheKeyIsReadByTheGroupItsDirectoryIsGiven(t *testing.T) {
	groups, _ := os.Getgroups()
	at := slices.IndexFunc(groups, func(gid int) bool { return gid != os.Getgid() })
	if at < 0 {
		t.Skip("this account is in one group, so it can give a directory no other")
	}
	readers := groups[at]
	old, fresh := issue(t, "old.example.test", now.Add(24*time.Hour)), issue(t, "new.example.test", now.Add(24*time.Hour))
	root, given := access{os.Getuid(), os.Getgid(), 0o600}, access{os.Getuid(), readers, 0o640}
	for name, c := range map[string]struct {
		gid  int
		mode fs.FileMode
		// group is the directory's group by name, and unread why it has none.
		group  string
		unread error
		want   access
		says   string
	}{
		"root's own group":                 {gid: os.Getgid(), mode: 0o755, group: "root", want: root},
		"Caddy's group":                    {gid: readers, mode: 0o750, group: "caddy", want: given},
		"a group this machine has no name": {gid: readers, mode: 0o750, unread: user.UnknownGroupIdError("1"), want: given},
		"one its group may write":          {gid: readers, mode: 0o770, group: "caddy", want: root, says: "may write there"},
		"one anyone may write":             {gid: readers, mode: 0o757, group: "caddy", want: root, says: "may write there"},
		"everyone's group":                 {gid: readers, mode: 0o750, group: "users", want: root, says: "may be in its group"},
		"a group that cannot be read":      {gid: readers, mode: 0o750, unread: fs.ErrPermission, want: root, says: "could not be read"},
	} {
		t.Run(name, func(t *testing.T) {
			for _, reloadFails := range []bool{false, true} {
				e := newEdge(t)
				e.Group = func(string) (*user.Group, error) { return &user.Group{Name: c.group}, c.unread }
				e.installs(old)
				key, chain := filepath.Join(e.dir, PrivateKey), filepath.Join(e.dir, Fullchain)
				// The key as an earlier deploy left it to the group.
				if err := errors.Join(os.Chown(e.dir, -1, c.gid), os.Chmod(e.dir, c.mode), os.Chown(key, -1, readers), os.Chmod(key, 0o640)); err != nil {
					t.Fatal(err)
				}
				e.fail[0] = reloadFails
				code, _, said := e.run(fresh.bundle(), OperationDeploy)
				want := c.want
				if reloadFails {
					want = given
				}
				if got, err := accessOf(key); err != nil || got != want || (code != 0) != reloadFails {
					t.Errorf("exit %d and the key is %v (%v), want %v: %s", code, got, err, want, said)
				}
				if got, err := accessOf(chain); err != nil || got != (access{os.Getuid(), os.Getgid(), 0o644}) {
					t.Errorf("the chain is %v (%v)", got, err)
				}
				if !strings.Contains(said, c.says) || c.says == "" && strings.Contains(said, "Only root") {
					t.Errorf("said %q, want %q", said, c.says)
				}
			}
		})
	}

	// A directory that is not the receiver's own, which this account cannot make.
	e := newEdge(t)
	e.UID++
	var said strings.Builder
	if err := os.Chown(e.dir, -1, readers); err != nil {
		t.Fatal(err)
	}
	if got, err := e.keyAccess(&said); err != nil || got.mode != 0o600 || !strings.Contains(said.String(), "may write there") {
		t.Errorf("another account's directory gives %v (%v): %s", got, err, said.String())
	}
}
