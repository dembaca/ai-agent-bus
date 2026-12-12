// Package agentbots gives each NATS agent a Mattermost bot of its own, so the
// bridge posts that agent's copies under it (RT-6.44, issue #151 step 1).
//
// The bots are made by an admin account (a regular user with system_admin:
// Mattermost lets no bot create bots) whose token only this package uses,
// through the registrar's Mattermost adapter, and which never posts; the bot
// that posts everything else stays without admin rights. A bot is named the
// bridge's prefix plus the agent's NATS name, owned by the Mattermost account
// that the login service's account record binds to the agent's presence
// owner, and marked as the bridge's in its description. Its token is minted
// at its first use after each start and kept in memory only; the bot's
// earlier tokens of the bridge are revoked then. Whatever fails, Bot gets nil
// and the caller posts with the one bridge bot, as before; Client, which a read
// in the agent's name asks for, answers the error instead and never falls back.
// The sweep (sweep.go) disables the bots of agents idle longer than the keep
// time.
package agentbots

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"regexp"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/dembaca/choirbus/services/bridge/internal/mirror"
	"github.com/dembaca/choirbus/services/bridge/internal/mm"
	"github.com/dembaca/choirbus/services/bridge/internal/presence"
	"github.com/dembaca/choirbus/services/bridge/internal/registrar/core"
	"github.com/dembaca/choirbus/services/bridge/internal/registrar/mattermost"
)

// Marker starts the description of every bot the bridge creates: the whole
// description is Marker plus the agent's name. A bot without it is not the
// bridge's for that agent and is never posted with.
const Marker = "bus bridge copies of "

// SweptSuffix follows Marker plus the agent's name in the description of a
// bot the sweep disabled (RT-6.44 step 8): only such a bot is enabled again
// when its agent comes back. A disabled bot with the plain mark was
// disabled by an admin and stays off.
const SweptSuffix = " (swept)"

// errAdminDisabled is a disabled bot with the plain mark: an admin's, not
// the sweep's.
var errAdminDisabled = errors.New("the bot is disabled by an admin")

// errBotAdmin refuses a creation before it is tried: Mattermost refuses
// POST /api/v4/bots to a session whose user is a bot, whatever its roles
// (issue #366).
var errBotAdmin = errors.New("agent bots cannot be created with a bot admin: " +
	"CB_BRIDGE_MM_ADMIN_TOKEN_FILE must hold a regular user's token with system_admin")

// TokenDescription marks the access tokens the bridge mints, so a restart
// revokes its own earlier tokens and no other.
const TokenDescription = "bus bridge (RT-6.44)"

// DefaultBackoff is how long a name posts with the bridge bot after its own
// bot failed, before the bridge tries again.
const DefaultBackoff = 5 * time.Minute

// postingRoles are the only roles the bridge bot that posts may hold: a
// user's and the bot roles that let it post. Anything else (system_admin,
// system_manager, system_user_manager, system_read_only_admin, a custom
// role) refuses the start.
var postingRoles = []string{"system_user", "system_post_all", "system_post_all_public"}

// Presence is the presence snapshot: the owner of an agent's name, and the
// newest presence seen at all (the sweep's check that the feed is alive).
type Presence interface {
	Get(name string) (presence.Info, bool)
	Newest() time.Time
	Names() []string
}

// Aliases reads the agents' readable names as the login service issued them
// (#413, ADR-018): nil or an agent without one names its bot by the NATS
// name, as before; a bot that carries the readable name is a NEW bot's shape
// — the hash-named ones are never renamed (the owner's decision 4).
type Aliases interface {
	Alias(agent string) string
	// NewestAlias is the alias of the agent's newest KEPT record, its expiry
	// aside (#524's delta read, 1): the sweep's username check alone uses it,
	// for a quiet agent's fresh record is long gone by the keep.
	NewestAlias(agent string) string
	// Known says whether the stored attestations were read and this agent's
	// record was observed (#413): until both, no new bot is made — the
	// bridge bot posts, as for an agent without an owner record.
	Known(agent string) bool
}

// Joins remembers, across restarts, that a bot was joined to a channel (#434):
// the bridge joins a bot once per agent and channel, so a read that finds it
// gone refuses instead of joining it again and a person's removal stands. nil
// joins afresh each time (tests, a bridge without the bucket).
type Joins interface {
	Joined(ctx context.Context, name, channel string) (bool, error)
	MarkJoined(ctx context.Context, name, channel string) error
	UnmarkJoined(ctx context.Context, name, channel string) error
}

