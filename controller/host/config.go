package host

import (
	jsonv2 "encoding/json/v2"
	"errors"
	"fmt"
	"io/fs"
	"net/netip"
	"net/url"
	"os"
	"regexp"
	"strings"
)

// Config is everything about one host that the repository does not hold:
// which vault and items HQ's secrets come from, how the renderer reaches the
// Connect server on this machine, and which runner deploys. It lives at
// ConfigFile; deploy/host.example.json shows its shape.
type Config struct {
	Vault   string        `json:"vault"`
	EnvItem string        `json:"env_item"`
	Connect ConnectConfig `json:"connect"`
	Runner  RunnerConfig  `json:"runner"`
	// Grants are the GitHub App tokens the controller keeps on this host
	// beside HQ's own (Grant).
	Grants []Grant `json:"grants,omitempty"`
	// Automation is where the automation worker's procedures come from;
	// a host without it runs no worker.
	Automation *AutomationConfig `json:"automation,omitempty"`
	// Signer is set on a host whose TPM holds HQ's client keys for Pocket
	// ID (package sign); a host without it keeps the sign-in key in HQ's
	// own state.
	Signer *SignerConfig `json:"signer,omitempty"`
	// LocalEvents is where this host's events Worker answers the senders
	// beside HQ; a host without it answers on loopback alone.
	LocalEvents *LocalEventsConfig `json:"local_events,omitempty"`
}

// LocalEventsConfig is the address the senders beside HQ reach its events
// Worker on: an IP address of this host's and a port, such as the gateway of
// the Docker network its senders' containers are on.
type LocalEventsConfig struct {
	Senders string `json:"senders"`
}

// localSenders is the address a host that names none answers its senders
// on: loopback, which only a sender in the host's own network reaches.
const localSenders = "127.0.0.1:8788"

// Address is the address the senders reach the Worker on.
func (l *LocalEventsConfig) Address() string {
	if l == nil {
		return localSenders
	}
	return l.Senders
}

// checkLocalEvents refuses an address that is not an IP literal and a port,
// which the socket unit would otherwise resolve or read as something else.
func checkLocalEvents(local *LocalEventsConfig) error {
	if local == nil {
		return nil
	}
	if address, err := netip.ParseAddrPort(local.Senders); err != nil || address.Port() == 0 || address.String() != local.Senders {
		return errors.New("local_events.senders must be an IP address and a port, such as 192.0.2.1:8788")
	}
	return nil
}

// SignerConfig is what every assertion the TPM's keys sign names, so no
// caller chooses any of it: HQ's address as issuer, Pocket ID's issuer as
// audience, and each key's client as subject.
type SignerConfig struct {
	Origin string `json:"origin"`
	Issuer string `json:"issuer"`
	// SignIn is HQ's browser sign-in client, Manager its manager client.
	SignIn  string `json:"sign_in"`
	Manager string `json:"manager"`
}

// ConnectConfig is the local 1Password Connect server the renderer reads.
type ConnectConfig struct {
	// Unit is the service that runs Connect, which the renderer is ordered
	// after: Connect unlocks on the first authenticated request.
	Unit string `json:"unit"`
	// URL is its loopback address.
	URL string `json:"url"`
	// Credential is the encrypted systemd credential holding the token.
	Credential string `json:"credential"`
}

// RunnerConfig is the Actions runner that deploys to this host.
type RunnerConfig struct {
	Unit string `json:"unit"`
	User string `json:"user"`
}

var (
	unitNamed  = regexp.MustCompile(`^[A-Za-z0-9:_.@-]+\.service$`)
	userNamed  = regexp.MustCompile(`^[a-z_][a-z0-9_-]{0,31}$`)
	credNamed  = regexp.MustCompile(`^[A-Za-z0-9_.-]+$`)
	plainValue = regexp.MustCompile(`^[^"\\\n\r%$]+$`)
)

// ConfigFile is where the host's configuration lives.
const ConfigFile = "/etc/severino-hq/host.json"

// LoadConfig is the configuration at path, or none when there is no file.
// A file there that does not read is an error, so what a host chose (its
// signer among it) is never taken for an absent choice.
func LoadConfig(path string) (Config, error) {
	data, err := os.ReadFile(path)
	if errors.Is(err, fs.ErrNotExist) {
		return Config{}, nil
	}
	if err != nil {
		return Config{}, err
	}
	config, err := ReadConfig(data)
	if err != nil {
		return Config{}, fmt.Errorf("%s: %w", path, err)
	}
	return config, nil
}

// ReadConfig reads and checks the host's configuration. A field it does
// not know, a value systemd or sudo would read as something else, or a
// Connect that is not on loopback is refused.
func ReadConfig(data []byte) (Config, error) {
	var config Config
	if err := jsonv2.Unmarshal(data, &config, jsonv2.RejectUnknownMembers(true)); err != nil {
		return Config{}, fmt.Errorf("the host configuration is not readable: %w", err)
	}
	for name, value := range map[string]string{"vault": config.Vault, "env_item": config.EnvItem} {
		if !plainValue.MatchString(value) {
			return Config{}, fmt.Errorf("%s must be set, on one line, without quotes, backslashes, %% or $", name)
		}
	}
	if !unitNamed.MatchString(config.Connect.Unit) || !unitNamed.MatchString(config.Runner.Unit) {
		return Config{}, errors.New("connect.unit and runner.unit must be service unit names")
	}
	if !credNamed.MatchString(config.Connect.Credential) {
		return Config{}, errors.New("connect.credential must be a credential name")
	}
	if !userNamed.MatchString(config.Runner.User) || config.Runner.User == "root" {
		return Config{}, errors.New("runner.user must be an unprivileged account name")
	}
	address, err := url.Parse(config.Connect.URL)
	if err != nil || address.Scheme != "http" || address.Hostname() != "127.0.0.1" || address.Port() == "" ||
		address.Path != "" || address.User != nil || address.RawQuery != "" {
		return Config{}, errors.New("connect.url must be http://127.0.0.1:PORT")
	}
	if err := checkGrants(config.Grants); err != nil {
		return Config{}, err
	}
	if err := checkAutomation(config.Automation, config.Grants); err != nil {
		return Config{}, err
	}
	if err := checkSigner(config.Signer); err != nil {
		return Config{}, err
	}
	if err := checkLocalEvents(config.LocalEvents); err != nil {
		return Config{}, err
	}
	return config, nil
}

// checkSigner refuses an origin that is not an https address alone, an
// issuer that is not an https address without a trailing slash (as HQ's
// settings read it), and a client that is not one plain value.
func checkSigner(signer *SignerConfig) error {
	if signer == nil {
		return nil
	}
	for name, value := range map[string]string{"signer.origin": signer.Origin, "signer.issuer": signer.Issuer} {
		address, err := url.Parse(value)
		if err != nil || address.Scheme != "https" || address.Host == "" || address.User != nil || address.RawQuery != "" ||
			address.Fragment != "" || address.String() != value || strings.HasSuffix(value, "/") ||
			(name == "signer.origin" && address.Path != "") {
			return fmt.Errorf("%s must be an https address with no trailing slash", name)
		}
	}
	for name, value := range map[string]string{"signer.sign_in": signer.SignIn, "signer.manager": signer.Manager} {
		if !plainValue.MatchString(value) {
			return fmt.Errorf("%s must be set, on one line, without quotes, backslashes, %% or $", name)
		}
	}
	if signer.SignIn == signer.Manager {
		return errors.New("signer.sign_in and signer.manager must be two clients: the web would sign as the manager")
	}
	return nil
}
