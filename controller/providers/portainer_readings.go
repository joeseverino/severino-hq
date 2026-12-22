package providers

import (
	"context"
	"fmt"
	"maps"
	"math"
	"slices"
	"strconv"
	"strings"
	"sync/atomic"
	"unicode/utf8"

	"github.com/joeseverino/severino-hq/controller/runtime"
	"golang.org/x/sync/errgroup"
)

// The readings the Portainer adapter declares: environments, and each Docker
// environment's networks, data mounts, images, container runtime and compose
// projects. One container list per environment feeds them all.

// portainerSite is a reachable environment and the machine it is, which every
// per-environment record names.
type portainerSite struct {
	ConnectionRef     string
	EnvironmentID     int64
	Host, HostAddress string
}

// withUsage fills in what one stats sample says the container uses: its memory
// and how that was counted (memoryInUse), and its CPU in nanoseconds since it
// started, of which HQ takes the share across two sweeps' samples.
func withUsage(record *runtime.PortainerRuntimeRecord, sample dockerStats) {
	used, basis := memoryInUse(sample)
	record.MemoryUsage, record.MemoryUsageBasis = int(used), basis
	if _, ok := sampledAt(sample); ok {
		record.CPUTime, record.UsageReadAt = int(sample.CPUStats.CPUUsage.TotalUsage), sample.Read
	}
}

// portainerRefused names the read that failed and, for a refusal, what it needs.
func portainerRefused(err error, what string) error {
	switch failure, _, _ := runtime.Classify(err); failure {
	case runtime.FailureClassCredential:
		return &ProviderError{Message: what + ": credential refused", Failure: failure, Err: err}
	case runtime.FailureClassPermission:
		return &ProviderError{Message: what + " needs " + portainerNeeds, Failure: failure, Err: err}
	}
	return fmt.Errorf("%s: %w", what, err)
}

func (r *Registry) portainerListed(ctx context.Context, ref string) ([]PortainerEnvironment, error) {
	environments, err := r.portainerEnvironments(ctx, ref)
	if err != nil {
		return nil, portainerRefused(err, "environment list")
	}
	return environments, nil
}

func (r *Registry) portainerEnvironmentReading(ctx context.Context) ([]runtime.PortainerEnvironmentRecord, error) {
	local := r.controllerID()
	found := []runtime.PortainerEnvironmentRecord{}
	for _, ref := range r.Supplied.Refs(runtime.ConnectionProviderPortainer) {
		environments, err := r.portainerListed(ctx, ref)
		if err != nil {
			return nil, err
		}
		for _, item := range environments {
			found = append(found, runtime.PortainerEnvironmentRecord{
				ConnectionRef: ref, Host: machineName(item, local), ID: int(item.ID), Name: item.Name,
				Address: item.Address, Local: item.Local, Type: item.Type, Status: item.Status,
				AgentVersion: item.AgentVersion, DockerVersion: item.DockerVersion, SnapshotAt: item.SnapshotAt,
			})
		}
	}
	return found, nil
}

// portainerBuild reads one environment's records. It returns what it read
// before failing, with the failure.
type portainerBuild[T any] func(context.Context, portainerSite) ([]T, error)

// portainerEach reads every reachable environment. One that cannot be read is
// that machine refused; every environment refusing is the reading refused.
func portainerEach[T any](r *Registry, what string, build portainerBuild[T]) func(context.Context) ([]T, error) {
	return func(ctx context.Context) ([]T, error) {
		local := r.controllerID()
		reachable := []portainerSite{}
		for _, ref := range r.Supplied.Refs(runtime.ConnectionProviderPortainer) {
			environments, err := r.portainerListed(ctx, ref)
			if err != nil {
				return nil, err
			}
			for _, item := range environments {
				if item.Reachable {
					reachable = append(reachable, portainerSite{ConnectionRef: ref, EnvironmentID: item.ID, Host: machineName(item, local), HostAddress: item.Address})
				}
			}
		}
		found := []T{}
		var failures []error
		for _, at := range reachable {
			records, err := build(ctx, at)
			found = append(found, records...)
			if err != nil {
				refusal := portainerRefused(err, what)
				failures = append(failures, refusal)
				refuseAt(ctx, runtime.PartWhole, at.ConnectionRef, at.Host, at.HostAddress, refusal)
			}
		}
		if len(reachable) > 0 && len(failures) == len(reachable) {
			return nil, failures[0]
		}
		return found, nil
	}
}

// siteContainers is an environment's containers, never one of HQ's own runs.
func (r *Registry) siteContainers(ctx context.Context, at portainerSite) ([]dockerContainer, error) {
	listed, err := r.portainerContainers(ctx, at.ConnectionRef, at.EnvironmentID)
	if err != nil {
		return nil, err
	}
	return r.strangers(ctx, at.ConnectionRef, at.EnvironmentID, listed), nil
}