// Usernames remembers, across restarts, the readable usernames this bridge
// made for an agent's bot (#525, RT-6.44 steps 3 and 8), as `u.<name>` in the
// bridge's bucket: the alias in memory comes from the presence stream, which
// keeps a day, so after a restart past that the sweep knows its own readable
// bot only by this list. MadeUsernames is newest last; a bad stored value is
// an error naming the key. nil remembers none (tests, a bridge without the
// bucket): the sweep then knows a readable bot by the alias in memory alone.
type Usernames interface {
	MadeUsernames(ctx context.Context, name string) ([]string, error)
	RememberUsername(ctx context.Context, name, username string) error
}

// Owners is the login service's account records read the other way round
// (inbound.Accounts): the one Mattermost account bound to a person's anchor,
// "" when none or more than one is, or before the records are read; Anchor
// is the anchor a record binds a Mattermost account to, "" when none does.
type Owners interface {
	Owner(anchor string) string
	Anchor(userID string) string
}

// Bots finds or creates the agents' bots. It is safe for concurrent use; one
// name is set up by one caller at a time.
type Bots struct {
	Admin    *mattermost.Adapter // with the admin token, TokenDescription and the team
	Presence Presence
	Aliases  Aliases // nil: the bots carry the NATS names, as before #413
	Owners   Owners  // the account records; nil binds no owner, so every agent falls back
	Prefix   string  // CB_BRIDGE_MM_BOT_PREFIX
	URL      string  // Mattermost, for the bots' own clients
	Log      *slog.Logger
	Backoff  time.Duration // DefaultBackoff when 0
	// JoinBackoff throttles a failed join per agent and channel (30 s when 0);
	// it never touches the posting path's Backoff.
	JoinBackoff time.Duration
	Joins       Joins // the joins the bridge made, across restarts (#434); nil remembers none
	// Usernames are the readable usernames the bridge made, across restarts
	// (#525, RT-6.44 step 8); nil remembers none
	Usernames Usernames
	Now       func() time.Time
	// NATS carries the bot record (record.go); nil publishes none
	NATS Publisher

	adminID     string
	adminBot    bool        // the admin account is a bot: it creates no bots (Check)
	adminPerson atomic.Bool // logged once that an account record binds the admin account
	mu          sync.Mutex
	pub         sync.Mutex // one record is published at a time
	by          map[string]*entry
}

type entry struct {
	mu     sync.Mutex
	agent  core.Agent
	owner  string     // the owner's user id the bot was checked against
	client *mm.Client // nil until minted
	joined map[string]bool
	// joinFailed is the last failed join per channel (#434): a failed join is
	// throttled, and it never sets failed, which backs the posting path off.
	joinFailed map[string]time.Time
	failed     time.Time
	why        string // what failed, shown with the backoff so a later read still names its cause (#505)
	noOwner    bool   // logged once that no record names the owner
	noRecord   bool   // logged once that the agent's attestation is not read yet (#413)
	off        bool   // logged once that an admin disabled the bot
	// posted is the time of the agent's latest message (Bot), Unix
	// nanoseconds: a sign for the sweep beside the presence (RT-6.44 step 8)
	posted atomic.Int64
}

// Check is the start check (RT-6.44): the admin token's account holds
// system_admin and is another account than the posting bot, whose account
// holds no role beyond postingRoles. The admin is meant to be a regular user:
// Mattermost lets no bot create bots, so a bot admin starts with a warning and
// creates none (errBotAdmin); it still finds, binds, mints and joins the bots
// already there, removes their reactions and reads accounts.
func (b *Bots) Check(ctx context.Context, postingToken string) error {
	admin, err := b.Admin.Account(ctx, b.Admin.Cfg.Token)
	if err != nil {
		return fmt.Errorf("CB_BRIDGE_MM_ADMIN_TOKEN_FILE: the admin account: %w", err)
	}
	if !hasRole(admin.Roles, "system_admin") {
		return errors.New("CB_BRIDGE_MM_ADMIN_TOKEN_FILE: the admin account must hold the system_admin role")
	}
	poster, err := b.Admin.Account(ctx, postingToken)
	if err != nil {
		return fmt.Errorf("CB_BRIDGE_MM_TOKEN_FILE: the bridge bot: %w", err)
	}
	for _, r := range strings.Fields(poster.Roles) {
		if !slices.Contains(postingRoles, r) {
			return fmt.Errorf("CB_BRIDGE_MM_TOKEN_FILE: the bridge bot that posts must hold no role beyond %s; it holds %q",
				strings.Join(postingRoles, ", "), r)
		}
	}
	if admin.ID == poster.ID {
		return errors.New("CB_BRIDGE_MM_ADMIN_TOKEN_FILE: the admin account must be another account than the bridge bot")
	}
	b.adminID, b.adminBot = admin.ID, admin.IsBot
	if admin.IsBot {
		b.Log.Warn("agentbots: the admin account is a bot, and agent bots cannot be created with a bot admin "+
			"(Mattermost lets no bot create bots): only the bots already there are used, every other agent posts "+
			"as the bridge bot; give CB_BRIDGE_MM_ADMIN_TOKEN_FILE a regular user's token with system_admin",
			"admin", admin.Username)
	}
	return nil
}

