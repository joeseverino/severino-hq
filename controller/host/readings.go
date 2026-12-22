package host

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"
)

// Reported is every unit of the shipped set systemd can be asked about by
// name: each shipped unit that is not a template, and each instance of a
// shipped template that a shipped file starts (a timer's or path's Unit=) or
// wants (a drop-in's Wants=). A template has no state of its own; its
// instances do.
func Reported(dir string, shipped []string) ([]string, error) {
	named, err := instancesNamed(dir, shipped, "Unit", "Wants")
	if err != nil {
		return nil, err
	}
	for _, name := range shipped {
		if !strings.Contains(name, "/") && !strings.Contains(name, "@.") {
			named = append(named, name)
		}
	}
	slices.Sort(named)
	return slices.Compact(named), nil
}

// instancesNamed is each instance of a shipped template that a shipped file names
// under one of keys, sorted: an instance has no file of its own, so it
// stands only where a unit names it.
func instancesNamed(dir string, shipped []string, keys ...string) ([]string, error) {
	var named []string
	for _, name := range shipped {
		data, err := os.ReadFile(filepath.Join(dir, name))
		if err != nil {
			return nil, err
		}
		for line := range strings.Lines(string(data)) {
			key, value, ok := strings.Cut(strings.TrimSpace(line), "=")
			if !ok || !slices.Contains(keys, key) {
				continue
			}
			for started := range strings.FieldsSeq(value) {
				if instance(started) && slices.Contains(shipped, template(started)) {
					named = append(named, started)
				}
			}
		}
	}
	slices.Sort(named)
	return slices.Compact(named), nil
}

var unitName = regexp.MustCompile(`^[A-Za-z0-9:_.@-]+$`)

// instance is a unit name made of unit-name characters that starts an
// instance of a template: a@b.service, never a@.service or @b.service.
func instance(name string) bool {
	return unitName.MatchString(name) && strings.Contains(name, "@") &&
		!strings.Contains(name, "@.") && !strings.HasPrefix(name, "@")
}

// template is the template an instance starts, or "" for an instance with no
// unit type, which no template can start.
func template(instance string) string {
	name, argument, _ := strings.Cut(instance, "@")
	_, unitType, found := strings.CutLast(argument, ".")
	if !found {
		return ""
	}
	return name + "@." + unitType
}

// UnitState asks systemd for UnitProperties of each unit, in UTC with
// instants in seconds, and returns its answer.
func (m *Machine) UnitState(ctx context.Context, units []string) ([]byte, error) {
	if len(units) == 0 {
		return nil, errors.New("no units to ask about")
	}
	return m.show(ctx, UnitProperties, units...)
}

// Foreign is the state of each service outside the reported set that
// systemd has restarted on its own or holds as failed, as UnitState answers
// it, or nothing when no such service is loaded. A unit HQ does not ship can
// loop for days, or a oneshot stay failed, with nothing else watching it.
func (m *Machine) Foreign(ctx context.Context, reported []string) ([]byte, error) {
	// A glob matches only the units systemd holds in memory, so the services
	// that are loaded (systemctl(1), Parameter Syntax).
	shown, err := m.show(ctx, []string{"Id", "NRestarts", "ActiveState"}, "*.service")
	if err != nil {
		return nil, err
	}
	troubled := Troubled(shown, reported)
	if len(troubled) == 0 {
		return []byte{}, nil
	}
	return m.UnitState(ctx, troubled)
}

// Troubled is each unit `systemctl show --property=Id,NRestarts,ActiveState`
// printed, outside the reported set, that systemd restarted on its own or
// holds as failed, of those IsUnit admits. NRestarts counts systemd's own restarts since the unit was
// last started deliberately, which a start or `systemctl reset-failed` sets
// back to zero; a oneshot that failed was never restarted, so only its state
// says so.
func Troubled(shown []byte, reported []string) []string {
	troubled := []string{}
	for block := range strings.SplitSeq(string(shown), "\n\n") {
		var id string
		var count int
		var failed bool
		for line := range strings.Lines(block) {
			property, value, _ := strings.Cut(strings.TrimSpace(line), "=")
			switch property {
			case "Id":
				id = value
			case "NRestarts":
				count, _ = strconv.Atoi(value)
			case "ActiveState":
				failed = value == "failed"
			}
		}
		if IsUnit(id) && (count > 0 || failed) && !slices.Contains(reported, id) && !slices.Contains(troubled, id) {
			troubled = append(troubled, id)
		}
	}
	slices.Sort(troubled)
	return troubled
}

// show is `systemctl show` of properties of units, in UTC with instants in
// seconds.
func (m *Machine) show(ctx context.Context, properties []string, units ...string) ([]byte, error) {
	args := append([]string{"show", "--timestamp=unix", "--property=" + strings.Join(properties, ","), "--"}, units...)
	command := m.Command(ctx, "systemctl", args...)
	command.Env = append(command.Env, "TZ=UTC")
	return command.Output()
}

// tailnetLimit is far more than one local API answer of any tailnet, and
// errTailnetLimit one past it, which is refused whole: cut, it would read as
// a damaged one.
const tailnetLimit = 16 << 20

var errTailnetLimit = errors.New("tailscaled's answer is larger than one can be")

// Tailnet asks the tailscale daemon this machine is a peer of for one local
// API path. The socket is read and write, so the controller is handed what
// it answered and never the socket.
func Tailnet(ctx context.Context, socket, path string) ([]byte, error) {
	client := &http.Client{
		Timeout: 10 * time.Second,
		Transport: &http.Transport{DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			return (&net.Dialer{}).DialContext(ctx, "unix", socket)
		}},
	}
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, "http://local-tailscaled.sock"+path, http.NoBody)
	if err != nil {
		return nil, err
	}
	response, err := client.Do(request)
	if err != nil {
		return nil, err
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("tailscaled answered %d", response.StatusCode)
	}
	data, err := io.ReadAll(io.LimitReader(response.Body, tailnetLimit+1))
	if err == nil && len(data) > tailnetLimit {
		return nil, fmt.Errorf("%s: %w", path, errTailnetLimit)
	}
	return data, err
}

// Firewall is whether the firewall requires HQ's port to arrive on the
// tailnet interface, distilled from the input chain: one boolean and the
// rule behind it, where the ruleset is a map of every way into the machine.
type Firewall struct {
	Record                  string `json:"record"`
	Interface               string `json:"interface"`
	AcceptRequiresInterface bool   `json:"accept_requires_interface"`
	ForeignInterfaceDropped bool   `json:"foreign_interface_dropped"`
	ReadAt                  string `json:"read_at"`
}

var (
	acceptsOnTailnet = regexp.MustCompile(`(?s)iifname "tailscale0".*dport.*accept`)
	dropsElsewhere   = regexp.MustCompile(`(?s)iifname != "tailscale0".*drop`)
)

// ReadFirewall distils the `nft list chain inet host_filter input` output.
func ReadFirewall(chain []byte, now time.Time) ([]byte, error) {
	return json.Marshal(Firewall{
		Record:                  "interface-binding",
		Interface:               "tailscale0",
		AcceptRequiresInterface: acceptsOnTailnet.Match(chain),
		ForeignInterfaceDropped: dropsElsewhere.Match(chain),
		ReadAt:                  now.UTC().Format(time.RFC3339),
	})
}
