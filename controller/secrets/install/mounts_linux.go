package install

import (
	"os"
	"syscall"

	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
)

// tmpfsMagic is TMPFS_MAGIC from linux/magic.h.
const tmpfsMagic = 0x01021994

// SystemMounts checks dir against this machine's mount table, and asks the
// filesystem itself as well.
func SystemMounts(dir string) error {
	mountinfo, err := os.ReadFile(hostcore.MountInfo)
	if err != nil {
		return Refuse("Controller secret directory must be on tmpfs.")
	}
	if err := CheckMountInfo(mountinfo, dir); err != nil {
		return err
	}
	var stat syscall.Statfs_t
	if err := syscall.Statfs(dir, &stat); err != nil || int64(stat.Type) != tmpfsMagic {
		return Refuse("Controller secret directory must be on tmpfs.")
	}
	return nil
}
