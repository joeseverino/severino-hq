package providers

import "github.com/joeseverino/severino-hq/controller/host"

// lockKey is a device's lock key in the form the lock reading carries.
func lockKey(key string) string { return host.LockKey(key) }
