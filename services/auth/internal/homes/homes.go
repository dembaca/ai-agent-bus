// Package homes tells the bridge which homes there are and what state they
// are in (#318, ADR-016 point 4, ADR-023, RT-6.50 step 8). The bridge holds no
// right on the channel directory, so the login service, which writes it,
// publishes one record per channel on `<presence>.home.<channel>.v1` (only
// this service may publish there, and only the bridge's consumer reads it),
// keeps the bridge's consumer `bridge_<home>` of every open home bound to
// Mattermost, and answers the bridge's two requests: a home's people
// (`bridge.members.mattermost.<home>`) and the chat id of a channel the bridge
// made (`bridge.chatid.mattermost.<home>`), which only the bridge's user may
// publish.
package homes

import (
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"time"

	"github.com/dembaca/choirbus/services/auth/internal/directory"
)

// Record is `<presence>.home.<channel>.v1`, one per channel of the directory,
// bound or not. State is "active", "halted" or "retired" (a retirement wins
// over a halt); By "owner" or "admin", "" while active; Why a halt's reason
// (at most 200 characters, the admin API's limit), "" for none, for a
// retirement and while active; At the act's time in Unix seconds, 0 while
// active or when the record holds none. Bindings and ChatIDs are {} when the
// channel has none. IAT is when this service wrote it. It names no person:
// the people come by request (Members), since a PRESENCE message holds at
// most 4096 bytes.
type Record struct {
	V        int               `json:"v"`
	Channel  string            `json:"channel"`
	State    string            `json:"state"`
	By       string            `json:"by"`
	Why      string            `json:"why"`
	At       int64             `json:"at"`
	Public   bool              `json:"public"`
	Bindings map[string]string `json:"bindings"`
	ChatIDs  map[string]string `json:"chat_ids"`
	IAT      int64             `json:"iat"`
	// Agents are the home's agent settings a person set (ADR-029), omitted
	// while none is set; the bridge signs its records from them.
	Agents *RecordAgents `json:"agents,omitempty"`
}

// RecordAgents are the three settings with who set each: By the person's
// username, ByAnchor their anchor (the bridge's `hu:<anchor>`), At the act's
// time in Unix milliseconds.
type RecordAgents struct {
	AskMode *RecordAskMode `json:"ask_mode,omitempty"`
	Mandate *RecordMandate `json:"mandate,omitempty"`
	Debug   *RecordDebug   `json:"debug,omitempty"`
}

// RecordAskMode is "direct" or "coordinator".
type RecordAskMode struct {
	Mode     string `json:"mode"`
	By       string `json:"by"`
	ByAnchor string `json:"by_anchor"`
	At       int64  `json:"at"`
}

// RecordMandate: Home is the channel whose 👑 holds it, Until "" or
// YYYY-MM-DD as written, Note at most 200 characters.
type RecordMandate struct {
	Home     string `json:"home"`
	Until    string `json:"until"`
	Note     string `json:"note"`
	By       string `json:"by"`
	ByAnchor string `json:"by_anchor"`
	At       int64  `json:"at"`
}

// RecordDebug: Categories in canonical order, UntilMs when it ends in Unix
// milliseconds.
type RecordDebug struct {
	Categories []string `json:"categories"`
	UntilMs    int64    `json:"until_ms"`
	By         string   `json:"by"`
	ByAnchor   string   `json:"by_anchor"`
	At         int64    `json:"at"`
}

// agentsOf is the record's settings; nil while the channel has none.
func agentsOf(a *directory.Agents) *RecordAgents {
	if a.Empty() {
		return nil
	}
	out := &RecordAgents{}
	if a.AskMode != "" && a.AskModeBy != nil {
		s := a.AskModeBy
		out.AskMode = &RecordAskMode{Mode: a.AskMode, By: s.By, ByAnchor: s.ByAnchor, At: s.At.UnixMilli()}
	}
	if m := a.Mandate; m != nil {
		out.Mandate = &RecordMandate{Home: m.Home, Until: m.Until, Note: m.Note, By: m.By, ByAnchor: m.ByAnchor, At: m.At.UnixMilli()}
	}
	if d := a.Debug; d != nil {
		out.Debug = &RecordDebug{Categories: d.Categories, UntilMs: d.Until.UnixMilli(), By: d.By, ByAnchor: d.ByAnchor, At: d.At.UnixMilli()}
	}
	return out
}

// State is a channel's state as both records name it (the bridge's home
// record and the agent's home state record): "active", "halted" or
// "retired", and for a closed one who closed it ("owner" or "admin"), the
// halt's reason and the act's time in Unix seconds (0 when it holds none).
func State(c directory.Channel) (state, by, why string, at int64) {
	closed, ok := c.Closed()
	if !ok {
		return "active", "", "", 0
	}
	state, by, at = closed.Words()
	return state, by, closed.ClampedWhy(), at
}

// RecordOf is the channel's home record at now.
func RecordOf(c directory.Channel, now time.Time) Record {
	r := Record{V: 1, Channel: c.Name, Public: c.Public, Bindings: map[string]string{}, ChatIDs: map[string]string{},
		IAT: now.Unix()}
	r.State, r.By, r.Why, r.At = State(c)
	r.Agents = agentsOf(c.Agents)
	for k, v := range c.Bindings {
		r.Bindings[k] = v
	}
	for k, v := range c.ChatIDs {
		r.ChatIDs[k] = v
	}
	return r
}

// Carried says whether the bridge carries the channel: bound to Mattermost and
// neither halted nor retired.
func Carried(c directory.Channel) bool {
	_, closed := c.Closed()
	return c.Bindings["mattermost"] != "" && !closed
}

