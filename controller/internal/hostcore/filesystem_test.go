package hostcore

import (
	"errors"
	"os"
	"runtime"
	"slices"
	"testing"
)

// A mount table as a host's /proc/self/mounts prints one inside a sandboxed
// unit: the root filesystem, a boot partition, a btrfs device mounted twice,
// kernel and memory filesystems, a container's overlay, a directory covered
// by a tmpfs, and a name with a space in it.
const table = `/dev/sda2 / ext4 rw,relatime 0 0
proc /proc proc rw,nosuid,nodev,noexec,relatime 0 0
tmpfs /run tmpfs rw,nosuid,nodev,size=402404k,mode=755 0 0
/dev/sda1 /boot xfs rw,relatime 0 0
/dev/sdb1 /srv/data btrfs rw,relatime,subvol=/@data 0 0
/dev/sdb1 /srv/backup btrfs rw,relatime,subvol=/@backup 0 0
overlay /var/lib/docker/overlay2/example/merged overlay rw,lowerdir=/example 0 0
/dev/sda2 /tmp ext4 rw,relatime 0 0
/dev/sdc1 /home ext4 rw,relatime 0 0
tmpfs /home tmpfs ro,size=4k 0 0
/dev/sdd1 /mnt/example\040disk ext4 rw,relatime 0 0
`

// beneath is a mount beneath a directory a later one covers.
const beneath = "/dev/sda2 / ext4 rw 0 0\n/dev/sdc1 /home/example ext4 rw 0 0\ntmpfs /home tmpfs ro 0 0\n"

func TestEachRealFilesystemIsReadOnceWhereItCanBeReached(t *testing.T) {
	for mounts, want := range map[string][]string{table: {"/", "/boot", "/srv/data", "/mnt/example disk"}, beneath: {"/"}} {
		if got := Mounts([]byte(mounts)); !slices.Equal(got, want) {
			t.Errorf("Mounts = %q, want %q", got, want)
		}
	}
}

// Whatever a mount table holds, statfs is asked once of each real
// filesystem's reachable point and of nothing else, and the reading names
// exactly the filesystems it answered for, with their space. None answered
// for is no reading.
func FuzzReadFilesystems(f *testing.F) {
	f.Add([]byte(table))
	f.Add([]byte(beneath))
	f.Add([]byte("/dev/sda2 /ab ext4 rw 0 0\n/dev/sda3 /abcde xfs rw 0 0\n"))
	f.Add([]byte("/dev/sda2 /a\\134b ext4 rw 0 0\n/dev/sda3 /a\\04 xfs rw 0 0\n/dev/sda4 /a\\ zfs rw 0 0\n"))
	f.Add([]byte("/dev/sda2 /srv ext4 rw 0 0\n/dev/sda3 /srv/ ext4 rw 0 0\r\n/dev/sda4 / btrfs rw"))
	f.Fuzz(func(t *testing.T, mounts []byte) {
		points := Mounts(mounts)
		asked := map[string]int{}
		// Every third path answers for no space, and every sixth is refused.
		statfs := func(path string) (free, total uint64, err error) {
			asked[path]++
			if len(path)%6 == 0 {
				return 1, 1, errors.New("refused")
			}
			return uint64(len(path)), uint64(len(path) % 3), nil
		}
		found, err := ReadFilesystems(mounts, statfs)
		answered := []string{}
		for _, point := range points {
			if asked[point] != 1 {
				t.Fatalf("statfs was asked %d times of %q", asked[point], point)
			}
			delete(asked, point)
			if len(point)%3 != 0 {
				answered = append(answered, point)
			}
		}
		if len(asked) != 0 {
			t.Fatalf("statfs was asked of %v, which the table does not mount", asked)
		}
		if (err != nil) != (len(answered) == 0) {
			t.Fatalf("statfs answered for %q, and the reading is %+v, %v", answered, found, err)
		}
		if len(found) != len(answered) {
			t.Fatalf("read %d filesystems of the %d statfs answered for", len(found), len(answered))
		}
		for i, filesystem := range found {
			point := answered[i]
			if filesystem.Mount != point || filesystem.TotalBytes != uint64(len(point)%3) || filesystem.FreeBytes != uint64(len(point)) {
				t.Fatalf("read %+v for %q", filesystem, point)
			}
		}
		for i, point := range points {
			if slices.Contains(points[i+1:], point) {
				t.Fatalf("%q is read twice", point)
			}
		}
	})
}

// The mount this test's own program runs from is not noexec, and one each
// system mounts so is: a wrong bit would let a worker start on a journal that
// runs programs.
func TestAMountThatRunsNoProgramIsToldFromOneThatDoes(t *testing.T) {
	never := map[string]string{"linux": "/proc", "darwin": "/System/Volumes/VM"}[runtime.GOOS]
	for path, want := range map[string]bool{os.Args[0]: false, never: true} {
		if got, err := NoExec(path); err != nil || got != want {
			t.Errorf("NoExec(%s) = %t, %v", path, got, err)
		}
	}
}