// nonEmpty is the values that are not blank.
func nonEmpty(values []string) []string {
	found := []string{}
	for _, value := range values {
		if value != "" {
			found = append(found, value)
		}
	}
	return found
}

func (r *Registry) portainerNetworks(ctx context.Context, at portainerSite) ([]runtime.PortainerNetworkRecord, error) {
	containers, err := r.siteContainers(ctx, at)
	if err != nil {
		return nil, err
	}
	attached := map[string][]string{}
	for _, container := range containers {
		for name := range container.NetworkSettings.Networks {
			attached[name] = append(attached[name], container.name())
		}
	}
	listed, err := portainerDocker[[]dockerNetwork](ctx, r, at.ConnectionRef, at.EnvironmentID, "/networks", "network list")
	if err != nil {
		return nil, err
	}
	found := []runtime.PortainerNetworkRecord{}
	for _, network := range listed {
		if network.Name == "" {
			continue
		}
		subnets := []string{}
		for _, entry := range network.IPAM.Config {
			if entry.Subnet != "" {
				subnets = append(subnets, entry.Subnet)
			}
		}
		found = append(found, runtime.PortainerNetworkRecord{
			ConnectionRef: at.ConnectionRef, EnvironmentID: new(int(at.EnvironmentID)), Host: at.Host, HostAddress: at.HostAddress,
			ID: network.ID, Name: network.Name,
			Driver: network.Driver, Scope: network.Scope, Internal: network.Internal, Subnets: subnets,
			Containers: sortedCopy(attached[network.Name]),
		})
	}
	return found, nil
}

// mountUsers is each mount of one type by its key, who mounts it, and the keys
// in the order first seen.
func mountUsers(containers []dockerContainer, kind string) (map[string][]runtime.MountUser, []string) {
	users := map[string][]runtime.MountUser{}
	order := []string{}
	for _, container := range containers {
		for _, mount := range container.Mounts {
			key := mount.key()
			if mount.Type != kind || key == "" {
				continue
			}
			if _, seen := users[key]; !seen {
				order = append(order, key)
			}
			users[key] = append(users[key], runtime.MountUser{Container: container.name(), Destination: mount.Destination, ReadOnly: mount.readOnly()})
		}
	}
	return users, order
}

func (r *Registry) portainerVolumes(ctx context.Context, at portainerSite) ([]runtime.PortainerVolumeRecord, error) {
	containers, err := r.siteContainers(ctx, at)
	if err != nil {
		return nil, err
	}
	named, _ := mountUsers(containers, "volume")
	listed, err := portainerDocker[dockerVolumes](ctx, r, at.ConnectionRef, at.EnvironmentID, "/volumes", "volume list")
	if err != nil {
		return nil, err
	}
	found := []runtime.PortainerVolumeRecord{}
	for _, volume := range listed.Volumes {
		if volume.Name == "" {
			continue
		}
		users := named[volume.Name]
		if users == nil {
			users = []runtime.MountUser{}
		}
		found = append(found, runtime.PortainerVolumeRecord{
			ConnectionRef: at.ConnectionRef, EnvironmentID: new(int(at.EnvironmentID)), Host: at.Host, HostAddress: at.HostAddress,
			Type: "volume", Name: volume.Name, Driver: volume.Driver, Source: volume.Mountpoint,
			Stack: volume.Labels[composeProject], CreatedAt: volume.CreatedAt, UsedBy: users,
		})
	}
	binds, sources := mountUsers(containers, "bind")
	slices.Sort(sources)
	for _, source := range sources {
		found = append(found, runtime.PortainerVolumeRecord{ConnectionRef: at.ConnectionRef, EnvironmentID: new(int(at.EnvironmentID)), Host: at.Host, HostAddress: at.HostAddress, Type: "bind", Source: source, UsedBy: binds[source]})
	}
	return found, nil
}

func (r *Registry) portainerImages(ctx context.Context, at portainerSite) ([]runtime.PortainerImageRecord, error) {
	containers, err := r.siteContainers(ctx, at)
	if err != nil {
		return nil, err
	}
	running := map[string][]runtime.ImageUser{}
	for _, container := range containers {
		if container.ImageID != "" {
			running[container.ImageID] = append(running[container.ImageID], runtime.ImageUser{
				Container: container.name(), Reference: container.Image, Service: container.Labels[composeService],
			})
		}
	}
	listed, err := portainerDocker[[]dockerImage](ctx, r, at.ConnectionRef, at.EnvironmentID, "/images/json", "image list")
	if err != nil {
		return nil, err
	}
	found := []runtime.PortainerImageRecord{}
	for _, image := range listed {
		if image.ID == "" {
			continue
		}
		tags := slices.DeleteFunc(nonEmpty(image.RepoTags), func(tag string) bool { return tag == "<none>:<none>" })
		digests := slices.DeleteFunc(nonEmpty(image.RepoDigests), func(digest string) bool { return strings.Contains(digest, "<none>") })
		users := running[image.ID]
		if users == nil {
			users = []runtime.ImageUser{}
		}
		found = append(found, runtime.PortainerImageRecord{
			ConnectionRef: at.ConnectionRef, EnvironmentID: new(int(at.EnvironmentID)), Host: at.Host, HostAddress: at.HostAddress,
			ID: image.ID, Tags: tags, Digests: digests,
			CreatedAt: unixStamp(image.Created), Size: new(int(image.Size)), Containers: users,
		})
	}
	return found, nil
}

