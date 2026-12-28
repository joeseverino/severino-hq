package host

import (
	"cmp"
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

// Config is everything about one host that the repository does not hold. Its
// address is the one value a host needs. It lives at ConfigFile;
// deploy/host.example.json shows every field.
type Config struct {
	// Address is where HQ is reached, https and a name, by browsers, agents
	// and the identity provider alike. HQ answers no browser at any other, so a
	// host.json that names none is refused.
	Address string `json:"address,omitempty"`
	// Settings are HQ's own that this host chooses, by name.
	Settings Settings `json:"settings,omitempty"`
	// Vault is the 1Password vault HQ's secrets come from, read through
	// Connect; a host without Connect keeps its connections itself. EnvItem is
	// the item in it that holds what extensions read from the environment,
	// and any setting Settings does not name.
	Vault   string         `json:"vault,omitempty"`
	EnvItem string         `json:"env_item,omitempty"`
	Connect *ConnectConfig `json:"connect,omitempty"`
	// Runner is the Actions runner that deploys to this host, which systemd
	// names where this does not (Machine.runner).
	Runner RunnerConfig `json:"runner,omitzero"`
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
	// Origin is Config.Address, which ReadConfig puts here: a file that
	// says it here alone says the address by it. This goes once no host.json
	// says it here.
	Origin string `json:"origin,omitempty"`
	Issuer string `json:"issuer"`
	// SignIn is HQ's browser sign-in client, Manager its manager client.
	SignIn  string `json:"sign_in"`
	Manager string `json:"manager"`
}

// ConnectConfig is the local 1Password Connect server the renderer reads:
// HQ's own (ownConnect) where host.json names none of its fields.
type ConnectConfig struct {
	// Unit is the service that runs Connect, which the renderer is ordered
	// after: Connect unlocks on the first authenticated request.
	Unit string `json:"unit"`
	// URL is its loopback address.
	URL string `json:"url"`
	// Credential is the encrypted systemd credential holding the token.
	Credential string `json:"credential"`
}

// ownConnect is the Connect HQ's own units run, and the credential its reader
// token is kept under.
var ownConnect = ConnectConfig{Unit: "severino-hq-connect-api.service", URL: "http://127.0.0.1:880", Credential: "op_connect_token"}

// RunnerConfig is the Actions runner that deploys to this host.
type RunnerConfig struct {
	Unit string `json:"unit"`
	User string `json:"user"`
}

var (
	// A port or a path would not be a name that a request's Host, a cookie
	// and the identity provider all hold to.
	addressed  = regexp.MustCompile(`^https://[a-z0-9]([a-z0-9.-]*[a-z0-9])?$`)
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

// config is the host's configuration, which must be there.
func (m *Machine) config() (Config, error) {
	config, err := LoadConfig(m.HostConfig)
	if err == nil && config.Address == "" {
		err = fmt.Errorf("%s: %w", m.HostConfig, errNoAddress)
	}
	return config, err
}

// ReadConfig reads and checks the host's configuration. A field it does
// not know, a value systemd or sudo would read as something else, or a
// Connect that is not on loopback is refused.
func ReadConfig(data []byte) (Config, error) {
	var config Config
	if err := jsonv2.Unmarshal(data, &config, jsonv2.RejectUnknownMembers(true)); err != nil {
		return Config{}, fmt.Errorf("the host configuration is not readable: %w", err)
	}
	if err := checkAddress(&config); err != nil {
		return Config{}, err
	}
	if err := checkSettings(config.Settings); err != nil {
		return Config{}, err
	}
	if config.Connect != nil && *config.Connect == (ConnectConfig{}) {
		own := ownConnect
		config.Connect = &own
	}
	if err := checkConnect(config); err != nil {
		return Config{}, err
	}
	if err := checkRunner(config.Runner); err != nil {
		return Config{}, err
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

var errNoAddress = errors.New(`it names no address, and HQ answers a browser at no other: add "address": "https://hq.example.com", with HQ's own name`)

// checkAddress has the signer and the configuration say one address, whichever
// the file says it in, and refuses one that is not https and a name.
func checkAddress(config *Config) error {
	if signer := config.Signer; signer != nil {
		config.Address = cmp.Or(config.Address, signer.Origin)
		if signer.Origin = cmp.Or(signer.Origin, config.Address); signer.Origin != config.Address {
			return errors.New("signer.origin is not the address; remove it, since the signer signs for the address")
		}
	}
	if config.Address == "" {
		return errNoAddress
	}
	if !addressed.MatchString(config.Address) {
		return errors.New("address must be https:// and HQ's name, such as https://hq.example.com")
	}
	return nil
}

// checkConnect refuses a Connect that is not on loopback, a value its unit
// would read as something else, and a vault with no Connect to read it.
func checkConnect(config Config) error {
	if config.Connect == nil {
		if config.Vault != "" || config.EnvItem != "" {
			return errors.New("vault and env_item are read through connect, which is not set")
		}
		return nil
	}
	for name, value := range map[string]string{"vault": config.Vault, "env_item": cmp.Or(config.EnvItem, "none")} {
		if !plainValue.MatchString(value) {
			return fmt.Errorf("%s must be set, on one line, without quotes, backslashes, %% or $", name)
		}
	}
	if !unitNamed.MatchString(config.Connect.Unit) {
		return errors.New("connect.unit must be a service unit name")
	}
	if !credNamed.MatchString(config.Connect.Credential) {
		return errors.New("connect.credential must be a credential name")
	}
	address, err := url.Parse(config.Connect.URL)
	if err != nil || address.Scheme != "http" || address.Hostname() != "127.0.0.1" || address.Port() == "" ||
		address.Path != "" || address.User != nil || address.RawQuery != "" {
		return errors.New("connect.url must be http://127.0.0.1:PORT")
	}
	return nil
}

// checkRunner refuses a runner that is no service of an unprivileged account.
func checkRunner(runner RunnerConfig) error {
	switch {
	case runner == RunnerConfig{}:
		return nil
	case !unitNamed.MatchString(runner.Unit):
		return errors.New("runner.unit must be a service unit name")
	case !userNamed.MatchString(runner.User) || runner.User == "root":
		return errors.New("runner.user must be an unprivileged account name")
	}
	return nil
}

// checkSigner refuses an issuer that is not an https address without a
// trailing slash (as HQ's settings read it), and a client that is not one
// plain value.
func checkSigner(signer *SignerConfig) error {
	if signer == nil {
		return nil
	}
	issuer, err := url.Parse(signer.Issuer)
	if err != nil || issuer.Scheme != "https" || issuer.Host == "" || issuer.User != nil || issuer.RawQuery != "" ||
		issuer.Fragment != "" || issuer.String() != signer.Issuer || strings.HasSuffix(signer.Issuer, "/") {
		return errors.New("signer.issuer must be an https address with no trailing slash")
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
