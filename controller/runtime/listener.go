package runtime

import (
	"context"
	"encoding/json/jsontext"
	jsonv2 "encoding/json/v2"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"net/url"
	"os"
	"strconv"
	"time"
	"unicode/utf8"

	"github.com/coder/websocket"

	"github.com/joeseverino/severino-hq/controller/api"
	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/internal/secret"
)

// The listener's pace, each defined once.
const (
	// ListenerPing is how often the socket is pinged; a ping unanswered by the
	// next one ends the connection.
	ListenerPing = 30 * time.Second
	// listenerReadLimit bounds one message: an event is its names and its
	// fact's values, each within the contract's bounds.
	listenerReadLimit = 64 << 10
)

// Listener holds the inbound-events Worker's socket open, outbound, and tells
// HQ each event it hears through the bridge's events action.
//
// Its security properties: it dials out and is never dialed; it holds one
// credential, the socket's bearer token, sent only over TLS to the address
// the connection names, or, to the Worker on this host, only on the socket
// systemd bound for it (NewLocalListener); it sends nothing on the socket but the protocol's
// pings; what it hears is held to the contract's InboundArrival before it is
// posted, and an event carries only names, which HQ answers by reading with
// its own credentials. HQ holds the id of the last event it took, which each
// batch names, and the listener presents it on each connection, its first
// included: a number in a header beside the token, after which the Worker's
// Hub sends the events from its log. Only when the log no longer holds every
// one does HQ read everything again. The listener keeps nothing between
// connections.
type Listener struct {
	// URL is the Worker's socket (wss://), Token its bearer.
	URL   string
	Token secret.Value
	// Client makes the handshake; its timeout bounds the handshake alone.
	Client *http.Client
	HQ     EventsBridge
	Log    *slog.Logger
	// The pace, ListenerPing and NewBurst's unless a test sets its own: a
	// ping every Ping, each ending the connection unless answered within
	// PongWait (gorilla/websocket's pingPeriod and pongWait).
	Ping, PongWait time.Duration
	Burst          Burst
	Reconnect
	// Source is the channel each batch says it heard on.
	Source InboundSource
}

// EventsBridge is HQ as a listener reaches it: the events socket's actions.
type EventsBridge interface {
	Events(ctx context.Context, batch InboundBatch) error
	LastEvent(ctx context.Context, source InboundSource) (LastEvent, error)
}

// lastEventID is the header a listener presents the last event HQ took in, 0
// for none, as Server-Sent Events name it (worker/src/hub.ts LAST_EVENT_ID).
const lastEventID = "Last-Event-ID"

// opening is the Hub's first message on a socket (worker/src/hub.ts
// Opening): the newest id its log holds, and whether the events after the id
// presented follow.
type opening struct {
	LastEventID int64 `json:"last_event_id"`
	Resumed     bool  `json:"resumed"`
}

// logged is each message after it: one event under its id in the Hub's log.
type logged struct {
	ID      int64          `json:"id"`
	Arrival jsontext.Value `json:"arrival"`
}

// EventsAddress refuses an address that is not the socket the Worker holds
// open for its listener. Nothing else asks before a listener dials it.
func EventsAddress(given string) error {
	if address, err := url.Parse(given); err != nil || address.Scheme != "wss" || address.Host == "" || address.Path != "/socket" {
		return &ProviderError{Message: "The url is not the Worker's socket, wss://NAME/socket", Failure: FailureClassAddress}
	}
	return nil
}

// NewListener is the listener for an events connection.
func NewListener(connection connections.Connection, client *http.Client, hq EventsBridge, log *slog.Logger) (*Listener, error) {
	if connection.APIToken == nil || connection.APIToken.APIToken.IsZero() {
		return nil, &ProviderError{Message: "the events connection", Err: ErrSettingMissing}
	}
	if err := EventsAddress(connection.APIToken.URL); err != nil {
		return nil, err
	}
	return &Listener{
		URL: connection.APIToken.URL, Token: connection.APIToken.APIToken, Client: client, HQ: hq, Log: log,
		Ping: ListenerPing, PongWait: ListenerPing, Burst: NewBurst(), Reconnect: NewReconnect(), Source: InboundSourceWorker,
	}, nil
}

