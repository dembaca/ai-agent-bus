package homes

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"sync"
	"time"
)

// The Mattermost side of the directory's homes (#318, ADR-023 points 4 and
// 6), carried out by the Keeper:
//
//   - A new home bound to mattermost without a chat id: the bridge makes a
//     private channel of the binding's name with the admin token, joins its
//     own bot, adds the home's people who have a chat account (asked of the
//     login service, mapped by the account records) and reports the id to the
//     login service, which writes chat_ids once. A channel of that name the
//     bridge did not make is never taken over: the home waits, and the log
//     names the clash once.
//   - A halt: one line in the channel saying who halted it and why; the home's
//     mandate ends. Nothing is carried until the lift, which gets a line too.
//   - A retirement: the mandate ends, a line, and the channel is archived.
//   - A binding dropped: the mandate ends.
//
// What it did is noted per home in the bridge's bucket (Note), so
// a restart repeats nothing.

// Admin is what the admin token does in Mattermost.
type Admin interface {
	HomeChannel(ctx context.Context, name string) (id string, found bool, err error)
	CreatePrivateChannel(ctx context.Context, name, display string) (string, error)
	AddMember(ctx context.Context, channelID, userID string) error
	ArchiveChannel(ctx context.Context, channelID string) error
}

// Poster writes a line in a channel as the bridge bot.
type Poster interface {
	Create(ctx context.Context, channelID, text, rootID string, props map[string]any) (string, error)
}

// LoginService is the login service's two requests for the bridge.
type LoginService interface {
	ReportChatID(ctx context.Context, home, id string) error
	People(ctx context.Context, home string) ([]string, error) // the owner and the members, as anchors
}

// Accounts maps an anchor to the Mattermost user id its account record binds
// ("" when none or more than one, inbound.Accounts.Owner).
type Accounts interface {
	Owner(anchor string) string
	CaughtUp() bool
}

// Note is what the bridge did for a home: the Mattermost channel it made for
// it (never one it did not make), and the state whose effects it carried out
// last, with the act's time, so a restart posts no line twice and archives
// nothing twice.
type Note struct {
	Made     string `json:"made,omitempty"`
	State    string `json:"state,omitempty"`
	At       int64  `json:"at,omitempty"`
	Archived bool   `json:"archived,omitempty"` // a retired home's channel is archived
}

// Notes keep what the keeper did per home (store.KV, key h.<home>).
type Notes interface {
	HomeNote(ctx context.Context, home string) (Note, bool, error)
	SetHomeNote(ctx context.Context, home string, n Note) error
}

// Mandates end a channel's mandate (ADR-023 point 6); nil while the slash
// commands are off, where no mandate is kept.
type Mandates interface {
	EndMandate(channelID string) error
}

// Keeper carries out the directory's homes in Mattermost.
type Keeper struct {
	Set      *Set
	Admin    Admin // nil without the admin token: no channel is made, nothing archived
	Bot      Poster
	BotID    string // the bridge bot's user id, joined to a channel it makes
	Dir      LoginService
	Accounts Accounts
	Notes    Notes
	Mandates Mandates
	Log      *slog.Logger
	Every    time.Duration // the retry of what failed; default a minute

	mu     sync.Mutex
	warned map[string]string // home -> the last warning, logged once
}

// Run follows the records until ctx ends: at each change and every Every.
func (k *Keeper) Run(ctx context.Context) {
	every := k.Every
	if every <= 0 {
		every = time.Minute
	}
	tick := time.NewTicker(every)
	defer tick.Stop()
	watch := k.Set.Watch()
	for {
		k.Once(ctx)
		select {
		case <-ctx.Done():
			return
		case <-watch:
		case <-tick.C:
		}
	}
}

// Once goes over every record once.
func (k *Keeper) Once(ctx context.Context) {
	if !k.Set.CaughtUp() {
		return
	}
	for home, rec := range k.Set.Records() {
		if ctx.Err() != nil {
			return
		}
		if err := k.one(ctx, home, rec); err != nil {
			k.warn(home, err.Error())
		}
	}
}

// warn logs a home's trouble once until it changes.
func (k *Keeper) warn(home, msg string) {
	k.mu.Lock()
	defer k.mu.Unlock()
	if k.warned == nil {
		k.warned = map[string]string{}
	}
	if k.warned[home] == msg {
		return
	}
	k.warned[home] = msg
	k.Log.Warn("homes: "+msg, "home", home)
}

// unbound is the keeper's own state of a home whose binding to mattermost
// was dropped.
const unbound = "unbound"

func (k *Keeper) one(ctx context.Context, home string, rec Record) error {
	if !k.Set.Wants(home) {
		return nil
	}
	note, had, err := k.Notes.HomeNote(ctx, home)
	if err != nil {
		return fmt.Errorf("the note cannot be read: %w", err)
	}
	if !had && !rec.Bound() {
		return nil // a home that lives on NATS alone, never the bridge's
	}
	state := rec.State
	if state == Active && !rec.Bound() {
		state = unbound
	}
	if state == note.State && rec.At == note.At {
		return k.pending(ctx, home, rec, &note)
	}
	if err := k.effects(ctx, home, state, rec, note); err != nil {
		return err
	}
	note.State, note.At, note.Archived = state, rec.At, false
	if err := k.Notes.SetHomeNote(ctx, home, note); err != nil {
		return fmt.Errorf("the note cannot be written: %w", err)
	}
	return k.pending(ctx, home, rec, &note)
}

