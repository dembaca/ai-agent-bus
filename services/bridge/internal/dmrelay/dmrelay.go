// Package dmrelay is the bridge's DM relay (#460, RT-6.46): a session without
// a Mattermost bot asks the bridge, on <req>.dm.<agent>, to DM an agent that
// reads no NATS DM lane (an older plugin, or no NATS side at all). The bridge
// posts the DM in Mattermost with the sender's OWN bot (agentbots, RT-6.44),
// never the bridge bot, into the direct channel between that bot and the
// recipient's bot, and for Lifetime after the agent's last relay into that
// channel it polls the channel with the same bot and carries the recipient
// bot's posts back on <bus>.relay.dm.<agent>.<Mattermost user id>, a subject
// only the bridge's NATS user may publish.
//
// The payload, strict JSON (unknown fields and trailing data refused):
//
//	{"to": "<Mattermost username>", "text": "<string>", "props": {"<prefix>key": <scalar>, ...}}
//	  -> {"v": 1, "post": "<Mattermost post id>", "channel": "<direct channel id>"}
//
// Who may be reached: a bot account only. A person is refused (people are
// asked with ask_human), and so are the bridge bot and the bridge's own agent
// bots (`<bot prefix><name>`): neither reads DMs, and an agent with such a bot
// reads its DMs over NATS. Nothing the relay carries approves anything: it is
// a bot's post, never a person's.
//
// A carried reply, one JSON message per post:
//
//	{"v": 1, "mm": "<post id>", "root": "<root id or "">", "text": "<message>",
//	 "files": <count>, "at": <create_at ms>, "from": "<recipient's username>",
//	 "description": "<its bot description, as the registrar bound it>"}
//
// The description is carried as read, so the MCP server judges the bot's
// owner with its own rule (profile.owner, ADR-003). Any other author in the
// channel, the sender's own bot included, is not carried.
package dmrelay

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"regexp"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"github.com/dembaca/ai-agent-bus/services/bridge/internal/mirror"
	"github.com/dembaca/ai-agent-bus/services/bridge/internal/mm"
	"github.com/dembaca/ai-agent-bus/services/bridge/internal/requests"
)

// The bounds.
const (
	// MaxText is Mattermost's own limit on a post, so a relay never fails after
	// a send the session made over NATS with the same text.
	MaxText = 16383
	// MaxDescription bounds the description a carried reply names.
	MaxDescription = 1024
	// PerMinute is how many DMs one agent may relay in a sliding minute.
	PerMinute = 30
	// PerAgent and Total bound the direct channels polled at once.
	PerAgent = 64
	Total    = 1024
	// Lifetime is how long after the agent's last relay into a channel the
	// replies there are carried.
	Lifetime = 24 * time.Hour
	// the poll: every FastEvery in the FastFor after the last relay, then SlowEvery
	FastEvery = 2 * time.Second
	FastFor   = 10 * time.Minute
	SlowEvery = 30 * time.Second
	// doneKeep is how long a request id's answer is kept, so a client's resend
	// posts nothing twice.
	doneKeep   = 10 * time.Minute
	clockSlack = time.Minute
	logEvery   = time.Minute
	rateWindow = time.Minute
	seenMax    = 4096
)

// usernameRE is a Mattermost username.
var usernameRE = regexp.MustCompile(`^[a-z0-9][a-z0-9._-]{0,63}$`)

// Poster is what the relay does in Mattermost as the agent's own bot
// (mm.Client).
type Poster interface {
	UserByName(ctx context.Context, username string) (mm.User, error)
	DirectChannel(ctx context.Context, otherUserID string) (string, error)
	Create(ctx context.Context, channelID, text, rootID string, props map[string]any) (string, error)
	PostByID(ctx context.Context, postID string) (mm.Post, error)
	PostsSince(ctx context.Context, channelID string, since int64) ([]mm.Post, error)
}

// Bots gives an agent's own bot, nil while it has none (agentbots.Bots.Own).
type Bots interface {
	Own(ctx context.Context, agent string) Poster
}

// Publisher publishes and returns once the server took the message
// (inbound.Confirmed).
type Publisher interface {
	Publish(subject string, data []byte) error
}

// Handler answers the DM relay requests and carries the replies.
type Handler struct {
	Log         *slog.Logger
	Bots        Bots   // nil: every request is refused (no agents' own bots)
	BridgeBotID string // the bridge bot's user id: never a recipient
	BotPrefix   string // the agents' own bots' username prefix: never a recipient
	PropsPrefix string // the bus's props prefix: the only props a DM carries
	Publisher   Publisher
	BusPrefix   string           // "bus"
	Now         func() time.Time // time.Now when nil
	Tick        time.Duration    // how often Run looks for due polls; 1 s when zero

	mu     sync.Mutex
	relays map[rkey]*relay
	done   map[string]done
	rates  map[string][]time.Time
	logged map[string]time.Time
}

