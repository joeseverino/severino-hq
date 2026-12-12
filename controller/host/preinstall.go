package host

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"strings"
)

// releaseTree is where a release's tree is staged, under Runtime, for what a
// deploy reads of it before installing it. Its name is fixed, so a staged
// tree a killed deploy left is replaced by the next.
const releaseTree = "severino-hq-release-tree"

// stageTree copies image's tree out, sealed as Sync seals the installed one:
// root's and open to every account to read, as the installed tree is, so a
// unit's dry run starts the program as the unit's own account would.
func (d *Deployer) stageTree(ctx context.Context, image string) (string, error) {
	dir := filepath.Join(d.Runtime, releaseTree)
	if err := os.RemoveAll(dir); err != nil {
		return "", err
	}
	if err := os.Mkdir(dir, 0o700); err != nil {
		return "", err
	}
	if err := d.extract(ctx, image, dir); err != nil {
		os.RemoveAll(dir)
		return "", err
	}
	if err := seal(dir, d.Own); err != nil {
		os.RemoveAll(dir)
		return "", err
	}
	return dir, nil
}

// preinstall makes the accounts and directories the release's units name,
// from its staged tree, before anything of it runs: a package's pre-install
// step makes its users before its files (systemd-sysusers(8), --replace), so
// the rehearsal's dry runs and the web's first start find them. Both rules
// only add to the host. systemd-sysusers never changes an account that
// exists, and the tmpfiles rule is given only the lines whose path does not
// exist yet, since its --create also resets the mode and owner of one that
// does: so every path the live release holds stays as it is until the setup,
// and a release refused or rolled back leaves the live one as it ran.
func (d *Deployer) preinstall(ctx context.Context, tree string) error {
	if err := d.run(ctx, "systemd-sysusers", filepath.Join(tree, "deploy", "sysusers", "severino-hq.conf")); err != nil {
		return fmt.Errorf("could not make the release's accounts: %w", err)
	}
	rule, err := os.ReadFile(filepath.Join(tree, "deploy", "tmpfiles", "severino-hq.conf"))
	if err != nil {
		return err
	}
	missing := unmade(string(rule))
	if missing == "" {
		return nil
	}
	command := d.Command(ctx, "systemd-tmpfiles", "--create", "-")
	command.Stdin = strings.NewReader(missing)
	if output, err := command.CombinedOutput(); err != nil {
		return fmt.Errorf("could not make the release's directories: %w: %s", err, output)
	}
	return nil
}

// unmade is each line of a tmpfiles rule whose path does not exist.
func unmade(rule string) string {
	var lines strings.Builder
	for line := range strings.Lines(rule) {
		fields := strings.Fields(line)
		if len(fields) < 2 || strings.HasPrefix(fields[0], "#") {
			continue
		}
		if _, err := os.Lstat(fields[1]); os.IsNotExist(err) {
			lines.WriteString(strings.TrimRight(line, "\n") + "\n")
		}
	}
	return lines.String()
}
