package host

import (
	_ "embed"
	"encoding/json"
	"fmt"
	"maps"
	"slices"
	"strings"
)

// installerNames is each of HQ's settings an installer chooses, which
// docs/Deployment.md's table is held to (test_settings_env.py). No secret is
// among them: HQ makes its own, and a connection's go through hq-host connect.
//
//go:embed settings.json
var installerNames []byte

var installers = func() (names []string) {
	if err := json.Unmarshal(installerNames, &names); err != nil {
		panic("settings.json: " + err.Error())
	}
	return names
}()

const (
	// controllerIDEnv is the one installer's setting the controller reads too
	// (control_plane.providers.controller_id): both file a sweep under it.
	controllerIDEnv = "HQ_CONTROLLER_ID"
	// timeZoneEnv is the time zone HQ shows dates in.
	timeZoneEnv = "DJANGO_TIME_ZONE"
)

// Settings are HQ's own that this host chooses, by the variable HQ reads each
// from, in its web container's environment.
type Settings map[string]string

// names is each setting named, in order.
func (s Settings) names() []string { return slices.Sorted(maps.Keys(s)) }

// checkSettings refuses a name no installer sets, a secret's among them, and a
// value the environment would not hold as it was written, or a network
// that could let the internet in.
func checkSettings(settings Settings) error {
	for _, name := range settings.names() {
		if !slices.Contains(installers, name) {
			return fmt.Errorf("settings.%s is not one host.json takes: docs/Deployment.md lists each an installer sets, and a secret is never one", name)
		}
		if value := settings[name]; value == "" || strings.ContainsAny(value, "\x00\r\n") {
			return fmt.Errorf("settings.%s must be a value on one line; leave it out for HQ's default", name)
		}
		if name == networksEnv || name == agentNetworksEnv {
			if _, err := networks(settings[name]); err != nil {
				return fmt.Errorf("settings.%s: %w", name, err)
			}
		}
	}
	return nil
}
