package host

import (
	"context"
	jsonv2 "encoding/json/v2"
	"errors"
	"fmt"
	"os"
	"slices"
	"strings"
)

// Where a composed image keeps the extensions it carries and the ones its
// composition retired on purpose (composition/Dockerfile). Both are inside the
// image, so the signature over its digest covers them.
const (
	ExtensionLock = "/opt/severino/extension-lock.json"
	// PluginLock is the same set under the name HQ's own admission reads
	// (plugin_admission.py), all a release that writes no ExtensionLock has.
	PluginLock       = "/opt/severino/plugin-lock.json"
	RetiredExtension = "/opt/severino/plugin-retired.json"
)

// keepsExtensions refuses an image that would drop an extension the running
// release carries, unless its composition declares that extension retired:
// an extension leaves production by being named, never by being left out.
//
// running is the running release's set, nil when nothing is recorded. The
// public log gets counts only: an extension's id is private, so the ids go
// to the root-only log.
func (d *Deployer) keepsExtensions(ctx context.Context, image string, running []string) error {
	if running == nil {
		return nil
	}
	next, err := d.lockedIn(ctx, image)
	if err != nil {
		return fmt.Errorf("refusing to deploy %s: could not read the extensions it carries: %w", image, err)
	}
	dropped := missing(running, next)
	if len(dropped) == 0 {
		fmt.Fprintf(d.Out, "Extensions kept: %d.\n", len(running))
		return nil
	}
	// Read only when something is dropped. A declaration that is absent or
	// unreadable declares nothing, so the drop is refused rather than allowed.
	retired, _ := d.extensionsOf(ctx, image, RetiredExtension, retiredIDs)
	undeclared := missing(dropped, retired)
	if len(undeclared) == 0 {
		fmt.Fprintf(d.Out, "Extensions retired by the composition: %d.\n", len(dropped))
		return nil
	}
	d.keepPrivate("extensions", "Dropped without being declared retired:\n"+strings.Join(undeclared, "\n")+"\n")
	return fmt.Errorf("refusing to deploy %s: it drops %d extension(s) the running release carries "+
		"that its composition does not declare retired", image, len(undeclared))
}

// runningExtensions is the set the recorded release carries, nil when no
// release is recorded. Its image is pulled by digest when the host no longer
// has it: the digest is what was verified when it was deployed, so the bytes
// are the same either way.
func (d *Deployer) runningExtensions(ctx context.Context) ([]string, error) {
	data, err := os.ReadFile(d.ReleasePath())
	if errors.Is(err, os.ErrNotExist) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	current, err := Pinned(strings.TrimSpace(string(data)))
	if err != nil {
		return nil, err
	}
	ids, err := d.lockedIn(ctx, current)
	if err == nil {
		return ids, nil
	}
	if err := d.private(ctx, "Running release pull", "pull-running", "docker", "pull", current); err != nil {
		return nil, fmt.Errorf("could not read the extensions the running release carries: %w", err)
	}
	ids, err = d.lockedIn(ctx, current)
	if err != nil {
		return nil, fmt.Errorf("could not read the extensions the running release carries: %w", err)
	}
	return ids, nil
}

// lockedIn is the extensions image carries. One with no ExtensionLock says
// them in its PluginLock; a lock that is there and does not read is refused.
func (d *Deployer) lockedIn(ctx context.Context, image string) ([]string, error) {
	data, err := d.fileOf(ctx, image, ExtensionLock)
	if err != nil {
		return d.extensionsOf(ctx, image, PluginLock, lockedIDs)
	}
	return lockedIDs(data)
}

// extensionsOf parses one file of image's.
func (d *Deployer) extensionsOf(ctx context.Context, image, from string, parse func([]byte) ([]string, error)) ([]string, error) {
	data, err := d.fileOf(ctx, image, from)
	if err != nil {
		return nil, err
	}
	return parse(data)
}

// lockedIDs is the ids in the composition's lock, under either name: the set
// the runtime refuses to start without, so the set the release runs. Its keys
// are matched as spelled, a repeated one is refused and so is a lock that
// holds both lists, so the bytes name one set.
func lockedIDs(data []byte) ([]string, error) {
	var lock struct {
		Extensions *[]struct {
			Extension string `json:"extension"`
		} `json:"extensions"`
		Plugins *[]struct {
			Plugin string `json:"plugin"`
		} `json:"plugins"`
	}
	if err := jsonv2.Unmarshal(data, &lock); err != nil || (lock.Extensions == nil) == (lock.Plugins == nil) {
		return nil, errors.New("the extension lock is not a lock")
	}
	ids := []string{}
	if lock.Extensions != nil {
		for _, entry := range *lock.Extensions {
			ids = append(ids, entry.Extension)
		}
	} else {
		for _, entry := range *lock.Plugins {
			ids = append(ids, entry.Plugin)
		}
	}
	return checkedIDs(ids)
}

// retiredIDs is the composition's list of extensions it removed on purpose.
func retiredIDs(data []byte) ([]string, error) {
	var ids []string
	if err := jsonv2.Unmarshal(data, &ids); err != nil || ids == nil {
		return nil, errors.New("the retired extensions are not a list")
	}
	return checkedIDs(ids)
}

func checkedIDs(ids []string) ([]string, error) {
	if slices.Contains(ids, "") {
		return nil, errors.New("an extension has no id")
	}
	slices.Sort(ids)
	return slices.Compact(ids), nil
}

// missing is what of want is not in have.
func missing(want, have []string) []string {
	var out []string
	for _, id := range want {
		if !slices.Contains(have, id) {
			out = append(out, id)
		}
	}
	return out
}

// keepPrivate writes text to LogDir/name.log, root's alone. A failure to
// write it is said publicly and does not change the outcome it explains.
func (d *Deployer) keepPrivate(name, text string) {
	file, err := d.privateLog(name)
	if err == nil {
		defer file.Discard()
		_, err = file.WriteString(text)
	}
	if err == nil {
		err = file.Replace()
	}
	if err != nil {
		fmt.Fprintf(d.Out, "Could not keep the %s log: %v\n", name, err)
		return
	}
	fmt.Fprintf(d.Out, "The private host log %s.log names them.\n", name)
}
