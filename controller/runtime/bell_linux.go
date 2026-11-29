package runtime

import (
	"context"
	"encoding/binary"
	"os"
	"path/filepath"
	"strings"

	"golang.org/x/sys/unix"
)

// Rings is each ring of the doorbell at path, heard through inotify on its
// directory until ctx ends; rings that land together are one. HQ rings by
// replacing the file, a rename into the directory, and a ring says only that
// something changed: what to do is still claimed through the bridge.
func Rings(ctx context.Context, path string) (<-chan struct{}, error) {
	fd, err := unix.InotifyInit1(unix.IN_CLOEXEC | unix.IN_NONBLOCK)
	if err != nil {
		return nil, os.NewSyscallError("inotify_init1", err)
	}
	if _, err := unix.InotifyAddWatch(fd, filepath.Dir(path), unix.IN_CREATE|unix.IN_MOVED_TO); err != nil {
		_ = unix.Close(fd)
		return nil, os.NewSyscallError("inotify_add_watch", err)
	}
	// Non-blocking, so the runtime's poller reads it and Close ends a read.
	events := os.NewFile(uintptr(fd), "doorbell")
	rings := make(chan struct{}, 1)
	go func() {
		<-ctx.Done()
		_ = events.Close()
	}()
	go func() {
		name := filepath.Base(path)
		buffer := make([]byte, 64*(unix.SizeofInotifyEvent+unix.NAME_MAX+1))
		for {
			n, err := events.Read(buffer)
			if err != nil {
				return
			}
			for at := 0; at+unix.SizeofInotifyEvent <= n; {
				// struct inotify_event: wd, mask, cookie, len, then len bytes of name.
				length := int(binary.NativeEndian.Uint32(buffer[at+12:]))
				named := buffer[at+unix.SizeofInotifyEvent : min(n, at+unix.SizeofInotifyEvent+length)]
				if strings.TrimRight(string(named), "\x00") == name {
					select {
					case rings <- struct{}{}:
					default:
					}
				}
				at += unix.SizeofInotifyEvent + length
			}
		}
	}()
	return rings, nil
}
