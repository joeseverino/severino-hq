package host

import (
	"cmp"
	"context"
	_ "embed"
	"encoding/json"
	jsonv2 "encoding/json/v2"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"strings"

	"github.com/joeseverino/severino-hq/controller/internal/atomicfile"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"github.com/joeseverino/severino-hq/controller/internal/mask"
	"github.com/joeseverino/severino-hq/controller/internal/ownfile"
)

// A virtual machine template holds HQ prepared and never installed: `hq-host
// prepare` leaves what every copy shares, and FirstBootUnit has each copy finish
// the install, where all that is one machine's own is made. newhost.go states
// the security properties.

// FirstBootUnit finishes the install on a copy. Its name is outside those the
// setup installs and retires (setupVars.UnitPatterns), since the setup runs
// within it.
const FirstBootUnit = "hq-first-boot.service"

//go:embed hq-first-boot.service
var firstBootUnit []byte

const (
	// preparedName is root's record of what prepare verified (Prepared), in
	// State.
	preparedName = "prepared.json"
	// firstBootName is the builder's answers (firstBoot), beside host.json until
	// HQ is installed.
	firstBootName = "first-boot.json"
	// keysMachineName is the machine HQ's keys were made on (machineID), in
	// State.
	keysMachineName = "keys-machine"
	// machineApp is HQ's application ID to systemd-id128.
	machineApp = "f48600ad64ed4c47b0f4e334335f7f78"
)

// Prepared is what prepare verified, and where.
type Prepared struct {
	// Image is the release, and Runner the runner image it pins.
	Image  string `json:"image"`
	Runner string `json:"runner"`
	// Machine is the machine prepared (machineID), which is the template.
	Machine string `json:"machine"`
}

// firstBoot is what a person installing HQ is asked, as the template's builder
// answers it for every copy.
type firstBoot struct {
	Address  string `json:"address"`
	Network  string `json:"network"`
	Name     string `json:"name"`
	Password string `json:"password"`
}

func firstBootFile(hostConfig string) string {
	return filepath.Join(filepath.Dir(hostConfig), firstBootName)
}

// machineID is an ID of this machine that is HQ's alone: a hash keyed by its
// machine-id, which it does not reveal (systemd-id128(1), --app-specific).
func machineID(ctx context.Context, command func(context.Context, string, ...string) *hostcore.Cmd) (string, error) {
	id, err := command(ctx, "systemd-id128", "machine-id", "--app-specific="+machineApp).Said()
	if err != nil {
		return "", fmt.Errorf("this machine's ID was not read: %w", err)
	}
	return id, nil
}

// answers reads the builder's, each held to what an install holds a person's to.
func (d *Deployer) answers() (answers firstBoot, err error) {
	path := firstBootFile(d.HostConfig)
	data, err := ownfile.Read(path, os.Geteuid(), 0o077, 4<<10)
	if err == nil {
		err = jsonv2.Unmarshal(data, &answers, jsonv2.RejectUnknownMembers(true))
		mask.Learn(answers.Password)
	}
	if err == nil && (answers.Address == "" || answers.Name == "" || answers.Password == "") {
		err = errors.New("it is to hold address, network, name and password")
	}
	if err == nil {
		_, unnamed := networks(answers.Network)
		err = cmp.Or(checkAddress(&Config{Address: answers.Address}), unnamed)
	}
	if err != nil {
		return answers, fmt.Errorf("%s, root's alone, says how a copy is reached and who signs in: %w", path, err)
	}
	return answers, nil
}

// Prepare makes this machine one to copy: it verifies and pulls image and the
// runner image it pins, puts root's own programs and the image's tree in place,
// records what it verified and enables FirstBootUnit.
func (d *Deployer) Prepare(ctx context.Context, image string) error {
	if _, err := d.Source.Deployable(image); err != nil {
		return err
	}
	// The first key an install makes, before it records a release.
	if _, made, err := heldSeed(d.Seal); err != nil {
		return err
	} else if made {
		return errors.New("HQ's keys were made on this machine, and every copy of it would share them: prepare one HQ was never installed on")
	}
	has, missing := d.prerequisites(ctx, true)
	if _, err := d.answers(); err != nil {
		missing = append(missing, err.Error())
	}
	if err := d.suits(has, missing); err != nil {
		return err
	}
	if err := d.Programs(ctx); err != nil {
		return err
	}
	stage, _, err := d.admit(ctx, image, given{terminal: true})
	defer os.RemoveAll(stage)
	if err != nil {
		return err
	}
	if err := d.pull(ctx, image); err != nil {
		return err
	}
	if err := d.Sync(ctx, image); err != nil {
		return err
	}
	runner, err := pinnedRunner(d.Lib)
	if err != nil {
		return err
	}
	if err := d.pullVerified(ctx, runner); err != nil {
		return err
	}
	here, err := machineID(ctx, d.Command)
	if err != nil {
		return err
	}
	record, err := json.Marshal(Prepared{Image: image, Runner: runner, Machine: here})
	if err != nil {
		return err
	}
	if err := os.MkdirAll(d.State, 0o755); err != nil {
		return err
	}
	if err := atomicfile.WriteFile(filepath.Join(d.State, preparedName), append(record, '\n'), 0o644); err != nil {
		return err
	}
	if err := atomicfile.WriteFile(filepath.Join(d.Systemd, FirstBootUnit), firstBootUnit, 0o644); err != nil {
		return err
	}
	if err := d.run(ctx, "systemctl", "enable", FirstBootUnit); err != nil {
		return err
	}
	fmt.Fprintf(d.Out, "HQ is prepared, and each copy of this machine installs it at its first boot. Clean and capture it as %s says.\n", d.page("Lab-Template"))
	return nil
}

// InstallPrepared is InstallImage on a copy of the machine prepared, with the
// builder's answers, which it removes once HQ is installed and has its operator.
func (d *Deployer) InstallPrepared(ctx context.Context) error {
	record, err := d.record()
	if err != nil {
		return err
	}
	here, err := machineID(ctx, d.Command)
	if err != nil {
		return err
	}
	if here == record.Machine {
		return fmt.Errorf("HQ was not installed, since this is the machine it was prepared on or a copy that kept its machine-id: clean it as %s says", d.page("Lab-Template"))
	}
	answers, err := d.answers()
	if err != nil {
		return err
	}
	person := Operator{Piped: strings.NewReader(answers.Name + "\n" + answers.Password + "\n")}
	if err := d.InstallImage(ctx, record.Image, Place{Address: answers.Address, Networks: answers.Network}, person); err != nil {
		return err
	}
	return os.Remove(firstBootFile(d.HostConfig))
}

// record is what prepare verified here, refused where an account other than
// root could have written it. A machine never prepared is fs.ErrNotExist.
func (d *Deployer) record() (record Prepared, err error) {
	path := filepath.Join(d.State, preparedName)
	data, err := ownfile.Read(path, os.Geteuid(), 0o022, 4<<10)
	if err == nil {
		err = json.Unmarshal(data, &record)
	}
	if err != nil {
		return record, fmt.Errorf("%s, root's record of the images it verified here, is refused: %w", path, err)
	}
	return record, nil
}

// prepared is whether image needs no network here: root's record names its
// digest and Docker holds it.
func (d *Deployer) prepared(ctx context.Context, image string) (bool, error) {
	record, err := d.record()
	if errors.Is(err, fs.ErrNotExist) {
		return false, nil
	}
	if err != nil || image != record.Image && image != record.Runner {
		return false, err
	}
	_, gone := d.inspect(ctx, "image", "{{.Id}}", image)
	return gone == nil, nil
}
