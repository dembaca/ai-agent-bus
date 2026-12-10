package homes

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"log/slog"
	"strings"
	"sync"
	"time"
)

// The Mattermost side of the directory's homes (#318, ADR-023 points 4 and
// 6), carried out by the Keeper:
//
//   - A new home bound to mattermost without a chat id (RT-6.50 step 2): the
//     bridge notes an intent, makes a private channel of the binding's name
//     with the admin token (its purpose names the intent, so a crash between
//     the create and the note finds it again), joins its own bot, adds the
//     home's people (below) and reports the id to the login service, which
//     writes chat_ids once. A channel of that name the bridge did not make is
//     never taken over: the home waits, and the log names the clash once.
//   - The people of a carried home are added again every PeopleEvery, and at
//     once when an account becomes bound anew (AccountsChanged), never
//     removed (ADR-016 decision 5): the owner and members the login service
//     names, each by the account its record binds with the binding's proof
//     (as a person's post is bound, #266), in the team, active and no bot.
//   - A halt: one line in the channel saying who halted it and why; the home's
//     mandate ends. Nothing is carried until the lift, which gets a line too.
//   - A retirement: the mandate ends, a line, and the channel is archived.
//   - A binding dropped: the mandate ends. The last channel id known is kept
//     in the note, since a dropped binding takes the chat id with it.
//
// What it did is noted per home in the bridge's bucket (Note), so
// a restart repeats nothing.

// ChannelFacts are what the keeper reads of a channel.
type ChannelFacts struct {
	ID       string
	Purpose  string
	DeleteAt int64
}

// PersonFacts are what the keeper reads of an account with the admin token.
type PersonFacts struct {
	AuthService, AuthData string
	Deleted, Bot, InTeam  bool
}

// Admin is what the admin token does in Mattermost.
type Admin interface {
	HomeChannel(ctx context.Context, name string) (ChannelFacts, bool, error)
	CreatePrivateChannel(ctx context.Context, name, display, purpose string) (string, error)
	AddMember(ctx context.Context, channelID, userID string) error
	ArchiveChannel(ctx context.Context, channelID string) error
	Person(ctx context.Context, userID string) (PersonFacts, error)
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

// Accounts are the login service's account records (inbound.Accounts): the
// Mattermost user an anchor's record names, and the anchor an account is
// bound to while it logs in as its proof says.
type Accounts interface {
	Owner(anchor string) string
	Bound(userID, authService, authData string) string
	CaughtUp() bool
}

// Note is what the bridge did for a home: the Mattermost channel it made for
// it (never one it did not make) and the intent noted before the create, the
// last channel id known, and the state whose effects it carried out last
// (with the act's time and who), so a restart posts no line twice and
// archives nothing twice.
type Note struct {
	Made     string `json:"made,omitempty"`
	Intent   string `json:"intent,omitempty"`
	Channel  string `json:"channel,omitempty"`
	State    string `json:"state,omitempty"`
	At       int64  `json:"at,omitempty"`
	By       string `json:"by,omitempty"`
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

// PeopleEvery is how often a carried home's people are added again.
const PeopleEvery = 15 * time.Minute

// Keeper carries out the directory's homes in Mattermost (RT-6.50 steps 2 and
// 8). One replica runs, as for the bridge's other records.
type Keeper struct {
	Set      *Set
	Admin    Admin // nil without the admin token: no channel is made, nothing archived, nobody added
	Bot      Poster
	BotID    string // the bridge bot's user id, joined to a channel it makes
	Dir      LoginService
	Accounts Accounts
	Notes    Notes
	Mandates Mandates
	Log      *slog.Logger
	Every    time.Duration    // the retry of what failed; default a minute
	Now      func() time.Time // the clock of PeopleEvery; default time.Now
	// AccountsChanged tells that an account became bound anew (inbound.Accounts.Watch):
	// every carried home's people are added again at once, not only every PeopleEvery,
	// so a person whose first agent logs in is in their homes' channels seconds later
	// (the manage page's walk, #318). nil: only PeopleEvery.
	AccountsChanged <-chan struct{}

	mu      sync.Mutex
	warned  map[string]string    // home -> the last warning, logged once
	aligned map[string]time.Time // home -> when its people were last added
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
		case <-k.AccountsChanged:
			k.PeopleAgain()
		}
	}
}

