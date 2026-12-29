package providers

import (
	"errors"
	"fmt"
	"path"
	"slices"
	"strconv"
	"strings"

	"github.com/compose-spec/compose-go/v2/types"

	"github.com/joeseverino/severino-hq/controller/api"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// What an edit of a Compose service may write, whatever HQ's web process
// asks. HQ declares each key it sets as the one text it may be written in, and
// the keys it removes (hq/domains/control_plane/compose_keys.py), and the
// contract carries both. Where a value could still hand the container more of
// its machine, it is held here to what the service's own file already gives.

var composeWritten = api.MustAdmit("GitHubProposalSpec", "properties", "set")

// composeProposed refuses an edit in any text but those HQ writes.
func composeProposed(set string, remove []runtime.GitHubProposalSpecRemove) error {
	for _, key := range remove {
		if !key.Valid() {
			return errors.New("HQ never removes the key " + string(key))
		}
	}
	if !composeWritten(set) {
		return errors.New("the edit sets what HQ never proposes")
	}
	return nil
}

// composePowers refuses an edit that gives service a power its file does not:
// a capability, a security option, a port, a user or an image that is not its
// own, or the loss of a namespace that is not the machine's.
func composePowers(service, wanted map[string]any, remove []runtime.GitHubProposalSpecRemove) error {
	for _, key := range []runtime.GitHubProposalSpecRemove{runtime.NetworkMode, runtime.Pid} {
		if held, ok := service[string(key)]; ok && held != "host" && slices.Contains(remove, key) {
			return errors.New("HQ removes " + string(key) + " only where it is the machine's")
		}
	}
	held := composeWords(service["cap_add"])
	for _, capability := range composeWords(wanted["cap_add"]) {
		if capability != "NET_BIND_SERVICE" && !slices.Contains(held, capability) && !slices.Contains(held, strings.TrimPrefix(capability, "CAP_")) {
			return errors.New("the service does not hold the capability " + capability)
		}
	}
	if options, ok := wanted["security_opt"]; ok {
		if err := securityOptions(composeWords(service["security_opt"]), composeWords(options)); err != nil {
			return err
		}
	}
	if _, ok := wanted["user"]; ok {
		if own, ok := service["user"]; ok && own != nil {
			if user, _, _ := strings.Cut(fmt.Sprint(own), ":"); user != "0" && user != "root" {
				return errors.New("the service runs as a user of its own")
			}
		}
	}
	if err := publishedPorts(service, wanted["ports"]); err != nil {
		return err
	}
	if image, ok := wanted["image"].(string); ok {
		own, _ := service["image"].(string)
		own, _, _ = strings.Cut(own, "@")
		flavor, ok := strings.CutPrefix(composeImage(image), composeImage(own))
		if !ok || !strings.HasPrefix(flavor, "-") || !strings.Contains(path.Base(own), ":") {
			return errors.New("the image is not a flavor of the release the service runs")
		}
	}
	return nil
}

// publishedPorts refuses a port the service does not publish at that address or
// at every one. One on its machine's own network already answers there on each
// port it listens on, so it may publish any on the machine's loopback.
func publishedPorts(service map[string]any, wanted any) error {
	held := []types.ServicePortConfig{}
	ports, _ := service["ports"].([]any)
	for _, port := range ports {
		// One HQ cannot read is one it cannot say the service publishes.
		read, _ := composePort(port)
		held = append(held, read...)
	}
	for _, port := range composeWords(wanted) {
		read, err := composePort(port)
		if err != nil {
			return err
		}
		for _, each := range read {
			own := each.HostIP == "127.0.0.1" && service["network_mode"] == "host"
			if !own && !slices.ContainsFunc(held, func(at types.ServicePortConfig) bool {
				anywhere := slices.Contains([]string{"", "0.0.0.0", "::"}, at.HostIP)
				return at.Target == each.Target && at.Published == each.Published && at.Protocol == each.Protocol && (anywhere || at.HostIP == each.HostIP)
			}) {
				return errors.New("the service does not publish " + port)
			}
		}
	}
	return nil
}

// composePort is what one entry of a service's ports publishes.
func composePort(entry any) ([]types.ServicePortConfig, error) {
	long, ok := entry.(map[string]any)
	if !ok {
		return types.ParsePortConfig(fmt.Sprint(entry))
	}
	target, err := strconv.ParseUint(fmt.Sprint(long["target"]), 10, 16)
	if err != nil {
		return nil, err
	}
	port := types.ServicePortConfig{Target: uint32(target), Published: fmt.Sprint(long["published"]), Protocol: "tcp"}
	port.HostIP, _ = long["host_ip"].(string)
	if protocol, ok := long["protocol"].(string); ok {
		port.Protocol = protocol
	}
	return []types.ServicePortConfig{port}, nil
}

// securityOptions refuses a security option the service does not hold, but for
// no-new-privileges, and the loss of one that confines it, which
// label=disable does not.
func securityOptions(held, options []string) error {
	const kept = "no-new-privileges:true"
	for _, option := range options {
		if option != kept && !slices.Contains(held, option) {
			return errors.New("the service does not hold the security option " + option)
		}
	}
	for _, option := range held {
		replaced := strings.HasPrefix(option, "no-new-privileges") && slices.Contains(options, kept)
		if !replaced && !strings.HasSuffix(option, "unconfined") && option != "label=disable" && !slices.Contains(options, option) {
			return errors.New("the edit drops the security option " + option)
		}
	}
	return nil
}

// composeImage is an image as HQ names it, with no Docker Hub host.
func composeImage(name string) string {
	return strings.TrimPrefix(strings.TrimPrefix(name, "docker.io/"), "library/")
}
