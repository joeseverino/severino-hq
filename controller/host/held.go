package host

import (
	"context"
	jsonv2 "encoding/json/v2"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"syscall"

	"github.com/joeseverino/severino-hq/controller/internal/bounded"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// What root reads on the host for a pass: one directory, mounted read-only,
// with a document for each reading below. The controller is given what root
// read and never the ruleset, socket or bus it was read from.

// Readings is every reading root takes for a pass, each the kind it is and
// what takes it. A row is the whole declaration: hq-host writes its document
// and the controller reads the kind from it.
var Readings = []Reading{
	reading(runtime.ResourceKindHostFirewall, (*Controller).firewall),
	reading(runtime.ResourceKindHostFilesystem, (*Controller).filesystems),
	reading(runtime.ResourceKindHostReboot, (*Controller).reboot),
	reading(runtime.ResourceKindHostUnit, (*Controller).units),
	reading(runtime.ResourceKindHostTailnetLock, (*Controller).tailnetLock),
	reading(runtime.ResourceKindHostRenderStatus, (*Controller).renderStatus),
	reading(runtime.ResourceKindHostRehearsal, (*Controller).lastRehearsal),
	joined(reading(runtime.ResourceKindGitHubDependencyRun, (*Controller).lastDependencyRun)),
	joined(reading(runtime.ResourceKindTailscaleDevice, (*Controller).tailnetDevices)),
}

// Reading is one row of Readings.
type Reading struct {
	Kind runtime.ResourceKind
	// Joined is a reading that is part of its kind: the kind's own reader
	// reads it beside what else says the kind.
	Joined bool
	// Read is its records in a pass's directory, or root's reason for none.
	Read func(dir string) ([]any, error)
	// take is root's document of it, and false when this host has none.
	take func(c *Controller, ctx context.Context) (document any, here bool)
}

const (
	// heldTarget is where a pass finds the directory, and heldEnv names it.
	heldTarget = hostcore.RunDir + "/held"
	heldEnv    = "HQ_CONTROLLER_HELD"
	// heldMaxBytes bounds one document: a record is a few hundred bytes, and
	// the most any reading holds is a few thousand.
	heldMaxBytes = 4 << 20
	// HeldGrants is the document naming the grants due this pass, beside the
	// readings and only when one is due.
	HeldGrants = "grants"
)

// errNotHere is a reading this host has nothing to take from. No document is
// written, so HQ reads the kind as not connected; any other error is a failed
// read, which leaves HQ's last one standing beside the reason.
var errNotHere = errors.New("this host has none")

// held is one document: a reading's records, or why root could not take them.
type held[T any] struct {
	Records []T    `json:"records"`
	Refused string `json:"refused"`
}

// reading is a row. Its records are the contract's for the kind, in their own type.
func reading[T any](kind runtime.ResourceKind, take func(*Controller, context.Context) ([]T, error)) Reading {
	runtime.MustRecord[T](kind)
	return Reading{
		Kind: kind,
		Read: func(dir string) ([]any, error) {
			records, err := ReadHeld[T](dir, string(kind))
			if err != nil {
				return nil, err
			}
			sent := make([]any, len(records))
			for i, record := range records {
				sent[i] = record
			}
			return sent, nil
		},
		take: func(c *Controller, ctx context.Context) (any, bool) {
			records, err := take(c, ctx)
			if err != nil {
				return held[T]{Refused: err.Error()}, !errors.Is(err, errNotHere)
			}
			return held[T]{Records: records}, true
		},
	}
}

// joined is a row whose kind has a reader of its own.
func joined(row Reading) Reading {
	row.Joined = true
	return row
}

func heldPath(dir, name string) string { return filepath.Join(dir, name+".json") }

// Holds is whether a pass was given a document of that name.
func Holds(dir, name string) bool {
	if dir == "" {
		return false
	}
	_, err := os.Lstat(heldPath(dir, name))
	return err == nil
}

// ReadHeld is the records of one document in a pass's directory.
func ReadHeld[T any](dir, name string) ([]T, error) {
	what := "root's " + name + " reading"
	if dir == "" {
		return nil, &runtime.ProviderError{Message: what + " was not given to this controller"}
	}
	return readDocument[T](what, heldPath(dir, name))
}

// errShape is a document in any shape but the one this release writes.
var errShape = errors.New("it is not in the shape root writes")

// readDocument is the records of the document at path, or root's reason for
// none. One that is not a plain file, is past the bound or is in any shape but
// the one root writes is refused whole.
func readDocument[T any](what, path string) ([]T, error) {
	refused := func(message string, err error) ([]T, error) {
		return nil, &runtime.ProviderError{Message: what + " " + message, Err: err}
	}
	// Never blocking on a name that is not a plain file, a pipe among them.
	file, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if errors.Is(err, fs.ErrNotExist) {
		return refused("was not given to this controller", err)
	}
	if err != nil {
		return refused("could not be opened", err)
	}
	defer file.Close()
	if info, err := file.Stat(); err != nil || !info.Mode().IsRegular() {
		return refused("is not a file", err)
	}
	data, err := bounded.Read(file, heldMaxBytes, &runtime.ProviderError{Message: what + " is larger than one can be"})
	if larger, ok := errors.AsType[*runtime.ProviderError](err); ok {
		return nil, larger
	}
	if err != nil {
		return refused("could not be read", err)
	}
	var document held[T]
	err = jsonv2.Unmarshal(data, &document, jsonv2.RejectUnknownMembers(true))
	if err == nil && document.Records == nil {
		err = errors.New("it holds no records")
	}
	if err != nil {
		return refused("was refused", fmt.Errorf("%w: %w", errShape, err))
	}
	if document.Refused != "" {
		return nil, &runtime.ProviderError{Message: document.Refused}
	}
	return document.Records, nil
}

// kept is a document root wrote when what it records happened, not for this
// pass. One in another shape from before this release was installed is an
// earlier release's: it is no reading, so HQ keeps what it holds until root
// writes the next.
func kept[T any](c *Controller, what, path string) ([]T, error) {
	records, err := readDocument[T](what, path)
	if errors.Is(err, fs.ErrNotExist) || errors.Is(err, errShape) && c.beforeRelease(path) {
		return nil, errNotHere
	}
	return records, err
}

// beforeRelease is whether the file at path was last written before the
// release this host runs was recorded.
func (m *Machine) beforeRelease(path string) bool {
	file, err := os.Stat(path)
	release, unrecorded := os.Stat(m.ReleasePath())
	return err == nil && unrecorded == nil && file.ModTime().Before(release.ModTime())
}

// lendHeld takes every reading and lends the pass the directory they are in.
func (c *Controller) lendHeld(ctx context.Context, run string, to *container) error {
	dir := filepath.Join(run, "held")
	if err := os.Mkdir(dir, 0o700); err != nil {
		return err
	}
	for _, reading := range Readings {
		if document, here := reading.take(c, ctx); here {
			if err := writeHeld(dir, string(reading.Kind), document); err != nil {
				return err
			}
		}
	}
	if due := c.dueGrants(); len(due) > 0 {
		if err := writeHeld(dir, HeldGrants, held[GrantRequest]{Records: due}); err != nil {
			return err
		}
	}
	if err := c.ownTree(dir); err != nil {
		return err
	}
	to.lend(readOnly(dir, heldTarget))
	to.tell(heldEnv, heldTarget)
	return nil
}

// writeHeld writes a document as HQ receives a payload, so a member said to be
// empty is written and one left unread is not.
func writeHeld(dir, name string, document any) error {
	data, err := runtime.EncodePayload(document)
	if err != nil {
		return err
	}
	return os.WriteFile(heldPath(dir, name), data, 0o400)
}