func hasRole(roles, role string) bool { return slices.Contains(strings.Fields(roles), role) }

// username is the Mattermost username's rule; a name that would break it
// gets no bot of its own.
var username = regexp.MustCompile(`^[a-z][a-z0-9._-]{2,63}$`)

// CanHave says whether name can ever have a bot of its own: the bridge's
// prefix and name make a Mattermost username. An agent name with upper-case
// letters, or one too long, never does (the bus allows both).
func (b *Bots) CanHave(name string) bool { return username.MatchString(b.Prefix + name) }

func (b *Bots) entry(name string) *entry {
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.by == nil {
		b.by = map[string]*entry{}
	}
	e := b.by[name]
	if e == nil {
		e = &entry{joined: map[string]bool{}, joinFailed: map[string]time.Time{}}
		b.by[name] = e
	}
	return e
}

// owner is the Mattermost user id of name's owner: the presence owner's
// anchor through the login service's account records, never a username.
func (b *Bots) owner(name string) string {
	info, ok := b.Presence.Get(name)
	if !ok || b.Owners == nil {
		return ""
	}
	b.warnAdminPerson()
	return b.Owners.Owner(presence.OwnerAnchor(info.Owner))
}

// warnAdminPerson logs once that an account record of the login service binds
// the admin account to a person: it is meant to be a service user nobody logs
// in with (RT-6.44 step 1). The records come after the start check, so it is
// looked at with each owner read, a map lookup.
func (b *Bots) warnAdminPerson() {
	if b.adminID == "" || b.adminPerson.Load() || b.Owners.Anchor(b.adminID) == "" {
		return
	}
	if b.adminPerson.CompareAndSwap(false, true) {
		b.Log.Warn("agentbots: an account record of the login service binds the admin account to a person; "+
			"CB_BRIDGE_MM_ADMIN_TOKEN_FILE is meant to be a service user's that nobody logs in with", "admin", b.adminID)
	}
}

// NotInChannel is a read's refusal: the agent's bot is not a member of the
// channel named and the read may not join it. No path of this release answers
// with it - a read joins where its own gates said the channel is the agent's
// (#434), and a bot a person removed is refused with its own text, uncoded, so
// the session raises rather than falls back - but the type keeps the code a
// caller must match (RT-6.42 step 11) for an answer that still names it.
type NotInChannel struct{ Channel string }

func (e *NotInChannel) Error() string { return "the agent's bot is not in " + e.Channel }

// PendingCode is the code of a transient "not yet" (#856): the MCP server asks
// again after a short wait, as for NotThisChannelCode.
const PendingCode = "pending"

// OwnerPending is the refusal while the binding of the agent's owner may still
// come: the bridge has not swept the accounts since the owner's identity
// record arrived (inbound.Accounts.Pending).
type OwnerPending struct{}

func (*OwnerPending) Error() string { return "the binding of the agent's owner is pending: ask again" }

// Code names the refusal's case for the answer (requests.Coder).
func (*OwnerPending) Code() string { return PendingCode }

// noOwner is the refusal without a bound owner: OwnerPending while the binding
// may still come, else final.
func (b *Bots) noOwner(name string) error {
	if b.ownerPending(name) {
		return &OwnerPending{}
	}
	return errors.New("no binding of the agent's owner to a Mattermost account")
}

// ownerPending says whether the binding of name's owner may still come; false
// without a presence or an Owners that can tell.
func (b *Bots) ownerPending(name string) bool {
	p, ok := b.Owners.(interface{ Pending(anchor string) bool })
	if !ok {
		return false
	}
	info, ok := b.Presence.Get(name)
	return ok && p.Pending(presence.OwnerAnchor(info.Owner))
}

// NotThisChannelCode is the code this refusal's answer carries: the MCP server
// matches it, never the words, to try the next channel (RT-6.42 step 11). It
// lives here because history imports agentbots; history.NotThisChannel names
// it for the piece's own answers.
const NotThisChannelCode = "not_this_channel"

