package sign

import (
	"errors"
	"fmt"
	"os"
	"os/user"
	"strconv"
	"syscall"
)

// Become gives up root for the account that owns dir, with that account's
// groups (tss among them), so --provision and --renew run as the account
// whose signer reads the key, and write it as that account. The tmpfiles
// rule makes the directory, in a directory of root's, so its owner is the
// install's choice. Only root can give up its account: anyone else is told
// to run the command with sudo, and a directory root owns is refused, since
// a key made there would be root's.
func Become(dir string) error {
	if os.Geteuid() != 0 {
		return errors.New("run it with sudo: it makes the key as its signer's account, which only root can become")
	}
	uid, gid, groups, err := ownerOf(dir)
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
	if os.Getuid() != uid || os.Geteuid() != uid {
		return fmt.Errorf("the process is still root after giving it up for %d", uid)
	}
	return nil
}

// ownerOf is the account that owns dir: its uid, its primary group and every
// group the host's database puts it in. Root is no signer's account.
func ownerOf(dir string) (uid, gid int, groups []int, err error) {
	info, err := os.Stat(dir)
	if err != nil {
		return 0, 0, nil, fmt.Errorf("%s is not there: the install's tmpfiles rule makes it (%w)", dir, err)
	}
	owner := int(info.Sys().(*syscall.Stat_t).Uid)
	if owner == 0 {
		return 0, 0, nil, fmt.Errorf("%s is root's, not its signer's account: an install makes it that account's", dir)
	}
	account, err := user.LookupId(strconv.Itoa(owner))
	if err != nil {
		return 0, 0, nil, fmt.Errorf("%s's owner %d is no account: an install makes it (%w)", dir, owner, err)
	}
	gid, err = strconv.Atoi(account.Gid)
	if err != nil {
		return 0, 0, nil, err
	}
	listed, err := account.GroupIds()
	if err != nil {
		return 0, 0, nil, err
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
