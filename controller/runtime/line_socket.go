package runtime

import (
	"bufio"
	"context"
	"encoding/json"
	jsonv2 "encoding/json/v2"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"slices"
	"strings"
	"time"

	"github.com/joeseverino/severino-hq/controller/internal/bounded"
)

// A one-line service is a program systemd starts for one connection of a
// Unix socket, handed to it as standard input: it is asked one line and
// answers one line of JSON. LineCallers.Request and AnswerLine are its side,
// and AskLine is its caller's.

const (
	// lineLimit bounds a request, its newline included, and lineAnswerLimit
	// an answer.
	lineLimit       = 256
	lineAnswerLimit = 64 << 10
	// lineWait bounds the wait for a request, so a caller that connects and
	// says nothing holds no instance of the service open.
	lineWait = 5 * time.Second
)

// LineCallers is whom a one-line service answers.
type LineCallers struct {
	// Accounts are the uids a socket's peer may be, as the kernel names it.
	Accounts []int
	// Carried also takes an input that is no socket, a pipe or a terminal,
	// whose carrier admitted its caller already.
	Carried bool
}

// Request is the one line asked on stdin, without its newline, read only
// once its caller is admitted. An error says why there is none, in words the
// caller may be told.
func (c LineCallers) Request(stdin io.Reader) (string, error) {
	if err := c.admit(stdin); err != nil {
		return "", err
	}
	return readLine(stdin)
}

func (c LineCallers) admit(stdin io.Reader) error {
	file, _ := stdin.(*os.File)
	if c.Carried {
		if file == nil {
			return nil
		}
		info, err := file.Stat()
		if err != nil {
			return errors.New("the request's connection could not be read")
		}
		if info.Mode()&os.ModeSocket == 0 {
			return nil
		}
	}
	// The descriptor is read in place: net.FileConn would dup it and set
	// O_NONBLOCK on the open file it shares with stdin, which systemd hands
	// over blocking, so stdin's next read would fail rather than wait.
	raw, err := file.SyscallConn()
	if err != nil {
		return errors.New("the request's connection could not be read")
	}
	uid, err := peerUIDOf(raw)
	switch {
	case err != nil:
		return errors.New("the request did not come over a local socket")
	case !slices.Contains(c.Accounts, uid):
		return fmt.Errorf("the request came from account %d, which may not ask", uid)
	}
	if err := readTimeoutOf(raw, lineWait); err != nil {
		return errors.New("the wait for the request could not be bounded")
	}
	return nil
}

func readLine(in io.Reader) (string, error) {
	line, err := bufio.NewReaderSize(io.LimitReader(in, lineLimit), lineLimit).ReadString('\n')
	if err != nil && !errors.Is(err, io.EOF) {
		return "", errors.New("the request could not be read")
	}
	if !strings.HasSuffix(line, "\n") && len(line) >= lineLimit {
		return "", errors.New("the request is longer than one can be")
	}
	return strings.TrimSuffix(line, "\n"), nil
}

// AnswerLine writes answer as the one line a request is answered with.
func AnswerLine(out io.Writer, answer any) {
	encoder := json.NewEncoder(out)
	encoder.SetEscapeHTML(false)
	_ = encoder.Encode(answer)
}

// ErrLineUnserved is a one-line service's socket that took no connection.
var ErrLineUnserved = errors.New("the socket did not answer")

// AskLine asks the one-line service on the socket at path for request and
// reads its answer into answer, all of it within wait. An answer two readers
// could read differently, or one with a member answer does not name, is none.
func AskLine(ctx context.Context, path string, wait time.Duration, request string, answer any) error {
	ctx, cancel := context.WithTimeout(ctx, wait)
	defer cancel()
	conn, err := new(net.Dialer).DialContext(ctx, "unix", path)
	if err != nil {
		return fmt.Errorf("%w: %w", ErrLineUnserved, err)
	}
	defer conn.Close()
	deadline, _ := ctx.Deadline()
	if err := conn.SetDeadline(deadline); err != nil {
		return err
	}
	if _, err := io.WriteString(conn, request+"\n"); err != nil {
		return err
	}
	said, err := bounded.Read(conn, lineAnswerLimit, errors.New("the answer is longer than one can be"))
	if err != nil {
		return err
	}
	return jsonv2.Unmarshal(said, answer, jsonv2.RejectUnknownMembers(true))
}