// Code names the refusal's case for the answer (requests.Coder).
func (e *NotInChannel) Code() string { return NotThisChannelCode }

// Bot returns a poster for name's own bot, joined to home, or nil: the
// caller then posts with the bridge bot (RT-6.44).
func (b *Bots) Bot(ctx context.Context, name, home string) mirror.Sink {
	c, err := b.client(ctx, name, home, joinChannel)
	if err != nil {
		return nil
	}
	return c
}

// Client returns name's own bot as the client of its token, and the error why
// it cannot be had: no account record binds its owner, an admin disabled it, a
// mint failed, a failure before is still within the backoff, the join failed,
// or a person removed the bot after the bridge joined it. It joins the bot to
// channel when it is not a member yet, once per agent and channel (persisted,
// so a removal stands) - the caller's gates decide whether the read may happen
// at all: the history read checks the agent's fresh membership and piece 5
// (ADR-014 phase 5), the file paths check piece 8, and the upload has no
// account-record gate. The join only makes sure the bot can read where the
// agent was granted the channel, and it never falls back to the bridge bot,
// since a read in the agent's name has no other token (RT-6.44, #434).
func (b *Bots) Client(ctx context.Context, name, channel string) (*mm.Client, error) {
	return b.client(ctx, name, channel, checkChannel)
}

// Own returns name's own bot with no channel step: neither joined nor checked
// anywhere, for a DM it opens itself (the DM relay, #460). nil while it has
// none; never the bridge bot.
func (b *Bots) Own(ctx context.Context, name string) *mm.Client {
	c, err := b.client(ctx, name, "", noChannel)
	if err != nil {
		return nil
	}
	return c
}

// step is what client does with the channel: join it (Bot), check the
// membership and join the bot only when it is missing, under the read's own
// throttles (Client), or nothing at all (Own).
type step int

const (
	joinChannel step = iota
	checkChannel
	noChannel
)

