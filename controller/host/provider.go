package host

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"slices"
	"strings"
	"time"

	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
)

// Single sign-on closes HQ's password form (hq/config/settings.py), so a
// provider the web cannot reach would lock everybody out. The web's own image
// is asked whether it can (provider_asked.py): the running web by a check, and
// one started beside it before settings that would close the form are written.
const (
	ssoEnv          = "SEVERINO_OIDC_ENABLED"
	issuerEnv       = "SEVERINO_OIDC_ISSUER"
	passwordFormEnv = "SEVERINO_PASSWORD_LOGIN_ENABLED"
)

// on is whether name is set to what HQ reads as true (env_bool).
func (s Settings) on(name string) bool {
	return slices.Contains([]string{"1", "true", "yes", "on"}, strings.ToLower(strings.TrimSpace(s[name])))
}

// only is whether signing in is through the provider alone.
func (s Settings) only() bool { return s.on(ssoEnv) && !s.on(passwordFormEnv) }

// told is settings with what the host's 1Password item, where it names one,
// gives HQ beside them, as appEnv was last rendered. What is not readable here
// leaves settings alone, with the error.
func (s Settings) told(config Config, appEnv string) (Settings, error) {
	if config.EnvItem == "" {
		return s, nil
	}
	held, err := renderedEnv(appEnv)
	if err != nil {
		return s, err
	}
	maps.Copy(held, s)
	return held, nil
}

// asksProvider is the program in HQ's image that asks the provider at issuer.
func asksProvider(issuer string) []string {
	return []string{"python", "-m", "hq.platform.core.provider_asked", issuer}
}

// providerFault is what said, that program's answer, finds wrong, with what to
// do, which ends in then; "" where nothing is.
func providerFault(said []byte, then string) (string, error) {
	var answer struct {
		Failed    string `json:"failed"`
		Untrusted bool   `json:"untrusted"`
	}
	if err := json.Unmarshal(said, &answer); err != nil {
		return "", errors.New("HQ did not say whether it reaches Pocket ID")
	}
	if answer.Untrusted {
		answer.Failed += "; put its authority's certificate in /usr/local/share/ca-certificates as a .crt file, then 'sudo update-ca-certificates' and " + then
	}
	return answer.Failed, nil
}

// signsIn refuses config where it would close the password form on a provider
// that nobody could sign in through, before anything is written. A host that
// signs in through that provider alone already is not asked, so one that is
// away stops no other change.
func (d *Deployer) signsIn(ctx context.Context, config Config) error {
	next, err := config.Settings.told(config, d.AppEnv)
	if err != nil {
		return err
	}
	if !next.only() {
		return nil
	}
	if d.started(ctx) {
		runs, _ := LoadConfig(d.HostConfig)
		if web, err := startedOn(ctx, d.Command); err == nil {
			runs.Settings = web.settings
		}
		if now, err := runs.Settings.told(runs, d.AppEnv); err == nil && now.only() && now[issuerEnv] == next[issuerEnv] {
			return nil
		}
	}
	image, err := d.recorded()
	if err != nil {
		return err
	}
	own := d.beginRun()
	defer own.end()
	// As the web runs: its image, account, network and roots, and none of its
	// data or secrets.
	box := container{name: fresh("provider"), image: image, label: own.label(), imageUser: true, hostNetwork: true, limits: stepLimits, args: asksProvider(next[issuerEnv])}
	box.trust(d.Roots)
	ctx, cancel := context.WithTimeout(ctx, time.Minute)
	defer cancel()
	var said, failed bytes.Buffer
	if err := d.launch(ctx, box, &said, &failed); err != nil {
		return fmt.Errorf("not installed: HQ could not ask Pocket ID whether it answers: %w: %s", err, bytes.TrimSpace(failed.Bytes()))
	}
	fault, err := providerFault(said.Bytes(), "this again")
	if err == nil && fault != "" {
		err = errors.New(fault)
	}
	if err != nil {
		return fmt.Errorf("not installed, since HQ would close its password sign-in and nobody could sign in through Pocket ID: %w", err)
	}
	return nil
}

// provider: where signing in is through Pocket ID, the running web reaches it.
func (c *Checker) provider(ctx context.Context, told Settings) {
	if !told.on(ssoEnv) {
		return
	}
	said, err := c.Command(ctx, "docker", append([]string{"exec", hostcore.Container}, asksProvider(told[issuerEnv])...)...).Output()
	if err != nil {
		c.skip("the running web cannot be asked whether it reaches Pocket ID")
		return
	}
	switch fault, err := providerFault(said, "'sudo systemctl restart "+hostcore.WebUnit+"'"); {
	case err != nil:
		c.bad("%v", err)
	case fault != "":
		c.bad("nobody can sign in through Pocket ID: %s", fault)
	default:
		c.ok("HQ reaches Pocket ID at %s, and trusts its certificate", told[issuerEnv])
	}
}