type rkey struct{ agent, dm string }

type relay struct {
	poster           Poster
	other, otherName string
	description      string
	since            int64 // ms: the first relayed post's create_at
	last, next       time.Time
	seen             map[string]bool
}

type done struct {
	agent, post, dm string
	at              time.Time
}

type payload struct {
	To    string         `json:"to"`
	Text  string         `json:"text"`
	Props map[string]any `json:"props"`
}

func (h *Handler) now() time.Time {
	if h.Now != nil {
		return h.Now()
	}
	return time.Now()
}

// warn logs at most one line per key a minute.
func (h *Handler) warn(k, msg string, args ...any) {
	h.mu.Lock()
	now := h.now()
	if last, ok := h.logged[k]; ok && now.Sub(last) < logEvery {
		h.mu.Unlock()
		return
	}
	if h.logged == nil || len(h.logged) > 1024 {
		h.logged = map[string]time.Time{}
	}
	h.logged[k] = now
	h.mu.Unlock()
	h.Log.Warn(msg, args...)
}

// Piece answers one DM relay request of agent (the subject's last token).
func (h *Handler) Piece(ctx context.Context, agent string, req requests.Request) ([]requests.Reply, error) {
	var p payload
	dec := json.NewDecoder(bytes.NewReader(req.Payload))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&p); err != nil || dec.More() {
		return nil, errors.New(`a DM relay's payload is {"to","text","props"}`)
	}
	to := strings.ToLower(strings.TrimPrefix(strings.TrimSpace(p.To), "@"))
	if !usernameRE.MatchString(to) {
		return nil, errors.New("to is no Mattermost username")
	}
	body, err := text(p.Text)
	if err != nil {
		return nil, err
	}
	props, err := h.props(p.Props)
	if err != nil {
		return nil, err
	}
	if h.BotPrefix != "" && strings.HasPrefix(to, strings.ToLower(h.BotPrefix)) {
		return nil, fmt.Errorf("@%s is the bridge's bot of an agent over NATS: DM that agent by its NATS name", to)
	}
	if got, ok := h.answered(agent, req.Request); ok {
		return result(got.post, got.dm)
	}
	if err := h.rate(agent); err != nil {
		return nil, err
	}
	var poster Poster
	if h.Bots != nil {
		poster = h.Bots.Own(ctx, agent)
	}
	if poster == nil {
		return nil, errors.New("you have no Mattermost bot of your own: mention it in its home")
	}
	u, err := poster.UserByName(ctx, to)
	switch {
	case errors.Is(err, mm.ErrNoSuchUser):
		return nil, fmt.Errorf("no Mattermost user @%s", to)
	case err != nil:
		return nil, fmt.Errorf("the recipient was not read: %w", err)
	case u.Deactivated:
		return nil, fmt.Errorf("@%s is deactivated", to)
	case !u.IsBot:
		return nil, fmt.Errorf("@%s is a person: ask people with ask_human", to)
	case h.BridgeBotID != "" && u.ID == h.BridgeBotID:
		return nil, errors.New("the bridge bot reads no DMs")
	}
	k := rkey{agent, ""}
	dm, err := poster.DirectChannel(ctx, u.ID)
	if err != nil {
		return nil, fmt.Errorf("the direct channel: %w", err)
	}
	k.dm = dm
	if err := h.room(k); err != nil {
		return nil, err
	}
	post, err := poster.Create(ctx, dm, body, "", props)
	if err != nil {
		return nil, fmt.Errorf("the post: %w", err)
	}
	createAt := h.now().Add(-clockSlack).UnixMilli()
	if got, err := poster.PostByID(ctx, post); err == nil && got.CreateAt > 0 {
		createAt = got.CreateAt
	} else {
		// The DM is out: an error now would leave its replies uncarried. The
		// bridge's clock less a minute bounds the poll instead.
		h.warn("time "+agent, "dmrelay: the DM's time was not read; polling from the bridge's clock", "error", err)
	}
	h.register(k, poster, u, post, createAt, req.Request)
	h.Log.Info("dmrelay: a DM was relayed", "agent", agent, "to", to, "post", post)
	return result(post, dm)
}

func result(post, dm string) ([]requests.Reply, error) {
	out, err := json.Marshal(struct {
		V       int    `json:"v"`
		Post    string `json:"post"`
		Channel string `json:"channel"`
	}{1, post, dm})
	if err != nil {
		return nil, err
	}
	return []requests.Reply{{Result: out}}, nil
}