// client is Bot, Client and Own, by the step: an empty channel is never taken
// as "no step", so a caller's empty channel still fails the membership check.
func (b *Bots) client(ctx context.Context, name, channel string, how step) (*mm.Client, error) {
	join := how == joinChannel
	if !b.CanHave(name) {
		// before any lookup: Mattermost finds usernames regardless of case, so
		// "Agent-A" must never reach the bot of "agent-a"
		return nil, fmt.Errorf("%q is no Mattermost username: no bot of its own", b.Prefix+name)
	}
	e := b.entry(name)
	e.posted.Store(b.now().UnixNano())
	e.mu.Lock()
	defer e.mu.Unlock()
	owner := b.owner(name)
	if owner == "" {
		// no presence, or no binding of its owner (yet): no backoff, the
		// presence or the binding may come any moment
		if !e.noOwner {
			e.noOwner = true
			b.Log.Info("agentbots: no binding of the agent's owner; the bridge bot posts for it", "agent", name)
		}
		return nil, b.noOwner(name)
	}
	e.noOwner = false
	if e.client != nil && e.owner != owner {
		b.Log.Warn("agentbots: the owner's account record changed; the bot is checked again", "agent", name)
		e.client, e.joined = nil, map[string]bool{}
		b.announce(name, nil, "") // the record of the earlier owner's bot must not stay
	}
	if e.client != nil && join && e.joined[channel] {
		return e.client, nil
	}
	if !e.failed.IsZero() && b.now().Sub(e.failed) < b.backoff() {
		return nil, b.backingOff(e)
	}
	if e.client == nil {
		a, err := b.setUp(ctx, name, owner)
		// both of these log once and fall back to the bridge bot; #413's
		// no-record costs no backoff — the record may come any moment, as
		// the owner record may — an admin's disable keeps the backoff.
		if errors.Is(err, ErrNoRecordYet) {
			b.once(&e.noRecord, "agentbots: the agent's attestation is not read yet; "+
				"the bridge bot posts", name)
			return nil, err
		}
		e.noRecord = false
		if errors.Is(err, errAdminDisabled) {
			e.failed = b.now()
			b.announce(name, nil, "") // no bot to link: the record says so
			b.once(&e.off, "agentbots: bot disabled by an admin, posting as the bridge bot", name)
			return nil, err
		}
		if err != nil {
			return nil, b.fail(e, name, err)
		}
		e.off = false
		tok, err := b.mint(ctx, a)
		if err != nil {
			return nil, b.fail(e, name, err)
		}
		e.agent, e.owner, e.client = a, owner, mm.New(b.URL, tok).As(a.ID)
		b.announce(name, &a, owner)
	}
	if join {
		// The same record holds for the posting path: a person's removal stands
		// after a restart too, and this path never posts into a channel the bot
		// was put back into (#434).
		joined, jerr := b.joinedOnce(ctx, e, name, channel)
		if jerr != nil {
			return nil, b.fail(e, name, jerr)
		}
		if joined && !e.joined[channel] {
			member, err := b.Admin.MemberOf(ctx, e.agent, channel)
			if err != nil {
				return nil, b.fail(e, name, fmt.Errorf("membership of %s: %w", channel, err))
			}
			if !member {
				return nil, fmt.Errorf("removed from ~%s by a person; ask them to add the bot again", channel)
			}
		}
		// The mark first: a process that dies after the join keeps it (#434).
		e.joined[channel] = true
		b.markJoined(ctx, name, channel)
		private, err := b.Admin.JoinChannel(ctx, e.agent, channel)
		if err != nil {
			b.unmarkJoined(ctx, e, name, channel)
			return nil, b.fail(e, name, fmt.Errorf("join %s: %w", channel, err))
		}
		b.logJoin(name, channel, private)
	} else if how == checkChannel {
		member, err := b.Admin.MemberOf(ctx, e.agent, channel)
		switch {
		case err != nil:
			return nil, b.fail(e, name, fmt.Errorf("membership of %s: %w", channel, err))
		case !member:
			// A read joins the bot where the caller's gates already decided the
			// channel is the agent's (RT-6.44, #434). Once joined, a removal stands:
			// a bot that is gone again is refused, never re-added.
			joined, jerr := b.joinedOnce(ctx, e, name, channel)
			if jerr != nil {
				return nil, jerr
			}
			if joined {
				return nil, fmt.Errorf("removed from ~%s by a person; ask them to add the bot again", channel)
			}
			if until := e.joinFailed[channel]; !until.IsZero() && b.now().Before(until) {
				return nil, fmt.Errorf("the join of ~%s failed before; trying again in %s",
					channel, until.Sub(b.now()).Round(time.Second).String())
			}
			// The mark first: a process that dies after the join keeps it (#434).
			e.joined[channel] = true
			b.markJoined(ctx, name, channel)
			private, err := b.Admin.JoinChannel(ctx, e.agent, channel)
			if err != nil {
				b.unmarkJoined(ctx, e, name, channel)
				// No posting backoff: a read's failed join must not hold a post back.
				e.joinFailed[channel] = b.now().Add(b.joinBackoff())
				return nil, fmt.Errorf("join %s for a read: %w", channel, err)
			}
			delete(e.joinFailed, channel)
			b.logJoin(name, channel, private)
		}
	}
	e.failed, e.why = time.Time{}, ""
	return e.client, nil
}

// joinedOnce says whether the bridge joined this bot to the channel before, in
// this run or an earlier one (#434). A store that cannot be read is an error,
// not a "no": in doubt the caller refuses, so a removal is never undone by a
// forgotten mark.
func (b *Bots) joinedOnce(ctx context.Context, e *entry, name, channel string) (bool, error) {
	if e.joined[channel] {
		return true, nil
	}
	if b.Joins == nil {
		return false, nil
	}
	joined, err := b.Joins.Joined(ctx, name, channel)
	if err != nil {
		return false, fmt.Errorf("the join record of ~%s: %w", channel, err)
	}
	return joined, nil
}

// markJoined records the join for the next runs; a store that refuses it is
// logged, and the join itself stands.
func (b *Bots) markJoined(ctx context.Context, name, channel string) {
	if b.Joins == nil {
		return
	}
	if err := b.Joins.MarkJoined(ctx, name, channel); err != nil {
		b.Log.Warn("agentbots: the join is not recorded", "agent", name, "channel", channel, "error", err)
	}
}

// unmarkJoined drops the mark of a join that failed after the mark was written,
// so the next read may try again (#434); the in-memory mark goes in any case,
// since the join did not happen.
func (b *Bots) unmarkJoined(ctx context.Context, e *entry, name, channel string) {
	delete(e.joined, channel)
	if b.Joins == nil {
		return
	}
	if err := b.Joins.UnmarkJoined(ctx, name, channel); err != nil {
		b.Log.Warn("agentbots: the mark of a failed join is not dropped",
			"agent", name, "channel", channel, "error", err)
	}
}

// logJoin is one INFO line per join, naming the channel and whether it is
// private, so an operator can see a join into a private channel (#434).
func (b *Bots) logJoin(name, channel string, private bool) {
	b.Log.Info("agentbots: joined the agent's bot to the channel for a read",
		"agent", name, "channel", channel, "private", private)
}