// PeopleAgain makes every carried home's people due at the next pass.
func (k *Keeper) PeopleAgain() {
	k.mu.Lock()
	defer k.mu.Unlock()
	k.aligned = nil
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
		} else {
			k.cleared(home)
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

// cleared forgets a home's warning once a pass went through, so the same
// trouble later is logged again.
func (k *Keeper) cleared(home string) {
	k.mu.Lock()
	defer k.mu.Unlock()
	delete(k.warned, home)
}

func (k *Keeper) now() time.Time {
	if k.Now != nil {
		return k.Now()
	}
	return time.Now()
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
	state, skip := stateOf(rec, note, had)
	if skip {
		return nil
	}
	cid, err := k.channel(ctx, home, note)
	if err != nil {
		return err // never noted as done while its channel is unknown
	}
	if state == note.State && rec.At == note.At && rec.By == note.By {
		return k.again(ctx, home, rec, note, cid)
	}
	if cid != "" {
		note.Channel = cid
	}
	if err := k.effects(ctx, home, state, rec, note, cid); err != nil {
		return err
	}
	note.State, note.At, note.By, note.Archived = state, rec.At, rec.By, false
	if err := k.Notes.SetHomeNote(ctx, home, note); err != nil {
		return fmt.Errorf("the note cannot be written: %w", err)
	}
	return k.pending(ctx, home, rec, &note, cid)
}

// again is a pass over a state already carried out: the channel id noted
// when it is new, then what the state still needs.
func (k *Keeper) again(ctx context.Context, home string, rec Record, note Note, cid string) error {
	if cid != "" && cid != note.Channel {
		note.Channel = cid
		if err := k.Notes.SetHomeNote(ctx, home, note); err != nil {
			return fmt.Errorf("the note cannot be written: %w", err)
		}
	}
	return k.pending(ctx, home, rec, &note, cid)
}

// stateOf is the keeper's state of a record, and whether there is nothing to
// do: a home that lives on NATS alone, never the bridge's, or a retired one
// whose channel is archived already (found by name no more).
func stateOf(rec Record, note Note, had bool) (state string, skip bool) {
	if !had && !rec.Bound() {
		return "", true
	}
	state = rec.State
	if state == Active && !rec.Bound() {
		state = unbound
	}
	return state, state == Retired && note.State == Retired && note.Archived
}

// channel is the home's Mattermost channel: the directory's, the one found by
// name in pinned mode, the last one known or the one the bridge made; "" when
// none was ever known. A lookup that fails is an error, retried.
func (k *Keeper) channel(ctx context.Context, home string, note Note) (string, error) {
	id, err := k.Set.KnownChannel(ctx, home)
	switch {
	case err != nil:
		return "", fmt.Errorf("the home's channel is not found: %w", err)
	case id != "":
		return id, nil
	case note.Channel != "":
		return note.Channel, nil
	}
	return note.Made, nil
}

// effects carries out a new state once: the mandate's end first (a failure
// retries before any line), then its line.
func (k *Keeper) effects(ctx context.Context, home, state string, rec Record, note Note, cid string) error {
	switch state {
	case Active:
		if note.State == Halted && cid != "" {
			k.line(ctx, home, cid, "The halt is lifted: this home is carried between NATS and Mattermost again.")
		}
	case Halted, Retired, unbound:
		if err := k.endMandate(cid); err != nil {
			return err
		}
		switch state {
		case Halted:
			k.line(ctx, home, cid, haltLine(rec))
		case Retired:
			k.line(ctx, home, cid, k.retireLine(rec))
		}
	}
	return nil
}

// pending is what a home's state still needs once its lines are out: a new
// bound home its channel, a carried one its people, a retired one the
// archiving.
func (k *Keeper) pending(ctx context.Context, home string, rec Record, note *Note, cid string) error {
	switch {
	case note.State == Active && rec.ChatID() == "" && !k.Set.IsPinned():
		// pinned homes keep their channels found by name, as before
		return k.provision(ctx, home, rec, note)
	case note.State == Active && cid != "" && k.Admin != nil && k.due(home):
		if _, err := k.join(ctx, home, cid); err != nil {
			return err
		}
		k.mark(home)
	case note.State == Retired && !note.Archived && cid != "" && k.Admin != nil:
		return k.archive(ctx, home, rec, note, cid)
	}
	return nil
}

func (k *Keeper) due(home string) bool {
	k.mu.Lock()
	defer k.mu.Unlock()
	at, ok := k.aligned[home]
	return !ok || k.now().Sub(at) >= PeopleEvery
}

func (k *Keeper) mark(home string) {
	k.mu.Lock()
	defer k.mu.Unlock()
	if k.aligned == nil {
		k.aligned = map[string]time.Time{}
	}
	k.aligned[home] = k.now()
}

// archive archives a retired home's channel once it is the team's channel of
// the binding's name (an id the directory holds is never trusted alone), and
// counts one archived already (by hand) as done.
func (k *Keeper) archive(ctx context.Context, home string, rec Record, note *Note, cid string) error {
	facts, found, err := k.Admin.HomeChannel(ctx, k.Set.ChatName(home))
	if err != nil {
		return fmt.Errorf("the retired home's channel is not read: %w", err)
	}
	if !found || facts.ID != cid {
		return fmt.Errorf("the retired home's channel %s is not the team's channel %q: not archived", cid,
			k.Set.ChatName(home))
	}
	if facts.DeleteAt == 0 {
		if err := k.Admin.ArchiveChannel(ctx, cid); err != nil {
			return fmt.Errorf("the retired home's channel is not archived: %w", err)
		}
		k.Log.Info("homes: a retired home's channel archived", "home", home, "channel", cid)
	}
	note.Archived = true
	return k.Notes.SetHomeNote(ctx, home, *note)
}

// provision makes a new home's channel (ADR-023 point 4, RT-6.50 step 2).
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
		var err error
		if id, err = k.make(ctx, home, rec, note); err != nil {
			return err
		}
	}
	added, err := k.join(ctx, home, id)
	if err != nil {
		return err
	}
	if !k.Accounts.CaughtUp() {
		return nil // the records went away mid-pass: report once the people are added
	}
	if err := k.Dir.ReportChatID(ctx, home, id); err != nil {
		return fmt.Errorf("the channel's id is not reported: %w", err)
	}
	k.mark(home)
	k.Log.Info("homes: the channel's id reported to the login service", "home", home, "channel", id,
		"people", added)
	return nil
}

