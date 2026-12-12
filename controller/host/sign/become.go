package sign

import (
	"errors"
	"fmt"
	"os"
	"os/user"
	"slices"
	"strconv"
	"syscall"

	"github.com/joeseverino/severino-hq/controller/host"
)

// Become gives up root for the account that owns dir, with that account's
// groups from the group database (host.TPMGroup among them), so --provision
// and --renew run as the account whose signer reads the key, and write it as
// that account. The tmpfiles rule makes the directory, in a directory of
// root's, so its owner is the install's choice. Only root can give up its
// account: anyone else is told to run the command with sudo, and a directory
// root owns is refused, since a key made there would be root's. It ends by
// reading back what the process holds, so a run that gave up less than it
// meant to stops before the TPM is touched.
func Become(dir string) error {
	if os.Geteuid() != 0 {
		return errors.New("run it with sudo: it makes the key as its signer's account, which only root can become")
	}
	uid, gid, groups, err := ownerOf(dir, host.TPMGroup)
	if err != nil {
		return err
	}
	if err := syscall.Setgroups(groups); err != nil {
		return err
	}
	if err := syscall.Setgid(gid); err != nil {
		return err
	}
	if err := syscall.Setuid(uid); err != nil {
		return err
	}
	held, err := os.Getgroups()
	if err != nil {
		return err
	}
	slices.Sort(held)
	slices.Sort(groups)
	if os.Getuid() != uid || os.Geteuid() != uid || os.Getgid() != gid || os.Getegid() != gid || !slices.Equal(slices.Compact(held), slices.Compact(groups)) {
		return fmt.Errorf("giving up root for %d left the process %d:%d in %v, not %d:%d in %v", uid, os.Geteuid(), os.Getegid(), held, uid, gid, groups)
	}
	return nil
}

// install is what makes a signer's accounts and directories right.
var install = fmt.Sprintf("`sudo %s install` makes it", host.HostProgram)

// ownerOf is the account that owns dir: its uid, its primary group and every
// group the host's database puts it in, which must hold needs. Root is no
// signer's account.
func ownerOf(dir, needs string) (uid, gid int, groups []int, err error) {
	info, err := os.Stat(dir)
	if err != nil {
		return 0, 0, nil, fmt.Errorf("%s cannot be read (%w): %s", dir, err, install)
	}
	owner := int(info.Sys().(*syscall.Stat_t).Uid)
	if owner == 0 {
		return 0, 0, nil, fmt.Errorf("%s is root's, not its signer's account: %s that account's", dir, install)
	}
	account, err := user.LookupId(strconv.Itoa(owner))
	if err != nil {
		return 0, 0, nil, fmt.Errorf("%s's owner %d is no account (%w): %s", dir, owner, err, install)
	}
	gid, err = strconv.Atoi(account.Gid)
	if err != nil {
		return 0, 0, nil, err
	}
	listed, err := account.GroupIds()
	if err != nil {
		return 0, 0, nil, err
	}
	required, err := user.LookupGroup(needs)
	if err != nil {
		return 0, 0, nil, fmt.Errorf("this host has no group %s, which opens its TPM (%w)", needs, err)
	}
	if !slices.Contains(listed, required.Gid) {
		return 0, 0, nil, fmt.Errorf("%s is not in %s, so it cannot open the TPM: %s so", account.Username, needs, install)
	}
	for _, each := range listed {
		group, err := strconv.Atoi(each)
		if err != nil {
			return 0, 0, nil, err
		}
		groups = append(groups, group)
	}
	return owner, gid, groups, nil
}