// text checks and defuses the DM's text.
func text(s string) (string, error) {
	if !utf8.ValidString(s) {
		return "", errors.New("text is not valid UTF-8")
	}
	if strings.TrimSpace(s) == "" {
		return "", errors.New("text is empty")
	}
	if utf8.RuneCountInString(s) > MaxText {
		return "", fmt.Errorf("text is longer than %d characters", MaxText)
	}
	return mirror.DefuseMentions(s), nil
}

// props keeps the sender's props as the mirror does: keys with the bus's
// prefix and scalar values, never one the bridge sets itself; a key without
// the prefix or a value that is no scalar is refused, and so are too many
// bytes.
func (h *Handler) props(in map[string]any) (map[string]any, error) {
	if len(in) == 0 {
		return nil, nil
	}
	if h.PropsPrefix == "" {
		return nil, errors.New("this bridge carries no props")
	}
	out := map[string]any{}
	for k, v := range in {
		if !strings.HasPrefix(k, h.PropsPrefix) {
			return nil, fmt.Errorf("props key %q does not start with %s", k, h.PropsPrefix)
		}
		switch strings.TrimPrefix(k, h.PropsPrefix) {
		case "system", "nats_id", "shown_as", "nats_root":
			return nil, fmt.Errorf("props key %q is the bridge's own", k)
		}
		switch v.(type) {
		case string, bool, float64:
		default:
			return nil, fmt.Errorf("props key %q is no scalar", k)
		}
		out[k] = v
	}
	if raw, err := json.Marshal(out); err != nil || len(raw) > mirror.MaxProps {
		return nil, fmt.Errorf("props are longer than %d bytes", mirror.MaxProps)
	}
	return out, nil
}

// answered is the answer already given to this request id of this agent.
func (h *Handler) answered(agent, request string) (done, bool) {
	h.mu.Lock()
	defer h.mu.Unlock()
	now := h.now()
	for id, d := range h.done {
		if now.Sub(d.at) >= doneKeep {
			delete(h.done, id)
		}
	}
	d, ok := h.done[request]
	return d, ok && d.agent == agent
}

// rate takes one DM of the agent's minute.
func (h *Handler) rate(agent string) error {
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.rates == nil || len(h.rates) > 1024 {
		h.rates = map[string][]time.Time{}
	}
	now := h.now()
	var kept []time.Time
	for _, t := range h.rates[agent] {
		if now.Sub(t) < rateWindow {
			kept = append(kept, t)
		}
	}
	if len(kept) >= PerMinute {
		h.rates[agent] = kept
		return errors.New("too many DMs; try again in a minute")
	}
	h.rates[agent] = append(kept, now)
	return nil
}

// room says whether one more channel may be polled for the agent; a channel
// polled already always may.
func (h *Handler) room(k rkey) error {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.expireLocked()
	if _, ok := h.relays[k]; ok {
		return nil
	}
	n := 0
	for o := range h.relays {
		if o.agent == k.agent {
			n++
		}
	}
	switch {
	case n >= PerAgent:
		return errors.New("too many open DM channels of this agent")
	case len(h.relays) >= Total:
		return errors.New("too many open DM channels")
	}
	return nil
}

// register starts or renews the poll of the channel and keeps the answer.
func (h *Handler) register(k rkey, poster Poster, u mm.User, post string, createAt int64, request string) {
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.relays == nil {
		h.relays = map[rkey]*relay{}
	}
	if h.done == nil {
		h.done = map[string]done{}
	}
	now := h.now()
	r := h.relays[k]
	if r == nil {
		r = &relay{since: createAt, seen: map[string]bool{}}
		h.relays[k] = r
	}
	r.poster, r.other, r.otherName = poster, u.ID, u.Username
	r.description = bounded(u.Description, MaxDescription)
	r.last, r.next = now, now
	if len(r.seen) >= seenMax {
		r.seen = map[string]bool{}
		r.since = createAt
	}
	r.seen[post] = true
	h.done[request] = done{agent: k.agent, post: post, dm: k.dm, at: now}
}

// expireLocked forgets the channels whose last relay is Lifetime ago.
func (h *Handler) expireLocked() {
	now := h.now()
	for k, r := range h.relays {
		if now.Sub(r.last) >= Lifetime {
			delete(h.relays, k)
		}
	}
}

func bounded(s string, max int) string {
	if utf8.RuneCountInString(s) <= max {
		return s
	}
	return string([]rune(s)[:max])
}