// NewLocalListener is the listener for the events Worker on this host, on
// the socket systemd bound for it at path: a socket of this account's alone,
// in a directory of its own, answered by systemd's socket (DialActivated), so
// the token it presents never leaves the host and travels on no network.
func NewLocalListener(path string, token secret.Value, hq EventsBridge, log *slog.Logger) (*Listener, error) {
	if token.IsZero() {
		return nil, &ProviderError{Message: "the local events Worker's token", Err: ErrSettingMissing}
	}
	transport := &http.Transport{DialContext: DialActivated(path, os.Geteuid(), SocketActivator), Proxy: nil}
	return &Listener{
		// The host is the socket's; the URL names only the path the Worker serves its socket on.
		URL: "ws://localhost/socket", Token: token, Client: &http.Client{Transport: transport, Timeout: DefaultRequestTimeout},
		HQ: hq, Log: log, Ping: ListenerPing, PongWait: ListenerPing, Burst: NewBurst(), Reconnect: NewReconnect(),
		Source: InboundSourceLocal,
	}, nil
}

// Run listens until ctx ends, reconnecting whenever the socket or HQ fails.
func (l *Listener) Run(ctx context.Context) {
	l.Reconnect.Run(ctx, l.Log, "event socket lost", "listener.reconnect", l.session)
}

// session is one connection: HQ is told to read again when the Hub cannot send
// what followed the last event HQ took, then hears each event in batches, and
// that the socket still answers, until either side fails. A ping unanswered ends it, so a batch with no events says the socket
// answered within the last two pings.
func (l *Listener) session(ctx context.Context) error {
	ctx, cancel := context.WithCancelCause(ctx)
	defer cancel(nil)
	taken, err := l.HQ.LastEvent(ctx, l.Source)
	if err != nil {
		return fmt.Errorf("HQ did not name the last event it took: %w", err)
	}
	// through is the id of the last event heard, which HQ holds once it takes
	// the batch that names it.
	through := taken.LastEventID
	header := http.Header{"Authorization": {"Bearer " + l.Token.Reveal()}, lastEventID: {strconv.FormatInt(through, 10)}}
	// The library closes the handshake's body itself (Dial's documentation).
	conn, _, err := websocket.Dial(ctx, l.URL, &websocket.DialOptions{ //nolint:bodyclose // see above
		HTTPClient: l.Client,
		HTTPHeader: header,
	})
	if err != nil {
		return err
	}
	defer func() { _ = conn.CloseNow() }()
	conn.SetReadLimit(listenerReadLimit)

	post := func(batch InboundBatch) error {
		batch.Source, batch.LastEventID = l.Source, through
		if batch.Events == nil {
			batch.Events = []InboundArrival{}
		}
		if err := l.HQ.Events(ctx, batch); err != nil {
			return fmt.Errorf("HQ refused the events: %w", err)
		}
		return nil
	}

	heard := make(chan []byte)
	go func() {
		for {
			_, data, err := conn.Read(ctx)
			if err != nil {
				cancel(err)
				return
			}
			select {
			case heard <- data:
			case <-ctx.Done():
				return
			}
		}
	}()
	go func() {
		ticker := time.NewTicker(l.Ping)
		defer ticker.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-ticker.C:
			}
			pinged, stop := context.WithTimeout(ctx, l.PongWait)
			err := conn.Ping(pinged)
			stop()
			if err != nil {
				cancel(err)
				return
			}
		}
	}()

	burst, answered := l.Burst, false
	for {
		select {
		case <-ctx.Done():
			return context.Cause(ctx)
		case data := <-heard:
			if !answered {
				var opened opening
				if err := jsonv2.Unmarshal(data, &opened, jsonv2.RejectUnknownMembers(true)); err != nil {
					return fmt.Errorf("the Hub's first message is no opening: %w", err)
				}
				answered = true
				if !opened.Resumed {
					// HQ reads everything again, so what the log held is HQ's already.
					through = opened.LastEventID
					if err := post(InboundBatch{Reconnected: true}); err != nil {
						return err
					}
				}
				continue
			}
			var message logged
			if err := jsonv2.Unmarshal(data, &message, jsonv2.RejectUnknownMembers(true)); err != nil {
				return fmt.Errorf("the Hub's message is no logged event: %w", err)
			}
			through = message.ID
			event, err := ReadArrival(message.Arrival)
			if err != nil {
				l.Log.Warn("event dropped", slog.String("event", "listener.unreadable"), slog.Any("error", err))
				continue
			}
			if !burst.Add(event) {
				continue
			}
		case <-burst.Due():
		}
		if err := post(InboundBatch{Events: burst.Take()}); err != nil {
			return err
		}
	}
}

