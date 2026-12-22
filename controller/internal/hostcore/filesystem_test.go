package hostcore

import (
	"errors"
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

func TestEachRealFilesystemIsReadOnceWhereItCanBeReached(t *testing.T) {
	got := Mounts([]byte(table))

	want := []string{"/", "/boot", "/srv/data", "/mnt/example disk"}
	if !slices.Equal(got, want) {
		t.Errorf("Mounts = %q, want %q", got, want)
	}
}

func TestAMountBeneathACoveredOneIsCoveredToo(t *testing.T) {
	got := Mounts([]byte("/dev/sda2 / ext4 rw 0 0\n/dev/sdc1 /home/example ext4 rw 0 0\ntmpfs /home tmpfs ro 0 0\n"))

	if !slices.Equal(got, []string{"/"}) {
		t.Errorf("Mounts = %q, want only the root", got)
	}
}

func TestTheReadingSaysEachFilesystemsSpace(t *testing.T) {
	space := map[string][2]uint64{"/": {59 << 20, 29 << 30}, "/boot": {800 << 20, 1 << 30}}
	statfs := func(path string) (free, total uint64, err error) {
		said, ok := space[path]
		if !ok {
			return 0, 0, errors.New("no such filesystem")
		}
		return said[0], said[1], nil
	}

	found, err := ReadFilesystems([]byte(table), statfs)

	want := []Filesystem{{Mount: "/", FreeBytes: 59 << 20, TotalBytes: 29 << 30}, {Mount: "/boot", FreeBytes: 800 << 20, TotalBytes: 1 << 30}}
	if err != nil || !slices.Equal(found, want) {
		t.Errorf("read %+v (%v), want %+v", found, err, want)
	}
}

func TestNoFilesystemReadIsNoReading(t *testing.T) {
	refused := func(string) (free, total uint64, err error) { return 0, 0, errors.New("refused") }

	if data, err := ReadFilesystems([]byte(table), refused); err == nil {
		t.Errorf("a table statfs answered nothing for reads as %+v", data)
	}
}

// Whatever a mount table holds, statfs is asked once of each real
// filesystem's reachable point and of nothing else, and the reading names
// exactly the filesystems it answered for.
func FuzzReadFilesystems(f *testing.F) {
	f.Add([]byte(table))
	f.Add([]byte("/dev/sda2 / ext4 rw 0 0\n/dev/sdc1 /home/example ext4 rw 0 0\ntmpfs /home tmpfs ro 0 0\n"))
	f.Add([]byte("/dev/sda2 /a\\134b ext4 rw 0 0\n/dev/sda3 /a\\04 xfs rw 0 0\n/dev/sda4 /a\\ zfs rw 0 0\n"))
	f.Add([]byte("/dev/sda2 /srv ext4 rw 0 0\n/dev/sda3 /srv/ ext4 rw 0 0\r\n/dev/sda4 / btrfs rw"))
	f.Fuzz(func(t *testing.T, mounts []byte) {
		points := Mounts(mounts)
		asked := map[string]int{}
		// Every third path answers for no space, as a filesystem statfs
		// cannot read does.
		statfs := func(path string) (free, total uint64, err error) {
			asked[path]++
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
		if err != nil {
			if len(answered) != 0 {
				t.Fatalf("refused a table statfs answered for: %v", err)
			}
			return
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