// Publisher publishes one record (callout.NATSPlanB: flushed within ctx).
type Publisher interface {
	Publish(ctx context.Context, subject string, body []byte) error
}

// Rooms keeps the bridge's consumer of a home (consumers.Manager).
type Rooms interface {
	EnsureBridgeHome(ctx context.Context, home string) error
	DropBridgeHome(ctx context.Context, home string) error
}

// Source is the directory as the watcher reads it (directory.Store).
type Source interface {
	WatchChannels(ctx context.Context) (<-chan directory.Channel, error)
	ListChannels(ctx context.Context) ([]directory.Channel, error)
}

// Watcher follows the directory: each channel record written goes out as its
// home record and its bridge consumer is kept; every Every all of them again,
// so a record lost to a failed publish, or aged out of PRESENCE (24 hours),
// comes back, and a consumer removed by hand is made again.
type Watcher struct {
	Source   Source
	Pub      Publisher
	Rooms    Rooms // nil: no bridge consumers are kept
	Presence string
	Log      *slog.Logger
	Now      func() time.Time
	Every    time.Duration // the full pass; 0: DefaultEvery
	Retry    time.Duration // a broken watch is made again after it; 0: DefaultRetry
}

// Defaults.
const (
	DefaultEvery = time.Hour
	DefaultRetry = 10 * time.Second
	// opTimeout bounds one channel's publish and consumer step.
	opTimeout = 10 * time.Second
)

// Subject is the channel's home record subject.
func (w *Watcher) Subject(channel string) string {
	return w.Presence + ".home." + channel + ".v1"
}

// Run follows the directory until ctx ends: the watch first, then the full
// pass, so no write falls between the two; a broken watch is made again and
// followed by a full pass.
func (w *Watcher) Run(ctx context.Context) {
	every, retry := w.Every, w.Retry
	if every <= 0 {
		every = DefaultEvery
	}
	if retry <= 0 {
		retry = DefaultRetry
	}
	tick := time.NewTicker(every)
	defer tick.Stop()
	for ctx.Err() == nil {
		updates, err := w.Source.WatchChannels(ctx)
		if err != nil {
			w.Log.Warn("homes", "event", "directory not watched", "reason", err.Error())
			if !sleep(ctx, retry) {
				return
			}
			continue
		}
		w.Pass(ctx)
		w.follow(ctx, updates, tick.C)
		if !sleep(ctx, retry) {
			return
		}
	}
}

// follow applies each update until the watch breaks or ctx ends, and the full
// pass at every tick.
func (w *Watcher) follow(ctx context.Context, updates <-chan directory.Channel, tick <-chan time.Time) {
	for {
		select {
		case <-ctx.Done():
			return
		case <-tick:
			w.Pass(ctx)
		case c, ok := <-updates:
			if !ok {
				w.Log.Warn("homes", "event", "directory watch ended", "reason", "made again")
				return
			}
			w.Apply(ctx, c)
		}
	}
}

// Pass applies every channel of the directory; a listing that fails is a
// warning, the next pass tries again.
func (w *Watcher) Pass(ctx context.Context) {
	all, err := w.Source.ListChannels(ctx)
	if err != nil {
		w.Log.Warn("homes", "event", "channels not listed", "reason", err.Error())
		return
	}
	for _, c := range all {
		if ctx.Err() != nil {
			return
		}
		w.Apply(ctx, c)
	}
}

// Apply publishes the channel's home record and keeps its bridge consumer.
// Each failure is a warning: the next write or pass tries again.
func (w *Watcher) Apply(ctx context.Context, c directory.Channel) {
	now := time.Now
	if w.Now != nil {
		now = w.Now
	}
	octx, cancel := context.WithTimeout(ctx, opTimeout)
	defer cancel()
	body, err := encodeRecord(RecordOf(c, now()))
	if err == nil {
		err = w.Pub.Publish(octx, w.Subject(c.Name), body)
	}
	if err != nil {
		w.Log.Warn("homes", "event", "home record not published", "channel", c.Name, "reason", err.Error())
	}
	if w.Rooms == nil {
		return
	}
	if Carried(c) {
		err = w.Rooms.EnsureBridgeHome(octx, c.Name)
	} else {
		err = w.Rooms.DropBridgeHome(octx, c.Name)
	}
	if err != nil {
		w.Log.Warn("homes", "event", "bridge consumer not kept", "channel", c.Name, "reason", err.Error())
	}
}

// MaxRecord is the PRESENCE stream's largest message: the stream drops a
// larger one without a word to a plain publish.
const MaxRecord = 4096

// errTooLarge: the record does not fit PRESENCE even without its reason.
var errTooLarge = errors.New("the home record is larger than PRESENCE's 4096 bytes")

// encodeRecord is the record's body within MaxRecord: the reason goes first,
// then a mandate's note; one still too large (bindings past the directory's own limits) is an error.
func encodeRecord(r Record) ([]byte, error) {
	body, err := json.Marshal(r)
	if err != nil || len(body) <= MaxRecord {
		return body, err
	}
	r.Why = ""
	if body, err = json.Marshal(r); err != nil || len(body) <= MaxRecord {
		return body, err
	}
	if r.Agents != nil && r.Agents.Mandate != nil {
		m := *r.Agents.Mandate
		a := *r.Agents
		m.Note, a.Mandate, r.Agents = "", &m, &a
		if body, err = json.Marshal(r); err != nil || len(body) <= MaxRecord {
			return body, err
		}
	}
	return nil, errTooLarge
}

func sleep(ctx context.Context, d time.Duration) bool {
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-ctx.Done():
		return false
	case <-t.C:
		return true
	}
}