// ErrUnknownProvider is an event of a provider HQ takes no events from, which
// HQ would refuse with every event posted beside it.
var ErrUnknownProvider = errors.New("no provider HQ takes events from")

// ErrOutOfBounds is an event whose text the contract's InboundArrival refuses.
var ErrOutOfBounds = errors.New("outside the contract's bounds")

// arrivalText is one text an event carries, and the contract's bound on its
// length in characters. The contract sets no floor on a request's text, since
// a secret struck from it only shortens it.
type arrivalText struct {
	member string
	max    int
	of     func(InboundArrival) string
}

func boundedText(member string, of func(InboundArrival) string) arrivalText {
	return arrivalText{member, api.MustLimit("InboundArrival", "properties", member, "maxLength"), of}
}

var arrivalTexts = []arrivalText{
	boundedText("event", func(e InboundArrival) string { return e.Event }),
	boundedText("subject", func(e InboundArrival) string { return e.Subject }),
	boundedText("delivery_id", func(e InboundArrival) string { return e.DeliveryID }),
	boundedText("about", func(e InboundArrival) string { return e.About }),
	boundedText("said_at", func(e InboundArrival) string { return e.SaidAt }),
	boundedText("token", func(e InboundArrival) string { return e.Token }),
}

// The contract's bounds on a fact: how many values, and each field's and
// value's length.
var (
	factValues = api.MustLimit("InboundArrival", "properties", "fact", "maxProperties")
	factField  = api.MustLimit("InboundArrival", "properties", "fact", "propertyNames", "maxLength")
	factValue  = api.MustLimit("InboundArrival", "properties", "fact", "additionalProperties", "maxLength")
)

// ReadArrival is one event as the contract's InboundArrival holds it: no
// member it does not name, a provider HQ declares, and each text within its
// bounds. Every reader passes each event through it, so one out of bounds is
// dropped alone and never makes HQ refuse the batch beside it.
func ReadArrival(data []byte) (InboundArrival, error) {
	var event InboundArrival
	if err := jsonv2.Unmarshal(data, &event, jsonv2.RejectUnknownMembers(true)); err != nil {
		return event, err
	}
	if !event.Provider.Valid() {
		return event, fmt.Errorf("%q: %w", event.Provider, ErrUnknownProvider)
	}
	for _, text := range arrivalTexts {
		if length := utf8.RuneCountInString(text.of(event)); length > text.max {
			return event, fmt.Errorf("%s of %d characters: %w", text.member, length, ErrOutOfBounds)
		}
	}
	if len(event.Fact) > factValues {
		return event, fmt.Errorf("a fact of %d values: %w", len(event.Fact), ErrOutOfBounds)
	}
	for field, value := range event.Fact {
		if utf8.RuneCountInString(field) > factField || utf8.RuneCountInString(value) > factValue {
			return event, fmt.Errorf("fact %.64q out of its bounds: %w", field, ErrOutOfBounds)
		}
	}
	return event, nil
}
