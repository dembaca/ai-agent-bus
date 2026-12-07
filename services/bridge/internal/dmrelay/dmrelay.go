// Package dmrelay is the bridge's DM relay (#460, RT-6.47): a session without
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
// bots (their description starts with agentbots.Marker): neither reads DMs, and
// an agent with such a bot reads its DMs over NATS. Nothing the relay carries approves anything: it is
// a bot's post, never a person's.
//
// A carried reply, one JSON message per post:
//
//	{"v": 1, "mm": "<post id>", "root": "<root id or "">", "text": "<message>",
//	 "files": <count>, "at": <create_at ms>, "from": "<recipient's username>",
//	 "description": "<its bot description>", "owner": "<checked owner or "">",
//	 "owner_anchor": "<the checked owner's anchor or "">", "cut": <bool>}
//
// The recipient is read again before each poll that carries something. Its
// `owner` is stated only as checked (CheckedOwner): the human Mattermost keeps
// as the bot's owner, read with the admin token, and only where the
// description's `for @…` agrees with it, as the MCP server's own check does on
// the Mattermost path (owners.decide, ADR-003); "" for anything else, so
// whoever may edit a description cannot name an owner by it. The description
// is carried as read (the trusted list a checked owner's agent states).
// `owner_anchor` names that same checked owner by the login service's anchor
// (#472): the account record that binds their Mattermost account, while it
// still logs in as its binding was proven (Anchors.Bound, RT-6.42 step 3);
// "" without a fresh binding and when no owner was checked, so the MCP
// server keeps the bot foreign in doubt.
// Any other author in the channel, the sender's own bot included, is not
// carried. A reply over MaxReply bytes is cut and marked `cut`, so it stays
// under the BUS stream's 64 KiB a message.
//
// All of it lives in the bridge's memory: a restart ends the carriage of the
// replies and the once-only memory of request ids.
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

	"github.com/dembaca/choirbus/services/bridge/internal/linkguard"
	"github.com/dembaca/choirbus/services/bridge/internal/mirror"
	"github.com/dembaca/choirbus/services/bridge/internal/mm"
	"github.com/dembaca/choirbus/services/bridge/internal/requests"
)

// The bounds.
const (
	// MaxText is Mattermost's own limit on a post, so a relay never fails after
	// a send the session made over NATS with the same text.
	MaxText = 16383
	// MaxDescription bounds the description a carried reply names.
	MaxDescription = 1024
	// MaxReply bounds one carried reply's JSON in bytes, under BUS's 64 KiB.
	MaxReply = 48 << 10
	// PerMinute is how many DMs one agent may relay in a sliding minute.
	PerMinute = 30
	// PerAgent and Total bound the direct channels polled at once.
	PerAgent = 64
	Total    = 1024
	// PerTick bounds one agent's channels read in one tick of the poll: the
	// rest stay due for the next, so one agent's many channels never hold up
	// every other agent's replies.
	PerTick = 4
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
)

// usernameRE is a Mattermost username.
var usernameRE = regexp.MustCompile(`^[a-z0-9][a-z0-9._-]{0,63}$`)

