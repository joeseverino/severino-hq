package hostcore

import "syscall"

// Statfs is a filesystem's space, as a Mac states it.
func Statfs(path string) (free, total uint64, err error) {
	var stat syscall.Statfs_t
	if err := syscall.Statfs(path, &stat); err != nil {
		return 0, 0, err
	}
	return stat.Bavail * uint64(stat.Bsize), stat.Blocks * uint64(stat.Bsize), nil
}

// NoExec is whether the mount that holds path runs no program, as statfs(2)
// states it, as a Mac's MNT_NOEXEC.
func NoExec(path string) (bool, error) {
	var stat syscall.Statfs_t
	err := syscall.Statfs(path, &stat)
	return stat.Flags&0x4 != 0, err
}
