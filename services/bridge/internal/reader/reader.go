// Package reader reads a home's push consumer and hands its messages to the
// mirror. The consumer is not the bridge's: the operator creates it and the
// server delivers to `deliver.bridge.<home>`; the bridge only subscribes and
// acks. It holds no consumer-create and no message-next right, because a pull
// names its own reply subject — which the server checks against no publish
// permission — and a pulled message is stored again under its original subject:
// a replay of the whole home, a trusted human's "go" re-issued (RT-6.36 step 1).
package reader

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"regexp"
	"strings"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/dembaca/choirbus/services/bridge/internal/message"
	"github.com/dembaca/choirbus/services/bridge/internal/mirror"
)

// Reader mirrors one home.
type Reader struct {
	Home        string
	Deliver     string // deliver.bridge.<home>: the operator's push consumer's subject
	Stream      string // "BUS", for the ack reply's prefix
	Log         *slog.Logger
	Mirror      *mirror.Mirror
	Store       mirror.Store
	Prefix      string        // the bus prefix, "bus" unless configured
	PropsPrefix string        // the homes' MM_PROPS_PREFIX, for the message decode
	Ready       chan struct{} // closed once the subscription is active (tests wait on it)
	// Stuck is told when this home has been retrying one message for more than
	// StuckAfter, and false when it went through: the probe fails meanwhile, the
	// reader keeps trying (a revoked token is fixed, not skipped).
	Stuck      func(bool)
	StuckAfter time.Duration
}

// foldTick is how often the reader lists the console answers counted beyond a
// person's notes of a minute whose minute is over.
const foldTick = 10 * time.Second

// ConsumerName is the operator's consumer for a home: bridge_<home>, with
// anything but letters, digits, - and _ replaced.
func ConsumerName(home string) string {
	return "bridge_" + strings.Map(func(r rune) rune {
		switch {
		case r >= 'a' && r <= 'z', r >= 'A' && r <= 'Z', r >= '0' && r <= '9', r == '-', r == '_':
			return r
		default:
			return '_'
		}
	}, home)
}

// delivery says whether m is a real delivery of this home's consumer. The
// server also publishes idle heartbeats and flow-control messages to the
// delivery subject, and anyone who may publish there can put a message there;
// such a message has no $JS.ACK reply and no sequence of this stream, and it
// must not touch the position (an empty one once set it to zero, and every
// later post would be mirrored twice).
func (r *Reader) delivery(m *nats.Msg) bool {
	return m.Header.Get("Status") == "" &&
		strings.HasPrefix(m.Reply, "$JS.ACK."+r.Stream+"."+ConsumerName(r.Home)+".")
}

// Run consumes until ctx ends.
func (r *Reader) Run(ctx context.Context, nc *nats.Conn,
	channelID func(context.Context) (string, error)) error {
	ch := make(chan *nats.Msg, 256)
	// A core subscription never acks by itself: Ack is the bridge's call, after
	// the mirror is written.
	sub, err := nc.ChanSubscribe(r.Deliver, ch)
	if err != nil {
		return fmt.Errorf("reader: subscribe %s: %w", r.Deliver, err)
	}
	defer func() { _ = sub.Unsubscribe() }()
	// The subscription must be in place before the server delivers: a push
	// consumer counts a delivery with no listener as delivered.
	if err := nc.Flush(); err != nil {
		return fmt.Errorf("reader: subscribe %s: %w", r.Deliver, err)
	}
	if r.Ready != nil {
		close(r.Ready)
	}
	r.Log.Info("bridge: reading a home", "home", r.Home, "deliver", r.Deliver)
	// The console answers counted beyond a person's notes of a minute are
	// listed once that minute is over (RT-6.42 step 14), on this goroutine
	// between messages.
	tick := time.NewTicker(foldTick)
	defer tick.Stop()
	for {
		select {
		case <-ctx.Done():
			return nil
		case <-tick.C:
			if err := r.Mirror.FlushFolded(ctx, channelID); err != nil {
				r.Log.Warn("bridge: the counted console answers not listed yet", "home", r.Home, "error", err)
			}
		case m := <-ch:
			if !r.delivery(m) {
				r.Log.Warn("bridge: not a delivery, dropped", "home", r.Home, "subject", m.Subject)
				continue
			}
			if err := r.retry(ctx, m, channelID); err != nil {
				return err
			}
			if ctx.Err() != nil {
				return nil
			}
			// Ack after the mirror is written: an unacked message is delivered
			// again, and the store's position then skips what is already done.
			if err := m.Ack(); err != nil {
				r.Log.Warn("bridge: ack refused", "home", r.Home, "error", err)
			}
		}
	}
}

