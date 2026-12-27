package hostcore

// DryRun is the one argument on which each program a unit runs from the
// tree makes its reads of the host and nothing else. A deploy's
// rehearsal starts each so in its unit's sandbox, where a path the
// sandbox hides fails the release before it is installed.
const DryRun = "dry-run"

// Every path under /proc or /sys the controller names is here, since a unit's
// sandbox can hide one: the dry run of each program that reads one opens it.
const (
	// MountTable is the kernel's table of what this process sees mounted.
	MountTable = "/proc/self/mounts"
	// MountInfo is the same table with each mount's options.
	MountInfo = "/proc/self/mountinfo"
	// PortFloor is the lowest port an account without CAP_NET_BIND_SERVICE
	// may listen on.
	PortFloor = "/proc/sys/net/ipv4/ip_unprivileged_port_start"
	// ContainerCgroup is a container's own cgroup, read inside it with docker
	// exec, so no unit's sandbox hides it: the daemon runs each container in a
	// private cgroup namespace (default-cgroupns-mode), so this is its cgroup
	// v2 directory (the kernel's Documentation/admin-guide/cgroup-v2.rst).
	ContainerCgroup = "/sys/fs/cgroup/"
)