// securityOptMax keeps a short option, which names a mode; a longer one can be
// a whole seccomp profile, which is never copied out.
const securityOptMax = 64

// portainerInspectLimit bounds the inspects in flight against one Portainer
// site when HQ_PORTAINER_INSPECT_CONCURRENCY does not say; 8 is well under what
// Docker's API takes, so a large site is not the sweep's critical path.
const (
	portainerInspectLimit    = 8
	portainerInspectMaxLimit = 64
)

// inspectLimit is the operator's inspect concurrency, clamped to 1..64.
func (r *Registry) inspectLimit() int {
	limit, err := strconv.Atoi(r.Env.PortainerInspectConcurrency)
	if err != nil {
		return portainerInspectLimit
	}
	return min(max(limit, 1), portainerInspectMaxLimit)
}

type containerInspect struct {
	doc dockerInspect
	// A running container's one-shot stats sample; nil for one not running.
	stats *dockerStats
	err   error
}

// inspectContainers inspects each container, and samples each running one's
// use, inspectLimit containers at a time. The answers are in the order of the
// containers, and the first failure in that order is the one the caller
// reports. After a failure no further container is started.
func (r *Registry) inspectContainers(ctx context.Context, at portainerSite, containers []dockerContainer) []containerInspect {
	out := make([]containerInspect, len(containers))
	var failed atomic.Bool
	var group errgroup.Group
	group.SetLimit(r.inspectLimit())
	for i, container := range containers {
		if failed.Load() {
			break
		}
		// Go waits for a free slot; a failure that freed it starts nothing.
		group.Go(func() error {
			if failed.Load() {
				return nil
			}
			out[i] = r.inspectOne(ctx, at, container)
			if out[i].err != nil {
				failed.Store(true)
			}
			return nil
		})
	}
	_ = group.Wait() // each call returns nil and keeps its error in out
	return out
}

// inspectOne is one container's inspect, and its stats sample when it runs.
func (r *Registry) inspectOne(ctx context.Context, at portainerSite, container dockerContainer) containerInspect {
	doc, err := portainerDocker[dockerInspect](ctx, r, at.ConnectionRef, at.EnvironmentID, "/containers/"+container.ID+"/json", "container inspect")
	if err != nil || container.State != "running" {
		return containerInspect{doc: doc, err: err}
	}
	sample, err := portainerDocker[dockerStats](ctx, r, at.ConnectionRef, at.EnvironmentID, oneShotStats(container.ID), "container stats")
	return containerInspect{doc: doc, stats: &sample, err: err}
}