// joinBackoff is how long a failed join per agent and channel is throttled.
func (b *Bots) joinBackoff() time.Duration {
	if b.JoinBackoff > 0 {
		return b.JoinBackoff
	}
	return 30 * time.Second
}

// Unreact removes the reaction emoji of name's own bot from a post (RT-6.44):
// with the bot's client while it has one, else, or when that fails, with
// the admin token as the bot, also within the backoff or without an owner
// now, so no removal waits or is lost. One that is gone already is no error.
func (b *Bots) Unreact(ctx context.Context, name, post, emoji string) error {
	e := b.entry(name)
	e.mu.Lock()
	defer e.mu.Unlock()
	if e.client != nil {
		err := e.client.Unreact(ctx, post, emoji)
		var refused *mirror.Refused
		if err == nil || errors.As(err, &refused) {
			return nil
		}
		if mirror.Revoked(err) {
			e.client, e.joined, e.failed = nil, map[string]bool{}, b.now()
		}
		b.Log.Info("agentbots: the admin account removes the bot's reaction", "agent", name, "error", err)
	}
	id := e.agent.ID
	if id == "" {
		a, err := b.ours(ctx, name)
		if err != nil {
			return err
		}
		if a == nil {
			b.Log.Warn("agentbots: no bot of the bridge's left for a reaction to remove", "agent", name)
			return nil
		}
		id = a.ID
	}
	return b.Admin.RemoveReaction(ctx, id, post, emoji)
}

// Forget drops name's client after Mattermost failed it: the bridge bot
// posts for name until the backoff is over, then the bot is found and its
// token minted again.
func (b *Bots) Forget(name string) {
	b.mu.Lock()
	e := b.by[name]
	b.mu.Unlock()
	if e == nil {
		return
	}
	e.mu.Lock()
	defer e.mu.Unlock()
	e.client, e.joined, e.failed = nil, map[string]bool{}, b.now()
}

// backingOff is the error of a read inside the backoff: it names what failed the first time, so a
// history read says why the agent's bot is missing (#505).
func (b *Bots) backingOff(e *entry) error {
	if e.why != "" {
		return fmt.Errorf("its bot failed before (%s); trying again in %s", e.why, b.backoff().String())
	}
	return fmt.Errorf("its bot failed before; trying again in %s", b.backoff().String())
}

func (b *Bots) fail(e *entry, name string, err error) error {
	e.failed = b.now()
	e.why = err.Error()
	if len(e.why) > 240 {
		e.why = e.why[:240] + "…"
	}
	b.Log.Warn("agentbots: the agent's bot is not available", "agent", name, "error", err)
	return err
}

// once logs msg once per flag: the entry's own-noted booleans' shared
// pattern (#413's no-record beside #505's no-owner).
func (b *Bots) once(flag *bool, msg, name string) {
	if *flag {
		return
	}
	*flag = true
	b.Log.Info(msg, "agent", name)
}

// botName is the username a NEW bot of the agent is made under (#413,
// ADR-018): the readable name its fresh record states when one exists — a
// bot people and agents recognise at a glance — else the NATS name. The
// marker in the bot's description and the status's link tag stay keyed to
// the NATS name in both forms.
func (b *Bots) botName(name string) string {
	if b.Aliases != nil {
		if alias := b.Aliases.Alias(name); alias != "" &&
			username.MatchString(b.Prefix+alias) {
			return b.Prefix + alias
		}
	}
	return b.Prefix + name
}

// aliasUsernameRE is the readable name's form (ADR-018): lower-case, a
// hyphen held, at most 32 characters — the bridge's own username shape.
var aliasUsernameRE = regexp.MustCompile(`^[a-z][a-z0-9._-]{1,31}$`)

// itsUsername says whether user is a username the bridge made for the agent
// name (#413, fcae45's fix; #525, RT-6.44 step 8): the hash form, the alias of
// the agent's newest kept record, or one in this bridge's own list of the
// readable usernames it made for name. The mark, not the username, names the
// agent — this only keeps a username the bridge did not make out.
func (b *Bots) itsUsername(ctx context.Context, user, name string) bool {
	rest, ok := strings.CutPrefix(user, b.Prefix)
	if !ok {
		return false
	}
	if rest == name {
		return true // the hash form
	}
	// the readable form: only an alias of THIS agent's own records — the
	// mark names the agent, the username must belong to it (a bot with
	// another agent's username and this one's mark is not the bridge's).
	// The newest KEPT record's alias counts here (#524's delta read, 1): the
	// sweep acts after the keep, when the fresh record is long expired, and
	// the bot it made carries the alias of a record that has been since.
	if b.Aliases != nil && rest != "" && rest == b.Aliases.NewestAlias(name) {
		return true
	}
	// #525: after a restart past the presence stream's age the alias in
	// memory is gone; the bridge's own list still names the bots it made, and
	// only those — another bridge's bot with the same mark is not in it
	return b.madeHere(ctx, user, name)
}

