package providers

import (
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"net"
	"net/netip"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"

	deployed "github.com/joeseverino/severino-hq/controller/host"
	"github.com/joeseverino/severino-hq/controller/host/unit"
	"github.com/joeseverino/severino-hq/controller/internal/clock"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// Portainer holds one credential and reaches every Docker host registered with
// it, so a machine becomes available to HQ by being an environment there.
// Answers decode into the wire types in portainer_types.go.

const (
	portainerNeeds     = "environment access"
	composeProject     = "com.docker.compose.project"
	composeWorkingDir  = "com.docker.compose.project.working_dir"
	composeConfigFiles = "com.docker.compose.project.config_files"
	composeService     = "com.docker.compose.service"
	imageSourceLabel   = "org.opencontainers.image.source"
	imageRevisionLabel = "org.opencontainers.image.revision"
	// The image it was built on, by name, and that image's digest.
	imageBaseNameLabel   = "org.opencontainers.image.base.name"
	imageBaseDigestLabel = "org.opencontainers.image.base.digest"
	// portainerReachable is the Status Portainer gives an environment it can reach.
	portainerReachable = 1
	// dockerIDLength is the short container id Docker itself prints.
	dockerIDLength = 12
)

var (
	portainerEnvironmentTypes = map[int]string{1: "docker", 2: "agent", 3: "azure", 4: "edge agent", 5: "kubernetes", 6: "kubernetes agent", 7: "kubernetes edge agent"}
	portainerEnvironmentState = map[int]string{1: "up", 2: "down"}
	portainerStackState       = map[int]string{1: "active", 2: "inactive"}
)

func itoa(n int64) string { return strconv.FormatInt(n, 10) }

// PortainerEnvironment is one environment from GET /endpoints, as HQ files it.
type PortainerEnvironment struct {
	ID            int64  `json:"id"`
	Name          string `json:"name"`
	Address       string `json:"address"`
	Local         bool   `json:"local"`
	Reachable     bool   `json:"reachable"`
	Type          string `json:"type"`
	Status        string `json:"status"`
	AgentVersion  string `json:"agent_version"`
	DockerVersion string `json:"docker_version"`
	SnapshotAt    string `json:"snapshot_at"`
}

func (r *Registry) admitPortainer() {
	act(r, runtime.ActionPortainerContainerRestart, r.portainerCycler("restart", "Restarted", "running"))
	act(r, runtime.ActionPortainerContainerStart, r.portainerCycler("start", "Started", "running"))
	act(r, runtime.ActionPortainerContainerStop, r.portainerCycler("stop", "Stopped", "exited"))
	read(r, runtime.ResourceKindPortainerContainer, r.portainerContainerRecords)
	read(r, runtime.ResourceKindPortainerEnvironment, r.portainerEnvironmentReading)
	read(r, runtime.ResourceKindPortainerNetwork, portainerEach(r, "network list", r.portainerNetworks))
	read(r, runtime.ResourceKindPortainerVolume, portainerEach(r, "volume list", r.portainerVolumes))
	read(r, runtime.ResourceKindPortainerImage, portainerEach(r, "image list", r.portainerImages))
	read(r, runtime.ResourceKindPortainerRuntime, portainerEach(r, "container inspect", r.portainerRuntime))
	read(r, runtime.ResourceKindPortainerComposeProject, portainerEach(r, "stack list", r.portainerStacksReading))
	r.probe(runtime.ConnectionProviderPortainer, r.portainerProbe)
}

// strangers is the listed containers that are none of hq-host's runs, this
// pass included: a run's label names a nonce registered in Env.Runs, and what
// makes that safe is deployed.RunLabel's to say. A run removes its containers
// before its nonce, and a list is read once a sweep, so a container whose
// nonce has gone since is listed again by its id: gone now, it was that run's;
// still there, it is reported as anyone's.
func (r *Registry) strangers(ctx context.Context, ref string, environment int64, listed []dockerContainer) []dockerContainer {
	found := []dockerContainer{}
	for _, container := range listed {
		if nonce := container.Labels[deployed.RunLabel]; r.Env.Runs != "" && deployed.RunNonce.MatchString(nonce) {
			if _, err := os.Stat(filepath.Join(r.Env.Runs, nonce)); err == nil || r.gone(ctx, ref, environment, container.ID) {
				continue
			}
		}
		found = append(found, container)
	}
	return found
}

// gone is whether Docker no longer lists the container id, asked afresh.
func (r *Registry) gone(ctx context.Context, ref string, environment int64, id string) bool {
	filters, err := json.Marshal(map[string][]string{"id": {id}})
	if err != nil {
		return false
	}
	path := "/endpoints/" + itoa(environment) + "/docker/containers/json?" + url.Values{"all": {"1"}, "filters": {string(filters)}}.Encode()
	still, err := portainerGet[[]dockerContainer](ctx, r, ref, path, "", "container lookup")
	return err == nil && len(still) == 0
}

// portainerAccess is where a Portainer connection's API is and the headers it takes.
func (r *Registry) portainerAccess(ref string) (string, map[string]string, error) {
	connection, err := r.Supplied.For(runtime.ConnectionProviderPortainer, ref)
	if err != nil {
		return "", nil, err
	}
	token, err := runtime.Need(connection.APIToken)
	if err != nil {
		return "", nil, err
	}
	base := strings.TrimSuffix(strings.TrimRight(token.URL, "/"), "/api") + "/api"
	return base, map[string]string{"X-API-Key": token.APIToken.Reveal()}, nil
}

// portainerCall is one request to Portainer's API at path.
func (r *Registry) portainerCall(ctx context.Context, ref, path, method string, payload any) (json.RawMessage, error) {
	base, headers, err := r.portainerAccess(ref)
	if err != nil {
		return nil, err
	}
	answer, err := r.HTTP.Request(ctx, base+path, method, headers, payload)
	if refused := refusedBy(err); refused != nil {
		err = refused.Of("Portainer", "the request", "", messageSaid(refused.Body))
	}
	return answer, err
}

// portainerGet GETs path and decodes it into T. A non-empty cache key shares
// what it decoded across the sweep, so no reader changes it.
func portainerGet[T any](ctx context.Context, r *Registry, ref, path, cacheKey, what string) (T, error) {
	load := func() (T, error) {
		raw, err := r.portainerCall(ctx, ref, path, "GET", nil)
		if err != nil {
			var zero T
			return zero, err
		}
		return decodeAnswer[T](raw, "Portainer "+what)
	}
	if cacheKey == "" {
		return load()
	}
	return cached(ctx, cacheKey, load)
}

// anAddress is a name resolved to the address it answers at, or the name when
// it does not resolve: an address is what every other source of a machine reports.
func (r *Registry) anAddress(ctx context.Context, host string) string {
	if host == "" || isIPAddress(host) {
		return host
	}
	resolve := r.Resolve
	if resolve == nil {
		resolve = lookupIPv4
	}
	if address, err := resolve(ctx, host); err == nil && address != "" {
		return address
	}
	return host
}

func lookupIPv4(ctx context.Context, host string) (string, error) {
	addresses, err := net.DefaultResolver.LookupIP(ctx, "ip4", host)
	if err != nil {
		return "", err
	}
	for _, address := range addresses {
		if v4 := address.To4(); v4 != nil {
			return v4.String(), nil
		}
	}
	return "", &net.DNSError{Err: "no IPv4 address", Name: host}
}

// isIPAddress is a bare or bracketed address, with or without a port.
func isIPAddress(value string) bool {
	host := strings.TrimSpace(value)
	if bracketed, ok := strings.CutPrefix(host, "["); ok {
		host, _, _ = strings.Cut(bracketed, "]")
	} else if strings.Count(host, ":") == 1 {
		host, _, _ = strings.Cut(host, ":")
	}
	_, err := netip.ParseAddr(host)
	return host != "" && err == nil
}

// urlHostname is the lowercased host of a URL, or "" for none.
func urlHostname(value string) string {
	parsed, err := url.Parse(value)
	if err != nil {
		return ""
	}
	return strings.ToLower(parsed.Hostname())
}

// portainerEnvironments is every environment, with the machine each one is.
// Portainer names its own local environment `local`; an agent carries the
// machine's address in its URL, and a unix socket is the machine Portainer runs on.
func (r *Registry) portainerEnvironments(ctx context.Context, ref string) ([]PortainerEnvironment, error) {
	listed, err := portainerGet[[]portainerEndpoint](ctx, r, ref, "/endpoints", "portainer-environments:"+ref, "environment list")
	if err != nil {
		return nil, err
	}
	base, _, err := r.portainerAccess(ref)
	if err != nil {
		return nil, err
	}
	portainerAt := r.anAddress(ctx, urlHostname(base))
	found := make([]PortainerEnvironment, 0, len(listed))
	for _, endpoint := range listed {
		address := ""
		if strings.Contains(endpoint.URL, "://") {
			address = urlHostname(endpoint.URL)
		}
		found = append(found, portainerEnvironment(endpoint, address, portainerAt))
	}
	return found, nil
}

func portainerEnvironment(endpoint portainerEndpoint, address, portainerAt string) PortainerEnvironment {
	var snapshot portainerSnapshot
	if n := len(endpoint.Snapshots); n > 0 {
		snapshot = endpoint.Snapshots[n-1]
	}
	typeName, ok := portainerEnvironmentTypes[endpoint.Type]
	if !ok {
		typeName = strconv.Itoa(endpoint.Type)
	}
	located := address
	if located == "" {
		located = portainerAt
	}
	environment := PortainerEnvironment{
		ID:            endpoint.ID,
		Name:          endpoint.Name,
		Address:       located,
		Local:         address == "",
		Reachable:     endpoint.Status == portainerReachable,
		Type:          typeName,
		Status:        portainerEnvironmentState[endpoint.Status],
		DockerVersion: snapshot.DockerVersion,
		SnapshotAt:    unixStamp(snapshot.Time),
	}
	if endpoint.Agent != nil {
		environment.AgentVersion = endpoint.Agent.Version
	}
	return environment
}

// unixStamp is a Unix time in seconds as RFC 3339 in UTC, "" for none.
func unixStamp(seconds int64) string {
	if seconds <= 0 {
		return ""
	}
	return time.Unix(seconds, 0).UTC().Format(time.RFC3339)
}

// machineName is the name HQ files an environment's machine under: a local
// socket is the machine the controller runs on.
func machineName(environment PortainerEnvironment, localHost string) string {
	if environment.Local && localHost != "" {
		return localHost
	}
	return environment.Name
}

// portainerEnvironmentFor is the environment that is a given machine: by
// address, by its own name, or for the local socket by the controller's machine.
func (r *Registry) portainerEnvironmentFor(ctx context.Context, host, ref string) (PortainerEnvironment, error) {
	environments, err := r.portainerEnvironments(ctx, ref)
	if err != nil {
		return PortainerEnvironment{}, err
	}
	for _, environment := range environments {
		if (environment.Address != "" && environment.Address == host) || environment.Name == host {
			return environment, nil
		}
	}
	if local := r.controllerID(); local != "" && local == host {
		for _, environment := range environments {
			if environment.Local {
				return environment, nil
			}
		}
	}
	return PortainerEnvironment{}, &ProviderError{Message: fmt.Sprintf("no Portainer environment is %q", host)}
}

func (r *Registry) portainerStackList(ctx context.Context, ref string) ([]portainerStack, error) {
	return portainerGet[[]portainerStack](ctx, r, ref, "/stacks", "portainer-stacks:"+ref, "stack list")
}

// portainerStacksOn is the stacks Portainer created in one environment.
func (r *Registry) portainerStacksOn(ctx context.Context, ref string, environment int64) ([]portainerStack, error) {
	stacks, err := r.portainerStackList(ctx, ref)
	if err != nil {
		return nil, err
	}
	found := []portainerStack{}
	for _, stack := range stacks {
		if stack.EndpointID == environment {
			found = append(found, stack)
		}
	}
	return found, nil
}

// portainerDocker is one Docker API GET through Portainer, shared across a sweep.
func portainerDocker[T any](ctx context.Context, r *Registry, ref string, environment int64, path, what string) (T, error) {
	id := itoa(environment)
	return portainerGet[T](ctx, r, ref, "/endpoints/"+id+"/docker"+path, "portainer-docker:"+ref+":"+id+":"+path, what)
}

func (r *Registry) portainerContainers(ctx context.Context, ref string, environment int64) ([]dockerContainer, error) {
	return portainerDocker[[]dockerContainer](ctx, r, ref, environment, "/containers/json?all=1", "container list")
}

// name is the container's first name without its leading slash.
func (c dockerContainer) name() string {
	if len(c.Names) == 0 {
		return ""
	}
	return strings.TrimLeft(c.Names[0], "/")
}

// named is whether any of the container's names is name.
func (c dockerContainer) named(name string) bool {
	return slices.ContainsFunc(c.Names, func(n string) bool { return strings.TrimLeft(n, "/") == name })
}

// published is every port a container answers on, the one that is
// unambiguous, and whether a loopback binding hides it from other machines.
func (c dockerContainer) published() ([]int, *int, bool) {
	seen := map[int]bool{}
	reachable := true
	for _, port := range c.Ports {
		if port.PublicPort == 0 {
			continue
		}
		seen[port.PublicPort] = true
		if port.IP == "127.0.0.1" || port.IP == "::1" {
			reachable = false
		}
	}
	listed := slices.AppendSeq([]int{}, maps.Keys(seen))
	slices.Sort(listed)
	var single *int
	if len(listed) == 1 {
		single = &listed[0]
	}
	return listed, single, reachable
}

func containerRecord(container dockerContainer, host, ref string, createdHere map[string]bool, hostAddress string) runtime.PortainerContainerRecord {
	ports, port, reachable := container.published()
	stack := container.Labels[composeProject]
	id := container.ID
	if len(id) > dockerIDLength {
		id = id[:dockerIDLength]
	}
	return runtime.PortainerContainerRecord{
		PortainerManaged: stack != "" && createdHere[stack],
		Name:             container.name(),
		ID:               id,
		Stack:            stack,
		WorkingDir:       container.Labels[composeWorkingDir],
		Image:            container.Image,
		Source:           container.Labels[imageSourceLabel],
		Revision:         container.Labels[imageRevisionLabel],
		Base:             baseImage(container.Labels),
		NetworkMode:      container.HostConfig.NetworkMode,
		State:            container.State,
		Status:           container.Status,
		Ports:            ports,
		Port:             port,
		Reachable:        reachable,
		Host:             host,
		HostAddress:      hostAddress,
		ConnectionRef:    ref,
		Unit:             said(supervisor(container)),
	}
}

var imageDigest = regexp.MustCompile(`^sha256:[0-9a-f]{64}$`)

// baseImage is the image labels say theirs was built on, pinned to its
// digest, or "" where they name no digest: a tag names another build later.
func baseImage(labels map[string]string) string {
	name, _, _ := strings.Cut(labels[imageBaseNameLabel], "@")
	digest := labels[imageBaseDigestLabel]
	if name == "" || !imageDigest.MatchString(digest) {
		return ""
	}
	return name + "@" + digest
}

// supervisor is the unit a container's label names, or "" when it names
// none a unit could be.
func supervisor(container dockerContainer) string {
	if name := container.Labels[unit.Label]; unit.Name.MatchString(name) {
		return name
	}
	return ""
}

// portainerContainerRecords is every container Portainer can see, on every
// machine it reaches. Containers, not stacks: Portainer lists only the stacks it
// created, and Docker will cycle any container.
func (r *Registry) portainerContainerRecords(ctx context.Context) ([]runtime.PortainerContainerRecord, error) {
	return eachConnection(ctx, r.Supplied.Refs(runtime.ConnectionProviderPortainer), func(ref string) ([]runtime.PortainerContainerRecord, error) {
		return r.containersThrough(ctx, ref)
	})
}

// containersThrough is every container one Portainer lists.
func (r *Registry) containersThrough(ctx context.Context, ref string) ([]runtime.PortainerContainerRecord, error) {
	local := r.controllerID()
	records := []runtime.PortainerContainerRecord{}
	environments, err := r.portainerEnvironments(ctx, ref)
	if err != nil {
		return nil, err
	}
	for _, environment := range environments {
		if !environment.Reachable {
			continue
		}
		host := machineName(environment, local)
		stacks, err := r.portainerStacksOn(ctx, ref, environment.ID)
		if err != nil {
			return nil, err
		}
		createdHere := map[string]bool{}
		for _, stack := range stacks {
			if stack.Name != "" {
				createdHere[stack.Name] = true
			}
		}
		containers, err := r.portainerContainers(ctx, ref, environment.ID)
		if err != nil {
			return nil, err
		}
		for _, container := range r.strangers(ctx, ref, environment.ID, containers) {
			records = append(records, containerRecord(container, host, ref, createdHere, environment.Address))
		}
	}
	return records, nil
}

// portainerContainer is a declared container as Docker lists it, looked up by
// name on each pass: a recreated container gets a new id, and its labels are
// read as they are now.
func (r *Registry) portainerContainer(ctx context.Context, spec runtime.PortainerContainerSpec) (dockerContainer, PortainerEnvironment, error) {
	environment, err := r.portainerEnvironmentFor(ctx, spec.Host, spec.ConnectionRef)
	if err != nil {
		return dockerContainer{}, PortainerEnvironment{}, err
	}
	containers, err := r.portainerContainers(ctx, spec.ConnectionRef, environment.ID)
	if err != nil {
		return dockerContainer{}, PortainerEnvironment{}, err
	}
	for _, container := range containers {
		if container.named(spec.Name) {
			return container, environment, nil
		}
	}
	return dockerContainer{}, PortainerEnvironment{}, &ProviderError{Message: fmt.Sprintf("no container named %q on %s", spec.Name, spec.Host)}
}

// UnitControl stops, starts or restarts a systemd unit on one machine through
// `hq-host unit`, which checks the unit against that machine as root.
type UnitControl interface {
	// Reaches is whether this run can act on units on the machine.
	Reaches(host string) bool
	Act(ctx context.Context, host, verb, unit string) error
}

// cycleUnit acts through the unit a container's label names: that unit
// starts the container again when Docker alone stops it, and brings what the
// container needs when it starts it. Where no unit can be reached, nothing is
// asked of Docker either.
func (r *Registry) cycleUnit(ctx context.Context, spec runtime.PortainerContainerSpec, verb, named string) error {
	if !unit.Name.MatchString(named) {
		return &ProviderError{Message: fmt.Sprintf("%s names %q in %s, which is not a unit HQ can act on", spec.Name, named, unit.Label)}
	}
	if r.Units == nil || !r.Units.Reaches(spec.Host) {
		return &ProviderError{Message: fmt.Sprintf("%s is run by %s, and HQ cannot act on units on %s yet", spec.Name, named, spec.Host)}
	}
	if err := r.Units.Act(ctx, spec.Host, verb, named); err != nil {
		return fmt.Errorf("%s %s: %w", verb, named, err)
	}
	return nil
}

// silence is err where Docker did not answer, over this connection or
// Portainer's own to it, which Portainer says as a 5xx; nil for any other.
func silence(err error) *ProviderError {
	failed, ok := errors.AsType[*ProviderError](err)
	if ok && (failed.HTTPStatus >= 500 || failed.Failure == runtime.FailureClassNetwork) {
		return failed
	}
	return nil
}

// settled is the containers as Docker lists them once verb was asked of one,
// asked for as long as its action's verification says while nothing answers:
// what was stopped or restarted may be what carries the answer.
func (r *Registry) settled(ctx context.Context, ref string, environment int64) ([]dockerContainer, error) {
	policy, _ := runtime.VerificationFrom(ctx)
	until := time.Now().Add(time.Duration(policy.TimeoutSeconds) * time.Second)
	containers, err := r.portainerContainers(ctx, ref, environment)
	for silence(err) != nil && time.Now().Before(until) && clock.Sleep(ctx, time.Duration(policy.IntervalSeconds)*time.Second) == nil {
		containers, err = r.portainerContainers(ctx, ref, environment)
	}
	return containers, err
}

// restarted is whether Docker started the container after asked, the one
// thing that tells a restart whose answer was lost from one never made.
func (r *Registry) restarted(ctx context.Context, ref string, environment int64, id string, asked time.Time) bool {
	found, err := portainerDocker[dockerInspect](ctx, r, ref, environment, "/containers/"+id+"/json", "container inspect")
	if err != nil {
		return false
	}
	started, err := time.Parse(time.RFC3339, found.State.StartedAt)
	return err == nil && started.After(asked)
}

// portainerCycler starts, stops or restarts one container and reports what it
// did. Docker answers 304 for a container already in the state asked for, and
// finishes a stop or a restart whose caller is gone (moby's daemon/stop.go and
// restart.go), so one whose answer was lost is judged by what is read after it.
func (r *Registry) portainerCycler(verb, done, want string) func(context.Context, runtime.PortainerContainerSpec, struct{}) (Result, error) {
	return func(ctx context.Context, spec runtime.PortainerContainerSpec, _ struct{}) (Result, error) {
		container, environment, err := r.portainerContainer(ctx, spec)
		if err != nil {
			return Result{}, err
		}
		asked, lost := r.Now(), error(nil)
		if named, supervised := container.Labels[unit.Label]; supervised {
			if err := r.cycleUnit(ctx, spec, verb, named); err != nil {
				return Result{}, err
			}
		} else {
			path := "/endpoints/" + itoa(environment.ID) + "/docker/containers/" + container.ID + "/" + verb
			if _, err := r.portainerCall(ctx, spec.ConnectionRef, path, "POST", struct{}{}); err != nil {
				lost = fmt.Errorf("%s %s: %w", verb, spec.Name, err)
				if silent := silence(err); silent == nil || silent.Unsent {
					return Result{}, lost
				}
			}
		}
		// Read back rather than trusting the call: a restart that exits two
		// seconds later reports success at the API.
		containers, err := r.settled(ctx, spec.ConnectionRef, environment.ID)
		if err != nil {
			// Docker is out of reach through what was just stopped, which only its being stopped explains.
			if stop, _ := runtime.AskedFrom(ctx, runtime.Pending_Input.AsStopInput); silence(err) != nil && verb == "stop" && stop != nil && stop.CarriesDocker {
				said := spec.Name + " is stopped."
				return result(true, runtime.PortainerContainerStatus{Host: spec.Host, Container: spec.Name, State: want, Containers: []runtime.PortainerContainerRecord{}}, done, said, said), nil
			}
			return Result{}, cmp.Or(lost, err)
		}
		observed := []runtime.PortainerContainerRecord{}
		for _, container := range containers {
			if container.named(spec.Name) {
				observed = append(observed, containerRecord(container, spec.Host, spec.ConnectionRef, nil, ""))
			}
		}
		state := ""
		if len(observed) > 0 {
			state = observed[0].State
		}
		if lost != nil && (state != want || verb == "restart" && !r.restarted(ctx, spec.ConnectionRef, environment.ID, observed[0].ID, asked)) {
			return Result{}, lost
		}
		shown := state
		if shown == "" {
			shown = "in an unknown state"
		}
		said := spec.Name + " is " + shown + "."
		status := runtime.PortainerContainerStatus{Host: spec.Host, Container: spec.Name, State: state, Containers: observed}
		if state != want {
			return degraded(true, status, done, said), nil
		}
		return result(true, status, done, said, said), nil
	}
}

func (r *Registry) portainerProbe(ctx context.Context, ref string) (ProbeResult, error) {
	environments, err := r.portainerEnvironments(ctx, ref)
	if err != nil {
		return ProbeResult{}, err
	}
	local := r.controllerID()
	reaches := []string{}
	for _, environment := range environments {
		if environment.Reachable {
			reaches = append(reaches, machineName(environment, local))
		}
	}
	slices.Sort(reaches)
	return ProbeResult{Detail: fmt.Sprintf("%d of %s reachable.", len(reaches), counted(len(environments), "environment", "environments")), Reaches: reaches}, nil
}
