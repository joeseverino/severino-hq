// Command hq-secrets is the root renderer: one run reads the host's
// connections, from its 1Password vault through the Connect server on this
// machine or from the files systemd decrypted for it, and installs the
// application environment, the controller's connections document, and the
// SSH identities and signing keys. systemd runs it at boot and hourly
// (deploy/systemd/severino-hq-secrets.service). It holds no provider code.
package main

import (
	"context"
	"io"
	"log/slog"
	"os"
	"os/signal"
	"path/filepath"
	"strings"
	"syscall"
	"time"

	"github.com/joeseverino/severino-hq/controller/api"
	"github.com/joeseverino/severino-hq/controller/internal/clock"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"github.com/joeseverino/severino-hq/controller/internal/mask"
	"github.com/joeseverino/severino-hq/controller/secrets"
	"github.com/joeseverino/severino-hq/controller/secrets/install"
	"github.com/joeseverino/severino-hq/controller/secrets/project"
)

// exitCodes gives each failure class its own status, so a unit's result says
// which kind of failure it was without anyone reading a message.
var exitCodes = map[secrets.Failure]int{
	secrets.RenderFailureInternal: 1, secrets.RenderFailureConfig: 2, secrets.RenderFailureHost: 3,
	secrets.RenderFailureBusy: 4, secrets.RenderFailureConnectUnavailable: 5, secrets.RenderFailureConnectDenied: 6,
	secrets.RenderFailureConnectResponse: 7, secrets.RenderFailureContent: 8, secrets.RenderFailureWebUnhealthy: 9,
}

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM, syscall.SIGHUP)
	code := run(ctx, os.Args[1:], os.Getenv, os.Geteuid(), install.UnprivilegedPortStart, os.Stderr)
	stop()
	os.Exit(code)
}

// fullEvery is the longest an unchanged vault goes without a full read, as
// HQ's registry declares it beside the findings that judge it.
var fullEvery = time.Duration(api.MustLimit("RenderFullReadSeconds", "default")) * time.Second

// configure reads the unit's environment. Nothing here is a secret: the token
// arrives as a credential file, never as a variable.
func configure(args []string, getenv func(string) string) (secrets.Config, error) {
	if len(args) != 0 {
		return secrets.Config{}, secrets.RefuseConfig("usage: hq-secrets [" + hostcore.DryRun + "]")
	}
	// A token in the environment is a token in /proc and in every child.
	for _, name := range []string{"OP_CONNECT_TOKEN", "OP_SERVICE_ACCOUNT_TOKEN"} {
		if getenv(name) != "" {
			return secrets.Config{}, secrets.RefuseConfig("Remove " + name + " from the environment; the token is read from the unit's credentials.")
		}
	}
	// The registry stands beside this program, in the root-owned tree.
	executable, _ := os.Executable()
	return secrets.Config{
		Vault:             getenv("SEVERINO_SECRETS_VAULT"),
		EnvItem:           getenv("SEVERINO_ENV_ITEM"),
		HostSettings:      strings.Fields(getenv("SEVERINO_HOST_SETTINGS")),
		Endpoint:          getenv("OP_CONNECT_HOST"),
		CredentialsDir:    getenv("CREDENTIALS_DIRECTORY"),
		ConnectCredential: getenv("SEVERINO_CONNECT_CREDENTIAL"),
		Layout: install.Layout{ //nolint:gosec // G101: directories' paths
			RuntimeDir: hostcore.SecretDir,
			WebDir:     hostcore.SecretDir + "/web",
			RootUID:    0, RootGID: 0, WebUID: hostcore.WebUID, WebGID: hostcore.WebGID,
		},
		RegistryPath:   filepath.Join(filepath.Dir(executable), "..", "..", filepath.FromSlash(project.RegistryFile)),
		ConnectTimeout: 75 * time.Second,
		FullEvery:      fullEvery,
	}, nil
}

func run(ctx context.Context, args []string, getenv func(string) string, euid int, portFloor func() (int, error), stderr io.Writer) int {
	log := mask.Logger(stderr)
	fail := func(err error) int {
		class := secrets.Class(err)
		// The message is the renderer's own words: no value, no token, no URL.
		log.Error(err.Error(), slog.String("event", "secrets.render.failed"), slog.String("class", string(class)))
		return exitCodes[class]
	}
	// A dry run makes the host reads a render begins with and nothing else:
	// the rehearsal runs it in the unit's sandbox.
	if len(args) == 1 && args[0] == hostcore.DryRun {
		if _, err := portFloor(); err != nil {
			return fail(err)
		}
		if err := install.SystemMounts(hostcore.SecretDir); err != nil {
			return fail(err)
		}
		return 0
	}
	config, err := configure(args, getenv)
	if err != nil {
		return fail(err)
	}
	if euid != 0 {
		return fail(secrets.RefuseConfig("hq-secrets must run as root."))
	}
	runner := &secrets.Runner{
		Config: config, Mounts: install.SystemMounts, PortFloor: portFloor,
		Web: secrets.UnitWeb{Unit: hostcore.WebUnit, Listener: secrets.ListenerUnit, Release: hostcore.ReleaseFile, Runs: hostcore.RunsDir},
		Log: log, Now: time.Now, Sleep: clock.Sleep,
	}
	if _, err := runner.Run(ctx); err != nil {
		return fail(err)
	}
	return 0
}