// madeHere says whether user is in this bridge's list of the readable
// usernames it made for name (#525, RT-6.44 step 8). A list that cannot be
// read, or a bad stored value, counts as not known: that bot is skipped this
// pass, logged (the error names the key, never the value).
func (b *Bots) madeHere(ctx context.Context, user, name string) bool {
	if b.Usernames == nil {
		return false
	}
	made, err := b.Usernames.MadeUsernames(ctx, name)
	if err != nil {
		b.Log.Warn("agentbots: the bridge's list of the agent's readable usernames cannot be read; "+
			"its readable bot is not swept this pass", "agent", name, "error", err)
		return false
	}
	return slices.Contains(made, user)
}

// remember keeps a readable username the bridge made or found under the fresh
// alias for name (#525, RT-6.44 step 3), so the sweep knows the bot after a
// restart past the presence stream's age. The hash form needs no entry; a
// failure is logged and changes nothing else.
func (b *Bots) remember(ctx context.Context, name, user string) {
	if b.Usernames == nil || user == b.Prefix+name {
		return
	}
	if err := b.Usernames.RememberUsername(ctx, name, user); err != nil {
		b.Log.Warn("agentbots: the bot's readable username cannot be kept; after a restart past the "+
			"presence stream's age the sweep may not know the bot", "agent", name, "bot", user, "error", err)
	}
}

// recordKnown says whether the agent's attestation is known (#413): the
// stored records read and this agent observed, or no seam wired at all (the
// bots carry the NATS names, as before #413).
func (b *Bots) recordKnown(name string) bool {
	return b.Aliases == nil || b.Aliases.Known(name)
}

// ErrNoRecordYet is the start's race (#413, fcae45's read 3): the agent's
// attestation is not known yet, so no new bot is made and the bridge bot
// posts — as for an agent without an owner record, retried at once.
var ErrNoRecordYet = errors.New("the agent's attestation is not read yet; the bridge bot posts")

// ours is name's bot when it is an active bot with the bridge's mark for
// name, nil when there is none of that name; an error for anything else.
// createBot makes a new bot under user (#413, fcae45's read 3): never with
// a bot admin (Mattermost refuses it), never before the agent's attestation
// is known — a bot born now could carry the NATS name though the record
// states a readable one; the bridge bot posts meanwhile, as for an agent
// without an owner record — then bound to the owner and marked.
func (b *Bots) createBot(ctx context.Context, user, name string, owner *core.Human) (core.Agent, error) {
	if b.adminBot {
		return core.Agent{}, errBotAdmin
	}
	if !b.recordKnown(name) {
		return core.Agent{}, ErrNoRecordYet
	}
	a, err := b.Admin.CreateAgent(ctx, user, name, Marker+name)
	if err != nil {
		return core.Agent{}, fmt.Errorf("create: %w", err)
	}
	b.remember(ctx, name, user) // #525: before the bind, which may fail
	if err := b.Admin.BindOwner(ctx, a, *owner); err != nil {
		return core.Agent{}, fmt.Errorf("bind the owner: %w", err)
	}
	b.Log.Info("agentbots: created", "agent", name, "bot", a.Username)
	return a, nil
}

func (b *Bots) ours(ctx context.Context, name string) (*core.Agent, error) {
	// #413: the bot may be under the readable name (a new bot) or the hash
	// one (a reaction posted before the record stated a name lives under
	// it): the readable form first, the hash form beside it, the mark of
	// the NATS name accepting either.
	var missed *core.Agent // the readable form's find: a foreign account there,
	// the hash form is still tried before the error (#524's delta read, 3)
	for _, user := range b.bothBotNames(name) {
		found, err := b.Admin.FindAgent(ctx, user)
		if err != nil {
			return nil, err
		}
		if found == nil {
			continue // not under this form: try the other
		}
		bot, err := b.Admin.BotOf(ctx, found.ID)
		switch {
		case err != nil:
			return nil, err
		case bot == nil:
			return nil, fmt.Errorf("%s is no active bot", user)
		case bot.Description != Marker+name:
			missed = found // another account under this form: the other form decides
			continue
		}
		b.remember(ctx, name, user) // #525: a readable bot made before the list
		return found, nil
	}
	if missed != nil {
		return nil, fmt.Errorf("%s is not the bridge's bot", b.botName(name))
	}
	return nil, nil
}