// pending is what a home's state still needs once its lines are out: a new
// bound home its channel, a retired one the archiving.
func (k *Keeper) pending(ctx context.Context, home string, rec Record, note *Note) error {
	switch {
	case note.State == Active && rec.ChatID() == "" && !k.Set.IsPinned():
		// pinned homes keep their channels found by name, as before
		return k.provision(ctx, home, rec, note)
	case note.State == Retired && !note.Archived:
		cid := k.channel(ctx, home, *note)
		if cid == "" || k.Admin == nil {
			return nil
		}
		if err := k.Admin.ArchiveChannel(ctx, cid); err != nil {
			return fmt.Errorf("the retired home's channel is not archived: %w", err)
		}
		note.Archived = true
		k.Log.Info("homes: a retired home's channel archived", "home", home, "channel", cid)
		return k.Notes.SetHomeNote(ctx, home, *note)
	}
	return nil
}

// channel is the home's Mattermost channel: the directory's, the one found by
// name in pinned mode, or the one the bridge made; "" when none is known.
func (k *Keeper) channel(ctx context.Context, home string, note Note) string {
	if id := k.Set.KnownChannel(ctx, home); id != "" {
		return id
	}
	return note.Made
}

// provision makes a new home's channel (ADR-023 point 4).
func (k *Keeper) provision(ctx context.Context, home string, rec Record, note *Note) error {
	if k.Admin == nil {
		return errors.New("bound to mattermost without a chat id, and the bridge has no admin token " +
			"(CB_BRIDGE_MM_ADMIN_TOKEN_FILE) to make its channel")
	}
	if !k.Accounts.CaughtUp() {
		return nil // the people are mapped by the account records: wait for them
	}
	id := note.Made
	if id == "" {
		other, found, err := k.Admin.HomeChannel(ctx, rec.ChatName())
		if err != nil {
			return err
		}
		if found {
			return fmt.Errorf("a Mattermost channel %q (%s) exists that the bridge did not make; the home "+
				"waits until an administrator sets its id (authd dir chat-id) or that channel is renamed",
				rec.ChatName(), other)
		}
		if id, err = k.Admin.CreatePrivateChannel(ctx, rec.ChatName(), home); err != nil {
			return err
		}
		note.Made = id
		if err := k.Notes.SetHomeNote(ctx, home, *note); err != nil {
			return fmt.Errorf("the note of the channel made (%s) cannot be written: %w", id, err)
		}
		k.Log.Info("homes: a private channel made for a new home", "home", home, "channel", id)
	}
	added, err := k.join(ctx, home, id)
	if err != nil {
		return err
	}
	if err := k.Dir.ReportChatID(ctx, home, id); err != nil {
		return fmt.Errorf("the channel's id is not reported: %w", err)
	}
	k.Log.Info("homes: the channel's id reported to the login service", "home", home, "channel", id,
		"people", added)
	return nil
}

// join adds the bridge bot and the home's people who have a chat account;
// it only adds, never removes (ADR-016 decision 5).
func (k *Keeper) join(ctx context.Context, home, channelID string) (int, error) {
	if err := k.Admin.AddMember(ctx, channelID, k.BotID); err != nil {
		return 0, fmt.Errorf("the bridge bot is not joined: %w", err)
	}
	people, err := k.Dir.People(ctx, home)
	if err != nil {
		return 0, fmt.Errorf("the home's people are not read: %w", err)
	}
	added := 0
	for _, anchor := range people {
		uid := k.Accounts.Owner(anchor)
		if uid == "" {
			continue
		}
		if err := k.Admin.AddMember(ctx, channelID, uid); err != nil {
			return added, err
		}
		added++
	}
	return added, nil
}

// line posts as the bridge bot; a line that fails is logged, never retried:
// it is a notice, the state's effects do not wait for it.
func (k *Keeper) line(ctx context.Context, home, channelID, text string) {
	if channelID == "" || k.Bot == nil {
		return
	}
	if _, err := k.Bot.Create(ctx, channelID, text, "", nil); err != nil {
		k.Log.Warn("homes: the line was not posted", "home", home, "error", err)
	}
}

func (k *Keeper) endMandate(channelID string) error {
	if channelID == "" || k.Mandates == nil {
		return nil
	}
	if err := k.Mandates.EndMandate(channelID); err != nil {
		return fmt.Errorf("the mandate is not ended: %w", err)
	}
	return nil
}

func byWhom(by string) string {
	if by == "admin" {
		return "an administrator"
	}
	return "its owner"
}

func haltLine(rec Record) string {
	text := "This home is halted by " + byWhom(rec.By)
	if rec.Why != "" {
		text += ": " + rec.Why
	}
	return text + ". Nothing is carried between NATS and Mattermost until the halt is lifted."
}

// effects carries out a new state once: its line, the mandate's end.
func (k *Keeper) effects(ctx context.Context, home, state string, rec Record, note Note) error {
	cid := k.channel(ctx, home, note)
	switch state {
	case Active:
		if note.State == Halted && cid != "" {
			k.line(ctx, home, cid, "The halt is lifted: this home is carried between NATS and Mattermost again.")
		}
	case Halted:
		k.line(ctx, home, cid, haltLine(rec))
		if err := k.endMandate(cid); err != nil {
			return err
		}
	case Retired:
		if err := k.endMandate(cid); err != nil {
			return err
		}
		k.line(ctx, home, cid, "This home is retired by "+byWhom(rec.By)+
			". Its channel is archived; its posts stay readable.")
	case unbound:
		if err := k.endMandate(cid); err != nil {
			return err
		}
	}
	return nil
}