// make creates the channel, or finds the one an earlier pass made before its
// note was written (its purpose names this note's intent).
func (k *Keeper) make(ctx context.Context, home string, rec Record, note *Note) (string, error) {
	facts, found, err := k.Admin.HomeChannel(ctx, rec.ChatName())
	if err != nil {
		return "", err
	}
	var id string
	switch {
	case found && note.Intent != "" && facts.DeleteAt == 0 && strings.Contains(facts.Purpose, note.Intent):
		id = facts.ID
	case found:
		return "", fmt.Errorf("a Mattermost channel %q (%s) exists that the bridge did not make; the home "+
			"waits until an administrator sets its id (authd dir chat-id) or that channel is renamed",
			rec.ChatName(), facts.ID)
	default:
		if note.Intent == "" {
			note.Intent = intent()
			if err := k.Notes.SetHomeNote(ctx, home, *note); err != nil {
				return "", fmt.Errorf("the intent cannot be noted: %w", err)
			}
		}
		purpose := "The choirbus home " + home + " (" + note.Intent + ")"
		if id, err = k.Admin.CreatePrivateChannel(ctx, rec.ChatName(), home, purpose); err != nil {
			return "", err
		}
	}
	note.Made, note.Channel = id, id
	if err := k.Notes.SetHomeNote(ctx, home, *note); err != nil {
		return "", fmt.Errorf("the note of the channel made (%s) cannot be written: %w", id, err)
	}
	k.Log.Info("homes: a private channel made for a new home", "home", home, "channel", id)
	return id, nil
}

func intent() string {
	b := make([]byte, 8)
	_, _ = rand.Read(b)
	return "bridge-" + hex.EncodeToString(b)
}

// join adds the bridge bot and the home's people; it only adds, never
// removes (ADR-016 decision 5). A person who cannot be added is logged and
// skipped: one account must not keep the home from its channel.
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
		uid := k.person(ctx, anchor)
		if uid == "" {
			continue
		}
		if err := k.Admin.AddMember(ctx, channelID, uid); err != nil {
			k.Log.Warn("homes: a person is not added to the home's channel", "home", home, "user", uid, "error", err)
			continue
		}
		added++
	}
	return added, nil
}

// person is the Mattermost account of an anchor that may be added: its record
// binds it with the binding's proof, in the team, active, no bot; "" else.
func (k *Keeper) person(ctx context.Context, anchor string) string {
	uid := k.Accounts.Owner(anchor)
	if uid == "" {
		return ""
	}
	p, err := k.Admin.Person(ctx, uid)
	if err != nil || p.Deleted || p.Bot || !p.InTeam || k.Accounts.Bound(uid, p.AuthService, p.AuthData) != anchor {
		return ""
	}
	return uid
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

// plain is a person's reason as the line shows it: one line, in inline code,
// so no mention notifies, no link or image renders and no sender line is
// imitated.
func plain(why string) string {
	why = strings.Join(strings.Fields(why), " ")
	why = strings.NewReplacer("`", "'", "@", "@\u200b", "\u258d", "\u258f").Replace(why)
	return "`" + why + "`"
}

func haltLine(rec Record) string {
	text := "This home is halted by " + byWhom(rec.By)
	if strings.TrimSpace(rec.Why) != "" {
		text += ": " + plain(rec.Why)
	}
	return text + ". Nothing is carried between NATS and Mattermost until the halt is lifted."
}

func (k *Keeper) retireLine(rec Record) string {
	text := "This home is retired by " + byWhom(rec.By) + "."
	if k.Admin != nil {
		return text + " Its channel is archived; its posts stay readable."
	}
	return text + " Nothing is carried between NATS and Mattermost any more."
}