// Poster is what the relay does in Mattermost as the agent's own bot
// (mm.Client).
type Poster interface {
	Me(ctx context.Context) (string, error)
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

// Native is a bot's owner as Mattermost keeps it, for the relay's owner check:
// the human's username, lower case, and beside it the fields that bind that
// account to the person's anchor (Anchors.Bound): its Mattermost user id and
// how it logs in as Mattermost shows it now, "" where it does not.
type Native struct {
	Username    string // lower case
	UserID      string // the owner's Mattermost account
	AuthService string // how it logs in, "" when it does not
	AuthData    string // its login's data, "" when it has none
}

// Owners reads a bot's owner as Mattermost keeps it: the human's username,
// lower case, ok false when it cannot be read or is no person (a bot, a
// deactivated account, a plugin). The admin token reads it.
type Owners interface {
	NativeOwner(ctx context.Context, botID string) (native Native, ok bool)
}

// Anchors binds a Mattermost account to the person's anchor: the login
// service's account record, while the account still logs in as its binding
// was proven (inbound.Accounts.Bound, RT-6.42 step 3). "" when no fresh
// record binds the account. CaughtUp says the records were all read; no
// anchor is stated before it, so a record gone stale in a re-read after a
// NATS gap names nobody (#486 review). nil: no reply names an owner anchor.
type Anchors interface {
	Bound(userID, authService, authData string) string
	CaughtUp() bool
}

// Publisher publishes and returns once the server took the message
// (inbound.Confirmed).
type Publisher interface {
	Publish(subject string, data []byte) error
}

// Handler answers the DM relay requests and carries the replies.
type Handler struct {
	Log         *slog.Logger
	Bots        Bots    // nil: every request is refused (no agents' own bots)
	Owners      Owners  // nil: no reply names an owner (each is foreign to the MCP server)
	Anchors     Anchors // nil: no reply names an owner anchor (each is foreign under piece 4, #472)
	BridgeBotID string  // the bridge bot's user id: never a recipient
	BotMarker   string  // agentbots.Marker: a bot whose description starts with it is never a recipient
	PropsPrefix string  // the bus's props prefix: the only props a DM carries
	Publisher   Publisher
	BusPrefix   string           // "bus"
	Now         func() time.Time // time.Now when nil
	Tick        time.Duration    // how often Run looks for due polls; 1 s when zero

	mu     sync.Mutex
	relays map[rkey]*relay
	done   map[dkey]*done
	rates  map[string][]time.Time
	logged map[string]time.Time
}

type rkey struct{ agent, dm string }

type relay struct {
	poster           Poster
	bot              string // the agent's own bot's id the channel was opened with
	pending          bool   // reserved by room, not posted yet
	other, otherName string
	since            int64 // ms: the poll reads from here on; it moves with what was carried
	last, next       time.Time
	seen             map[string]int64 // post id -> create_at, pruned below since
}

// dkey is a request id of one agent: another agent's equal id is another.
type dkey struct{ agent, request string }

type done struct {
	post, dm string
	pending  bool // reserved: the first request with this id still runs
	at       time.Time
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
	d, err := h.reserve(agent, req.Request)
	if err != nil {
		return nil, err
	}
	if !d.pending {
		return result(d.post, d.dm)
	}
	post, dm, err := h.relay(ctx, agent, to, body, props)
	h.settle(dkey{agent, req.Request}, d, post, dm, err)
	if err != nil {
		return nil, err
	}
	return result(post, dm)
}

// relay posts one DM and starts or renews the poll of its channel.
func (h *Handler) relay(ctx context.Context, agent, to, body string,
	props map[string]any) (post, dm string, err error) {
	if err := h.rate(agent); err != nil {
		return "", "", err
	}
	var poster Poster
	if h.Bots != nil {
		poster = h.Bots.Own(ctx, agent)
	}
	if poster == nil {
		return "", "", errors.New("you have no Mattermost bot of your own, or it is not available now: " +
			"mention it in its home")
	}
	u, err := h.recipient(ctx, poster, to)
	if err != nil {
		return "", "", err
	}
	dm, err = poster.DirectChannel(ctx, u.ID)
	if err != nil {
		return "", "", fmt.Errorf("the direct channel: %w", err)
	}
	k := rkey{agent, dm}
	reserved, err := h.room(k)
	if err != nil {
		return "", "", err
	}
	post, err = poster.Create(ctx, dm, body, "", props)
	if err != nil {
		if reserved {
			h.release(k)
		}
		return "", "", fmt.Errorf("the post: %w", err)
	}
	createAt := h.now().Add(-clockSlack).UnixMilli()
	if got, err := poster.PostByID(ctx, post); err == nil && got.CreateAt > 0 {
		createAt = got.CreateAt
	} else {
		// The DM is out: an error now would leave its replies uncarried. The
		// bridge's clock less a minute bounds the poll instead.
		h.warn("time "+agent, "dmrelay: the DM's time was not read; polling from the bridge's clock", "error", err)
	}
	// the bot's id ends the relay when the agent's own bot changes; one not read now is
	// learnt at the first poll (pollOne), never taken as a change
	bot, err := poster.Me(ctx)
	if err != nil {
		bot = ""
	}
	h.register(k, poster, bot, u, post, createAt)
	h.Log.Info("dmrelay: a DM was relayed", "agent", agent, "to", to, "post", post)
	return post, dm, nil
}

// recipient reads `to` with the sender's own bot: a bot that is neither the
// bridge bot nor one of the bridge's agent bots, and is active.
func (h *Handler) recipient(ctx context.Context, poster Poster, to string) (mm.User, error) {
	u, err := poster.UserByName(ctx, to)
	switch {
	case errors.Is(err, mm.ErrNoSuchUser):
		return mm.User{}, fmt.Errorf("no Mattermost user @%s", to)
	case err != nil:
		return mm.User{}, fmt.Errorf("the recipient was not read: %w", err)
	case u.Deactivated:
		return mm.User{}, fmt.Errorf("@%s is deactivated", to)
	case !u.IsBot:
		return mm.User{}, fmt.Errorf("@%s is a person: ask people with ask_human", to)
	case h.BridgeBotID != "" && u.ID == h.BridgeBotID:
		return mm.User{}, errors.New("the bridge bot reads no DMs")
	case h.BotMarker != "" && strings.HasPrefix(u.Description, h.BotMarker):
		return mm.User{}, fmt.Errorf("@%s is the bridge's bot of an agent over NATS: DM that agent by its NATS name", to)
	}
	return u, nil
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
	out := mirror.DefuseMentions(linkguard.Guard(s)) // RT-6.15 step 4 (#627)
	if utf8.RuneCountInString(out) > MaxText {
		return "", fmt.Errorf("text is longer than %d characters", MaxText)
	}
	return out, nil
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

// reserve takes the agent's request id before anything is posted: a resend
// while the first still runs is told to ask again, one after it gets the same
// answer, and nothing is posted twice.
func (h *Handler) reserve(agent, request string) (*done, error) {
	h.mu.Lock()
	defer h.mu.Unlock()
	now := h.now()
	for id, d := range h.done {
		if !d.pending && now.Sub(d.at) >= doneKeep {
			delete(h.done, id)
		}
	}
	if h.done == nil {
		h.done = map[dkey]*done{}
	}
	k := dkey{agent, request}
	if d, ok := h.done[k]; ok {
		if d.pending {
			return nil, errors.New("this request is still being relayed; ask again")
		}
		return d, nil
	}
	d := &done{pending: true, at: now}
	h.done[k] = d
	return d, nil
}

// settle keeps the answer of a relayed DM, or forgets a failed one so a resend
// may try again.
func (h *Handler) settle(k dkey, d *done, post, dm string, err error) {
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.done[k] != d {
		return
	}
	if err != nil {
		delete(h.done, k)
		return
	}
	d.post, d.dm, d.pending, d.at = post, dm, false, h.now()
}

// rate takes one DM of the agent's minute.
func (h *Handler) rate(agent string) error {
	h.mu.Lock()
	defer h.mu.Unlock()
	now := h.now()
	if h.rates == nil {
		h.rates = map[string][]time.Time{}
	}
	if len(h.rates) > 1024 {
		// only the agents whose window is over go: no other agent's count is lost
		for a, ts := range h.rates {
			if len(ts) == 0 || now.Sub(ts[len(ts)-1]) >= rateWindow {
				delete(h.rates, a)
			}
		}
	}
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

// room takes a slot for the channel before anything is posted, within the
// bounds; a channel polled already always may. reserved says a new slot was
// taken (release gives it back when the post fails), so concurrent requests
// of one agent cannot pass PerAgent or Total.
func (h *Handler) room(k rkey) (reserved bool, err error) {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.expireLocked()
	if _, ok := h.relays[k]; ok {
		return false, nil
	}
	n := 0
	for o := range h.relays {
		if o.agent == k.agent {
			n++
		}
	}
	switch {
	case n >= PerAgent:
		return false, errors.New("too many open DM channels of this agent")
	case len(h.relays) >= Total:
		return false, errors.New("too many open DM channels")
	}
	if h.relays == nil {
		h.relays = map[rkey]*relay{}
	}
	h.relays[k] = &relay{pending: true, last: h.now(), seen: map[string]int64{}}
	return true, nil
}

// release gives back a slot room reserved for a post that failed.
func (h *Handler) release(k rkey) {
	h.mu.Lock()
	defer h.mu.Unlock()
	if r := h.relays[k]; r != nil && r.pending {
		delete(h.relays, k)
	}
}

// register starts or renews the poll of the channel.
func (h *Handler) register(k rkey, poster Poster, bot string, u mm.User, post string, createAt int64) {
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.relays == nil {
		h.relays = map[rkey]*relay{}
	}
	now := h.now()
	r := h.relays[k]
	if r == nil || r.pending {
		r = &relay{since: createAt, seen: map[string]int64{}}
		h.relays[k] = r
	}
	r.poster, r.bot, r.other, r.otherName = poster, bot, u.ID, u.Username
	r.last, r.next = now, now
	r.seen[post] = createAt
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

// forRE finds `for @<name>` in a bot description, lower case ("" without
// one): the registrar's binding (ADR-003), as the MCP server's profile.owner
// reads it.
var forRE = regexp.MustCompile(`(?:^|·)\s*for @([^\s·,]+)`)

// unboundRE marks a bot the registrar holds unbound to any person.
var unboundRE = regexp.MustCompile(`(?:^|·)\s*unbound\s*(?:·|$)`)

// CheckedOwner is a relayed bot's owner as the MCP server's own check would
// take it on the Mattermost path (owners.decide), but stricter: the native
// owner must be readable. "" when it is not, when the description says the
// registrar holds the bot unbound, when `for @` names someone else, or when
// the registrar wrote the description and names nobody.
func CheckedOwner(description, native string, ok bool) string {
	if !ok || native == "" {
		return ""
	}
	native = strings.ToLower(native)
	if unboundRE.MatchString(description) {
		return ""
	}
	claimed := ""
	if m := forRE.FindStringSubmatch(description); m != nil {
		claimed = strings.ToLower(m[1])
		if !usernameRE.MatchString(claimed) {
			return ""
		}
	}
	switch {
	case claimed != "" && claimed != native:
		return ""
	case claimed == "" && strings.Contains(description, "via agent-registrar"):
		return ""
	}
	return native
}