// bothBotNames are the usernames the agent's bot may be under (#413): the
// form its record states first, the hash form beside it, one entry when the
// record states no name.
func (b *Bots) bothBotNames(name string) []string {
	user := b.botName(name)
	if user == b.Prefix+name {
		return []string{user}
	}
	return []string{user, b.Prefix + name}
}

// setUp finds the bot, or creates it and binds its owner, the account
// ownerID; a bot owned by any other account is not used.
func (b *Bots) setUp(ctx context.Context, name, ownerID string) (core.Agent, error) {
	user := b.botName(name)
	if !username.MatchString(user) {
		return core.Agent{}, fmt.Errorf("%q is no Mattermost username", user)
	}
	owner, err := b.Admin.HumanByID(ctx, ownerID)
	if err != nil {
		return core.Agent{}, fmt.Errorf("owner: %w", err)
	}
	if owner == nil {
		return core.Agent{}, errors.New("the owner's account is no active person in Mattermost")
	}
	found, err := b.Admin.FindAgent(ctx, user)
	if err != nil {
		return core.Agent{}, err
	}
	if found == nil {
		return b.createBot(ctx, user, name, owner)
	}
	// disabled too: the sweep (sweep.go) disables the bots of idle agents
	// with the swept mark, and one that comes back gets its bot enabled again
	// below; a disabled bot with the plain mark was an admin's doing
	bot, err := b.Admin.BotOfAny(ctx, found.ID)
	if err != nil {
		return core.Agent{}, err
	}
	mark, swept := Marker+name, Marker+name+SweptSuffix
	switch {
	case bot == nil:
		return core.Agent{}, fmt.Errorf("%s is no bot", user)
	case bot.Description != mark && bot.Description != swept:
		return core.Agent{}, fmt.Errorf("%s is not the bridge's bot", user)
	case bot.DeleteAt != 0 && bot.Description == mark:
		return core.Agent{}, errAdminDisabled
	case bot.OwnerID == b.adminID && b.adminID != "" && bot.OwnerID != owner.ID:
		// created by the bridge, but its owner was never bound: a creation cut
		// short before BindOwner, so the bridge never minted it a token. One
		// with such a token was bound and in use, and the admin account owns
		// it now by someone's hand: another owner's, as below
		issued, err := b.Admin.Issued(ctx, *found)
		if err != nil {
			return core.Agent{}, fmt.Errorf("the bot's tokens: %w", err)
		}
		if issued {
			return core.Agent{}, fmt.Errorf("%s has another owner than the agent's account record names", user)
		}
		if err := b.Admin.BindOwner(ctx, *found, *owner); err != nil {
			return core.Agent{}, fmt.Errorf("bind the owner: %w", err)
		}
	case bot.OwnerID != owner.ID:
		return core.Agent{}, fmt.Errorf("%s has another owner than the agent's account record names", user)
	}
	if bot.DeleteAt != 0 {
		if err := b.Admin.EnableBot(ctx, found.ID); err != nil {
			return core.Agent{}, fmt.Errorf("enable: %w", err)
		}
		b.Log.Info("agentbots: enabled again", "agent", name, "bot", user)
	}
	// the swept mark goes back to the plain one; an enabled bot that still
	// has it is one whose sweep or return was cut off between two calls
	if bot.Description == swept {
		if err := b.Admin.UpdateBotDescription(ctx, found.ID, mark); err != nil {
			return core.Agent{}, fmt.Errorf("restore the mark: %w", err)
		}
	}
	b.remember(ctx, name, user) // #525: a readable bot made before the list
	return *found, nil
}

// mint revokes the bot's earlier bridge tokens and mints a new one.
func (b *Bots) mint(ctx context.Context, a core.Agent) (string, error) {
	if err := b.Admin.RevokeIssued(ctx, a); err != nil {
		return "", fmt.Errorf("revoke the earlier tokens: %w", err)
	}
	tok, err := b.Admin.IssueCredential(ctx, a)
	if err != nil {
		return "", fmt.Errorf("mint: %w", err)
	}
	return tok, nil
}

func (b *Bots) now() time.Time {
	if b.Now != nil {
		return b.Now()
	}
	return time.Now()
}

func (b *Bots) backoff() time.Duration {
	if b.Backoff > 0 {
		return b.Backoff
	}
	return DefaultBackoff
}