// retry mirrors one message; a refusal is skipped, everything else retried in
// place with a backoff, so a message never kills the home nor disappears.
func (r *Reader) retry(ctx context.Context, m *nats.Msg,
	channelID func(context.Context) (string, error)) error {
	wait := time.Second
	since := time.Now()
	stuck := false
	defer func() {
		if stuck && r.Stuck != nil {
			r.Stuck(false)
		}
	}()
	for {
		err := r.one(ctx, m, channelID)
		if err == nil {
			return nil
		}
		var refused *mirror.Refused
		if errors.As(err, &refused) {
			r.Log.Warn("bridge: refused, skipped", "home", r.Home,
				"subject", m.Subject, "error", err)
			return r.save(ctx, mustSeq(m), mirror.Post{})
		}
		if ctx.Err() != nil {
			return nil
		}
		if !stuck && r.Stuck != nil {
			after := r.StuckAfter
			if after == 0 {
				after = time.Minute
			}
			if time.Since(since) > after {
				stuck = true
				r.Stuck(true)
			}
		}
		r.Log.Error("bridge: not mirrored, retrying", "home", r.Home,
			"subject", m.Subject, "in", wait.String(), "error", err)
		select {
		case <-ctx.Done():
			return nil
		case <-time.After(wait):
		}
		if wait < 30*time.Second {
			wait *= 2
		}
	}
}

// save remembers a skipped message although the reader may be stopping.
func (r *Reader) save(ctx context.Context, seq uint64, p mirror.Post) error {
	if seq == 0 {
		// No stream sequence, nothing to remember: writing 0 would make every
		// later message look already handled.
		return nil
	}
	sctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
	defer cancel()
	return r.Store.Save(sctx, r.Home, seq, p)
}

func mustSeq(m *nats.Msg) uint64 {
	md, err := m.Metadata()
	if err != nil {
		return 0
	}
	return md.Sequence.Stream
}

func (r *Reader) one(ctx context.Context, m *nats.Msg,
	channelID func(context.Context) (string, error)) error {
	parts := strings.Split(m.Subject, ".")
	// <prefix>.ch.<home>.<sender>, <prefix>.hu.<home>.<anchor> for a person's
	// event the bridge carried itself, or <prefix>.ans.<home>.<anchor> for a
	// person's answer from the console; anything else under the consumer's
	// filter is not this home's post and must not stop the reader (a
	// sub-subject).
	switch r.kind(parts) {
	case KindPerson:
		return r.person(ctx, m, parts[3])
	case KindAnswer:
		return r.answer(ctx, m, parts[3], channelID)
	case KindChat:
	default:
		r.Log.Warn("bridge: unexpected subject skipped", "subject", m.Subject)
		return r.save(ctx, mustSeq(m), mirror.Post{})
	}
	seq := mustSeq(m)
	// The consumer delivers again what was not acked (a restart, an ack that
	// timed out): the position says what is done, so nothing is mirrored twice.
	pos, ok, err := r.Store.Position(ctx, r.Home)
	if err != nil {
		return err
	}
	if ok && seq <= pos {
		return nil
	}
	msg, err := message.Decode(m.Data, r.PropsPrefix)
	if err != nil {
		// A message this bridge cannot read is not the bridge's to fix: log it
		// and move past it, so one broken post does not stop the home.
		r.Log.Warn("bridge: unreadable message skipped", "subject", m.Subject, "error", err)
		return r.save(ctx, seq, mirror.Post{})
	}
	return r.Mirror.Handle(ctx, channelID, parts[3], seq, msg)
}

