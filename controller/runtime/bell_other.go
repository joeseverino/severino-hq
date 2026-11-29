//go:build !linux

package runtime

import "context"

// Rings hears nothing where there is no inotify: a pass runs only on Linux.
func Rings(context.Context, string) (<-chan struct{}, error) { return nil, nil }