// runtimeRecord is how one container is run, built field by field so the
// inspect's environment is never copied out.
func runtimeRecord(at portainerSite, container dockerContainer, inspect dockerInspect) runtime.PortainerRuntimeRecord {
	config, host := inspect.Config, inspect.HostConfig
	securityOpt := []string{}
	for _, option := range nonEmpty(host.SecurityOpt) {
		if utf8.RuneCountInString(option) > securityOptMax {
			name, _, _ := strings.Cut(option, "=")
			option = name + "=(profile)"
		}
		securityOpt = append(securityOpt, option)
	}
	devices := []string{}
	for _, device := range host.Devices {
		devices = append(devices, device.PathOnHost)
	}
	mounts := []runtime.RuntimeMount{}
	for _, mount := range inspect.Mounts {
		mounts = append(mounts, runtime.RuntimeMount{Type: mount.Type, Source: mount.key(), Destination: mount.Destination, ReadOnly: mount.readOnly()})
	}
	bindings := []runtime.PortBinding{}
	for _, port := range slices.Sorted(maps.Keys(host.PortBindings)) {
		for _, bound := range host.PortBindings[port] {
			bindings = append(bindings, runtime.PortBinding{ContainerPort: port, HostIP: bound.HostIP, HostPort: bound.HostPort})
		}
	}
	exposed := []int{}
	for port := range config.ExposedPorts {
		number, _, _ := strings.Cut(port, "/")
		if n, err := strconv.Atoi(number); err == nil && n > 0 {
			exposed = append(exposed, n)
		}
	}
	slices.Sort(exposed)
	healthcheck := false
	if check := config.Healthcheck; check != nil {
		healthcheck = len(check.Test) > 0 && !slices.Equal(check.Test, []string{"NONE"})
	}
	health := ""
	if inspect.State.Health != nil {
		health = inspect.State.Health.Status
	}
	pids := int64(0)
	if host.PidsLimit != nil {
		pids = *host.PidsLimit
	}
	return runtime.PortainerRuntimeRecord{
		ConnectionRef: at.ConnectionRef, EnvironmentID: new(int(at.EnvironmentID)), Host: at.Host, HostAddress: at.HostAddress,
		Container:      container.name(),
		Stack:          config.Labels[composeProject],
		Service:        config.Labels[composeService],
		ImageID:        inspect.Image,
		User:           config.User,
		Privileged:     host.Privileged,
		ReadOnlyRootfs: host.ReadonlyRootfs,
		NetworkMode:    host.NetworkMode,
		PidMode:        host.PidMode,
		IpcMode:        host.IpcMode,
		CapAdd:         nonEmpty(host.CapAdd),
		CapDrop:        nonEmpty(host.CapDrop),
		SecurityOpt:    securityOpt,
		Devices:        devices,
		Mounts:         mounts,
		PortBindings:   bindings,
		ExposedPorts:   exposed,
		MemoryLimit:    int(host.Memory),
		CPULimit:       math.Round(float64(host.NanoCpus)/1e7) / 100,
		PidsLimit:      int(pids),
		RestartPolicy:  host.RestartPolicy.Name,
		Healthcheck:    healthcheck,
		Health:         health,
		RestartCount:   int(inspect.RestartCount),
		StartedAt:      inspect.State.StartedAt,
	}
}

// portainerRuntime is how each container is run, one inspect per container.
func (r *Registry) portainerRuntime(ctx context.Context, at portainerSite) ([]runtime.PortainerRuntimeRecord, error) {
	containers, err := r.siteContainers(ctx, at)
	if err != nil {
		return nil, err
	}
	identified := slices.DeleteFunc(containers, func(c dockerContainer) bool { return c.ID == "" })
	inspects := r.inspectContainers(ctx, at, identified)
	found := []runtime.PortainerRuntimeRecord{}
	for i, container := range identified {
		if err := inspects[i].err; err != nil {
			return found, err
		}
		record := runtimeRecord(at, container, inspects[i].doc)
		if sample := inspects[i].stats; sample != nil {
			withUsage(&record, *sample)
		}
		found = append(found, record)
	}
	return found, nil
}

func (r *Registry) portainerStacksReading(ctx context.Context, at portainerSite) ([]runtime.PortainerComposeProjectRecord, error) {
	containers, err := r.siteContainers(ctx, at)
	if err != nil {
		return nil, err
	}
	projects := map[string]*runtime.PortainerComposeProjectRecord{}
	for _, container := range containers {
		name := container.Labels[composeProject]
		if name == "" {
			continue
		}
		project := projects[name]
		if project == nil {
			files := []string{}
			for part := range strings.SplitSeq(container.Labels[composeConfigFiles], ",") {
				if part = strings.TrimSpace(part); part != "" {
					files = append(files, part)
				}
			}
			project = &runtime.PortainerComposeProjectRecord{ConnectionRef: at.ConnectionRef, EnvironmentID: new(int(at.EnvironmentID)), Host: at.Host, HostAddress: at.HostAddress, Name: name, Source: "compose", WorkingDir: container.Labels[composeWorkingDir], ConfigFiles: &files}
			projects[name] = project
		}
		project.Containers = append(project.Containers, container.name())
	}
	stacks, err := r.portainerStacksOn(ctx, at.ConnectionRef, at.EnvironmentID)
	if err != nil {
		return nil, err
	}
	for _, stack := range stacks {
		if stack.Name == "" {
			continue
		}
		project := projects[stack.Name]
		if project == nil {
			project = &runtime.PortainerComposeProjectRecord{ConnectionRef: at.ConnectionRef, EnvironmentID: new(int(at.EnvironmentID)), Host: at.Host, HostAddress: at.HostAddress, Name: stack.Name, WorkingDir: stack.ProjectPath}
			projects[stack.Name] = project
		}
		status, entry := portainerStackState[stack.Status], stack.EntryPoint
		project.Source, project.Status, project.EntryPoint = "portainer", &status, &entry
	}
	found := []runtime.PortainerComposeProjectRecord{}
	for _, name := range slices.Sorted(maps.Keys(projects)) {
		project := *projects[name]
		project.Containers = sortedCopy(project.Containers)
		found = append(found, project)
	}
	return found, nil
}