// kind is the second token of a subject <prefix>.<kind>.<home>.<sender> of
// this home, "" for any other subject. It reads the subject by homeSubject,
// which also makes the consumer's filters the FilterCheck looks for.
func (r *Reader) kind(parts []string) string {
	if len(parts) != 4 || strings.Join(parts, ".") != homeSubject(r.Prefix, parts[1], r.Home, parts[3]) {
		return ""
	}
	return parts[1]
}

// person reads a person's event the bridge carried (RT-6.42 step 6): never
// mirrored back into Mattermost (the post is already there, point 17), only
// its stream sequence is remembered with its Mattermost post, so a person's
// reply or reaction can name its `root` or `ref`, and an agent's reply or
// reaction by that sequence lands on the person's post. A bound person's
// reaction that answers an ask is kept as their last answer to it, beside a
// console answer, and its removal clears it (RT-6.42 step 14).
func (r *Reader) person(ctx context.Context, m *nats.Msg, token string) error {
	seq := mustSeq(m)
	if done, err := r.handled(ctx, seq); err != nil || done {
		return err
	}
	var body struct {
		V      int    `json:"v"`
		Kind   string `json:"kind"`
		MM     string `json:"mm"`
		MMRoot string `json:"mm_root"`
		Emoji  string `json:"emoji"`
		Ref    uint64 `json:"ref"`
	}
	err := json.Unmarshal(m.Data, &body)
	if err == nil && body.V == 1 && reacted(body.Kind) && body.Ref > 0 && mmID.MatchString(body.MM) {
		if err := r.Mirror.ChatAnswer(ctx, token, body.Ref, body.MM, mirror.ChoiceOf(body.Emoji),
			body.Kind == "reaction"); err != nil {
			return err
		}
	}
	if err != nil || body.V != 1 || body.Kind != "post" ||
		!mmID.MatchString(body.MM) || (body.MMRoot != "" && !mmID.MatchString(body.MMRoot)) {
		// a reaction, or nothing the bridge wrote: only the position moves
		return r.save(ctx, seq, mirror.Post{})
	}
	return r.save(ctx, seq, mirror.Post{ID: body.MM, RootID: body.MMRoot})
}

// reacted says a person's event kind is a reaction or its removal.
func reacted(kind string) bool { return kind == "reaction" || kind == "unreaction" }

// answer hands a person's answer from the console to the mirror, which notes
// it in the ask's thread (RT-6.42 step 14), with the stream's time.
func (r *Reader) answer(ctx context.Context, m *nats.Msg, token string,
	channelID func(context.Context) (string, error)) error {
	seq := mustSeq(m)
	if done, err := r.handled(ctx, seq); err != nil || done {
		return err
	}
	at := time.Now()
	if md, err := m.Metadata(); err == nil {
		at = md.Timestamp
	}
	return r.Mirror.ConsoleAnswer(ctx, channelID, token, seq, at, m.Data)
}

// handled says the home's position is at or past seq: a message delivered
// again (a restart, an ack that timed out) is done already.
func (r *Reader) handled(ctx context.Context, seq uint64) (bool, error) {
	pos, ok, err := r.Store.Position(ctx, r.Home)
	if err != nil {
		return false, err
	}
	return ok && seq <= pos, nil
}

// mmID is a Mattermost id: 26 characters of [a-z0-9].
var mmID = regexp.MustCompile(`^[a-z0-9]{26}$`)
