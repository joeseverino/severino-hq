package sign

import (
	"crypto/ecdsa"
	"crypto/rand"
	"errors"
	"fmt"
	"io/fs"
	"math/big"
	"os"
	"os/user"
	"strconv"
	"strings"
	"syscall"

	"github.com/google/go-tpm/tpm2/transport"

	"github.com/joeseverino/severino-hq/controller/host"
)

// Probe is whether this host's TPM still does all client's signer needs,
// proved on the TPM itself without making a stored key or changing anything,
// and as the client's own account, so what it proves is what a request can
// reach. Where the host names a signer it opens the TPM, derives the storage
// root key, makes a key that is never written, has it sign and checks the
// signature, then loads client's key and holds it, and its file, to what
// provisioning made. Each step is one journal line with its outcome.
//
// It answers one line for `hq-host check` to print, which the unit keeps as
// its status: what holds, or why not and the command that fixes it. inFile
// is a host with a TPM whose keys are in files, which is told so and is no
// failure; a host with neither a TPM nor a signer is told nothing.
// severino-hq-sign-probe@.service runs it at boot, on each install and when
// the key's directory changes (severino-hq-sign-probe@.path).
func (s *Signer) Probe(client Client) (said string, inFile bool, err error) {
	_, missing := os.Stat(s.Device)
	device := !errors.Is(missing, fs.ErrNotExist)
	if s.Config == nil {
		if device {
			return fmt.Sprintf("this server has a TPM, but HQ's %s key is in a file: add signer to %s and reinstall to keep it in the TPM", client, host.ConfigFile), true, nil
		}
		return "", false, nil
	}
	if !device {
		return "", false, s.stepped("open the TPM", client, fmt.Errorf("%s sets a signer, but this server has no TPM (%s): add one, or remove signer from %s and reinstall", host.ConfigFile, s.Device, host.ConfigFile))
	}
	tpm, err := s.Open()
	if err != nil {
		return "", false, s.stepped("open the TPM", client, s.unopened(err))
	}
	defer tpm.Close()

	_, flush, err := srk(tpm)
	if err == nil {
		flush()
	}
	if err := s.stepped("derive the storage root key", client, err); err != nil {
		return "", false, err
	}
	if err := s.stepped("sign with a key that is never stored", client, transient(tpm)); err != nil {
		return "", false, err
	}
	k, err := s.held(client)
	if err == nil {
		var flush func()
		if _, flush, err = k.loaded(tpm); err == nil {
			flush()
		}
	}
	if err != nil {
		if refused, ok := known(client, err); ok {
			err = fmt.Errorf("%w: run `%s`", err, refused.Command)
		}
		return "", false, s.stepped("load the key", client, err)
	}
	public, err := k.jwk()
	if err := s.stepped("load the key", client, err); err != nil {
		return "", false, err
	}
	return fmt.Sprintf("the TPM can use HQ's %s key (kid %s), and only its signer can read the file", client, public.KeyID), false, nil
}

// errAsMade is a key file whose owner or mode is not what provisioning made.
var errAsMade = errors.New("the key file isn't private to its signer")

// held is client's key, read as its signer's account, which must own its
// file and alone be able to read it.
func (s *Signer) held(client Client) (key, error) {
	path := s.path(client)
	info, err := os.Stat(path)
	if err != nil {
		return key{}, unread(path, err)
	}
	owner := int(info.Sys().(*syscall.Stat_t).Uid)
	if owner != os.Getuid() || info.Mode().Perm()&0o077 != 0 {
		return key{}, fmt.Errorf("%w: %s belongs to %d, mode %04o: run `%s`", errAsMade, path, owner, info.Mode().Perm(), command("--renew", client))
	}
	return readKey(path)
}

// unopened says why this account could not open the TPM, and where the
// device's own owner and mode are why, what they must be.
func (s *Signer) unopened(err error) error {
	if !errors.Is(err, fs.ErrPermission) {
		return fmt.Errorf("%w: %w", errUnopened, err)
	}
	var in []string
	gids, _ := os.Getgroups()
	for _, gid := range gids {
		in = append(in, groupName(strconv.Itoa(gid)))
	}
	held := ""
	if info, err := os.Stat(s.Device); err == nil {
		held = fmt.Sprintf(", which belongs to group %s, mode %04o", groupName(strconv.FormatUint(uint64(info.Sys().(*syscall.Stat_t).Gid), 10)), info.Mode().Perm())
	}
	return fmt.Errorf("%w: %s (groups %s) can't open %s%s: run `sudo apt install tpm-udev`, which gives the device to group %s, mode 0660, then `sudo %s install`, which adds the account to it",
		errUnopened, me(), strings.Join(in, ", "), s.Device, held, host.TPMGroup, host.HostProgram)
}

// groupName is the name of the group numbered id, or id where the group
// database has none.
func groupName(id string) string {
	if named, err := user.LookupGroupId(id); err == nil {
		return named.Name
	}
	return id
}

// transient has a key of the suite the signer would choose made, used and
// flushed, its wrapped form dropped.
func transient(tpm transport.TPM) error {
	chosen, err := strongest(tpm)
	if err != nil {
		return err
	}
	k, err := create(tpm, chosen)
	if err != nil {
		return err
	}
	_, public, err := k.suite()
	if err != nil {
		return err
	}
	handle, flush, err := k.loaded(tpm)
	if err != nil {
		return err
	}
	defer flush()
	digest := make([]byte, chosen.sum.Size())
	if _, err := rand.Read(digest); err != nil {
		return err
	}
	width := (public.Curve.Params().BitSize + 7) / 8
	signature, err := signWith(tpm, handle, chosen, width, digest)
	if err != nil {
		return err
	}
	r, sv := new(big.Int).SetBytes(signature[:width]), new(big.Int).SetBytes(signature[width:])
	if !ecdsa.Verify(public, digest, r, sv) {
		return fmt.Errorf("the TPM's %s signature does not verify", chosen.alg)
	}
	return nil
}

// stepped journals one step of client's probe, and passes its error on.
func (s *Signer) stepped(step string, client Client, err error) error {
	attrs := []any{"step", step, "client", client}
	if err != nil {
		s.Log.Error("probe", append(attrs, "outcome", "failed", "error", err)...)
		return fmt.Errorf("%s: %w", step, err)
	}
	s.Log.Info("probe", append(attrs, "outcome", "ok")...)
	return nil
}
