package presence

import (
	"encoding/json"
	"errors"
	"regexp"
	"slices"
	"strings"
	"sync"
	"time"
)

// ClaimKeep is how long a crown claim counts: the PRESENCE stream's max age
// (24 h), just over the 23 h after which a member claims again (RT-6.38).
const ClaimKeep = 24 * time.Hour

// nameRE is an agent's NATS name as a subject token, the bus's rule: the
// login service's (callout nameRE) and the MCP server's (natsbus.AGENT_RE).
// A narrower rule here would hide a holder whose name it refuses, and the
// crown would read as another agent's. The request scaffold
// (requests.agentRE) takes the same rule, so such a holder's requests are
// answered: its permission DMs go out under the bridge bot, but a name that is
// no Mattermost username never has a bot of its own, so its header line is
// refused for good (header.Writer.Possible).
//
// It must stay equal to the MCP server's natsbus.AGENT_RE and attest._NATS_NAME,
// which parse the crown record's candidate names (the fixture
// mcp/tests/testdata/bridge-crown.jws carries the widest name).
var nameRE = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$`)

// channelRE is a channel's token on the bus, as the directory keeps it.
var channelRE = regexp.MustCompile(`^[a-z0-9][a-z0-9_-]{0,63}$`)

// reservedNames are the subject tokens no agent's name may equal, in any case
// (#274): the MCP server's natsbus.RESERVED_NAMES and the login service's
// callout reservedNames. A test on each side reads the other's list.
var reservedNames = []string{
	"account", "accounts", "anchor", "ask", "attest", "bot", "bridge", "bus", "ch",
	"console-metrics", "copied", "crown", "deliver", "directory", "dm", "hu",
	"identity", "import", "mattermost", "member", "metrics", "moved", "notice", "person",
	"planb", "presence", "req", "stats", "v1", "x",
}

// personNamePrefix is the login service's default person prefix, which the
// MCP server refuses always (natsbus.PERSON_NAME_PREFIX).
const personNamePrefix = "person-"

// agentOK is natsbus.agent_ok without configured prefixes: nameRE's form, no
// reserved name and not the person prefix first, in any case. A claim's to
// names a taker only by it, as the sessions read it (RT-6.38 step 12).
func agentOK(name string) bool {
	if !nameRE.MatchString(name) {
		return false
	}
	low := strings.ToLower(name)
	return !slices.Contains(reservedNames, low) && !strings.HasPrefix(low, personNamePrefix)
}

// ClaimSubject splits presence.crown.<channel>.<name>, a crown claim
// (RT-6.38 step 1).
func ClaimSubject(subject string) (channel, name string, ok bool) {
	parts := strings.Split(subject, ".")
	if len(parts) != 4 || parts[0] != "presence" || parts[1] != "crown" ||
		!channelRE.MatchString(parts[2]) || !nameRE.MatchString(parts[3]) {
		return "", "", false
	}
	return parts[2], parts[3], true
}

// HandoverKeep is how long a recorded handover counts: the MCP server's
// natsbus.HANDOVER_SEC (RT-6.38 step 12).
const HandoverKeep = 300 * time.Second

// TakePending is how long a claim marked take stays a pending take: the MCP
// server's natsbus.TAKE_PENDING_SEC (RT-6.38 step 12).
const TakePending = 900 * time.Second

// DefaultBeat is the hosts' crown beat when CB_CROWN_BEAT_SEC is not set
// (lease.crown_beat_sec).
const DefaultBeat = 60 * time.Second

// Claim is what a claim's body says beside {"v":1} (RT-6.38 step 12): Take
// marks a pending take, To names the agent a holder's re-claim hands the
// crown to ("" none).
type Claim struct {
	Take bool
	To   string
}

// DecodeClaim reads a claim's body: a JSON object, as the MCP server reads it
// (natsbus.decode_claim). A take that is not true, or a to that is no agent's
// name (agentOK), reads as absent, never as an error: the claim still counts, or the
// claim order would differ from an older agent's.
func DecodeClaim(body []byte) (Claim, error) {
	var obj map[string]any
	if err := json.Unmarshal(body, &obj); err != nil || obj == nil {
		return Claim{}, errors.New("a claim is no JSON object")
	}
	c := Claim{Take: obj["take"] == true}
	if to, ok := obj["to"].(string); ok && agentOK(to) {
		c.To = to
	}
	return c, nil
}

type claim struct {
	seq uint64
	at  time.Time // the stream's time of the claim
	Claim
}

// handover is one recorded by Observed (RT-6.38 step 12): the holder that
// released, the agent it named, and the stream's time of its claim.
type handover struct {
	from, to string
	at       time.Time
	// taken: the taker claimed marked take after the handover; a plain claim of
	// it afterwards (its own release) spends the handover (#618, natsbus's
	// _spend_handover), so a take again within HandoverKeep does not count it twice.
	taken bool
}

// Claims keeps the newest crown claim per channel and name, as the bridge's
// own consumer replays them at every start (crown_consumer.go), and the
// server's time, which runs on from the newest one seen. The zero value is
// ready; it is safe for concurrent use.
type Claims struct {
	mu      sync.RWMutex
	by      map[string]map[string]claim // channel -> name -> claim
	staging map[string]map[string]claim // a new consumer's replay until it caught up
	// handovers is the latest handover recorded per channel; a replay keeps it.
	handovers map[string]handover
	srvNow    time.Time
	seenAt    time.Time
	read      bool // a replay was read to its end
	// Clock is the local clock; nil is time.Now (tests set it).
	Clock func() time.Time
	// Presence and Member are the claim order's own rule (Qualified, with
	// CrownWindow) by which Observed tells whether a claim naming a taker comes
	// from the holder (RT-6.38 step 12, #597); without Presence no handover is
	// recorded, and the holder is the claim order's first.
	Presence PresenceOf
	Member   func(channel, name string) bool
	// MembersRead says the memberships Member reads were read to their end
	// (Snapshot.MembersRead); before that no handover is recorded, as every
	// claimant would read as no member. nil waits for nothing.
	MembersRead func() bool
	// PresencesRead says the presences Presence reads are complete
	// (Snapshot.PresencesRead); before that no handover is recorded, as a
	// holder whose presence has not arrived yet would leave the second in the
	// claim order first. nil waits for nothing.
	PresencesRead func() bool
	// Beat is the hosts' crown beat (CB_CROWN_BEAT_SEC); 0 is DefaultBeat.
	// A handover names its taker the holder for two beats (HolderClaim).
	Beat time.Duration
}

func (c *Claims) clock() time.Time {
	if c.Clock != nil {
		return c.Clock()
	}
	return time.Now()
}

// Begin starts a replay by a new consumer: its claims replace the old ones at
// Commit, so a claim gone from the stream leaves nothing behind.
func (c *Claims) Begin() {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.staging = map[string]map[string]claim{}
}

// Commit ends the replay.
func (c *Claims) Commit() {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.staging != nil {
		c.by, c.staging = c.staging, nil
	}
	c.read = true
}

// Unread marks the claims as not read until the next Commit: the bridge's
// NATS connection dropped, so what they hold may be stale (RT-6.38 step 11).
// What they hold stays for the next Commit.
func (c *Claims) Unread() {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.read = false
}

// Read says whether the claims were read once to the end: before that no
// holder is known, and no crown is shown or header line written.
func (c *Claims) Read() bool {
	c.mu.RLock()
	defer c.mu.RUnlock()
	return c.read
}

// Seed sets the server's time from the server's own answer (the consumer's
// creation), so after a start an old claim reads as old.
func (c *Claims) Seed(at time.Time) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.see(at)
}

func (c *Claims) see(at time.Time) {
	if at.After(c.srvNow) {
		c.srvNow, c.seenAt = at, c.clock()
	}
}

// Observed takes a claim of name in channel with a body that says nothing
// beside {"v":1}: ObservedClaim with no take and no taker.
func (c *Claims) Observed(channel, name string, seq uint64, at time.Time) {
	c.ObservedClaim(channel, name, seq, at, Claim{})
}

// ObservedClaim takes a claim of name in channel, its stream sequence, time
// and body. A claim older than the one kept (by time, then sequence) changes
// nothing. A claim naming a taker records a handover (RT-6.38 step 12, #597),
// as natsbus does: only outside a replay (an earlier claim may be missing in
// one), only once the claims were read, only from the claimer that was first
// of the claim order (Qualified) just before this claim, and never to itself.
func (c *Claims) ObservedClaim(channel, name string, seq uint64, at time.Time, body Claim) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.see(at)
	m := c.by
	if c.staging != nil {
		m = c.staging
	}
	if m == nil {
		m = map[string]map[string]claim{}
		c.by = m
	}
	ch := m[channel]
	if ch == nil {
		ch = map[string]claim{}
		m[channel] = ch
	}
	if old, ok := ch[name]; ok && (at.Before(old.at) || at.Equal(old.at) && seq <= old.seq) {
		return
	}
	first := c.first(ch, channel, body)
	ch[name] = claim{seq: seq, at: at, Claim: body}
	if first == name && body.To != name {
		if c.handovers == nil {
			c.handovers = map[string]handover{}
		}
		c.handovers[channel] = handover{from: name, to: body.To, at: at}
		return
	}
	c.spend(channel, name, at, body.Take)
}

// spend marks channel's handover taken by its taker's take after it, and drops
// it at that taker's plain claim after such a take (#618): a release of the
// taker, after which a take again must not jump the claim order a second time.
// A plain claim before its take (a renewal) changes nothing.
func (c *Claims) spend(channel, name string, at time.Time, take bool) {
	h, ok := c.handovers[channel]
	if !ok || h.to != name || !at.After(h.at) {
		return
	}
	switch {
	case take:
		h.taken = true
		c.handovers[channel] = h
	case h.taken:
		delete(c.handovers, channel)
	}
}

// first is the claimer that may record a handover by a claim with body in the
// channel's claims ch, before the claim is applied (ObservedClaim): the first
// of the claim order, "" for a claim naming no taker, during a replay, before
// the claims, the memberships or the presences were read or without the claim
// order's rule. c.mu is held.
func (c *Claims) first(ch map[string]claim, channel string, body Claim) string {
	if body.To == "" || c.staging != nil || !c.read || c.Presence == nil ||
		c.MembersRead != nil && !c.MembersRead() || c.PresencesRead != nil && !c.PresencesRead() {
		return ""
	}
	if q := qualified(ch, channel, c.Presence, CrownWindow, c.Member, c.now()); len(q) > 0 {
		return q[0].Name
	}
	return ""
}

// Now is the server's time: the newest seen, run on by the local clock since.
// Zero before anything was seen.
func (c *Claims) Now() time.Time {
	c.mu.RLock()
	defer c.mu.RUnlock()
	return c.now()
}

// now is Now with c.mu held.
func (c *Claims) now() time.Time {
	if c.srvNow.IsZero() {
		return time.Time{}
	}
	return c.srvNow.Add(c.clock().Sub(c.seenAt))
}

func (c *Claims) beat() time.Duration {
	if c.Beat > 0 {
		return c.Beat
	}
	return DefaultBeat
}

// Claimants are the names with a claim in channel younger than ClaimKeep.
func (c *Claims) Claimants(channel string) []string {
	now := c.Now()
	c.mu.RLock()
	defer c.mu.RUnlock()
	var out []string
	for name, cl := range c.by[channel] {
		if now.Sub(cl.at) < ClaimKeep {
			out = append(out, name)
		}
	}
	slices.Sort(out)
	return out
}

// PresenceOf is what Holder reads of the presence snapshot.
type PresenceOf interface {
	Get(name string) (Info, bool)
}

// Holder is the crown of channel by the claims (RT-6.38 step 2): of the
// claimants whose presence is fresh by the server's time (younger than window,
// not offline, not bye) and, with member set, that are members of channel, the
// first by (claim time, stream sequence, name); "" for none, and before the
// claims were read. It is the MCP server's natsbus.crown_candidates, first
// entry, except while a handover names its taker (HolderClaim, #597). The MCP server's own view also leaves out a claimant that does not
// stand by the owner rule (lease.standing): where that differs, the bridge
// names another holder than the sessions, so no crown shows and no header
// line is written.
func (c *Claims) Holder(channel string, p PresenceOf, window time.Duration,
	member func(channel, name string) bool) string {
	name, _ := c.HolderClaim(channel, p, window, member)
	return name
}

// HolderClaim is Holder with the holder's claim time, the server's time of its
// latest claim (zero for none); not since when it holds the crown. While a
// handover counts and within its bound (taker) the holder is its taker, from
// the release on (RT-6.38 step 12, RT-6.6, #597), as the MCP server's
// nats_port._view_holder; otherwise the first of the claim order.
func (c *Claims) HolderClaim(channel string, p PresenceOf, window time.Duration,
	member func(channel, name string) bool) (string, time.Time) {
	q := c.Qualified(channel, p, window, member)
	if len(q) == 0 {
		return "", time.Time{}
	}
	if k, ok := c.taker(channel, q); ok {
		return k.Name, k.At
	}
	return q[0].Name, q[0].At
}

// taker is the taker of channel's recorded handover while it names the holder
// (RT-6.38 step 12, #597), as NatsPort._crown_handover with _handover_of reads
// it: the handover younger than HandoverKeep, its taker among the qualified q
// with a pending take (its latest claim marked take, younger than
// TakePending), and the server's time less than two crown beats past the later
// of the release claim and the taker's latest claim, so a late take still gets
// a full bound. The releaser counts within that bound whether it still
// qualifies or left after its release (its bye, a stale presence: release(to=)
// and then session_end is the normal way): the handover was recorded only
// while it was first of the claim order, so it stood when it released
// (_left_releaser); the bridge applies no standing rule (lease.standing).
func (c *Claims) taker(channel string, q []Claimant) (Claimant, bool) {
	c.mu.RLock()
	defer c.mu.RUnlock()
	now := c.now()
	h, ok := c.handovers[channel]
	if !ok || now.Sub(h.at) >= HandoverKeep {
		return Claimant{}, false
	}
	i := slices.IndexFunc(q, func(k Claimant) bool { return k.Name == h.to })
	if i < 0 {
		return Claimant{}, false
	}
	cl, claimed := c.by[channel][h.to]
	// #618: a taker with no claim since the release (its take has not landed)
	// holds as well, within two beats of the release (since stays h.at); a claim
	// at the release's very time counts as one since it, as the MCP server reads it.
	awaited := !claimed || cl.at.Before(h.at)
	if !awaited && (!cl.Take || now.Sub(cl.at) >= TakePending) {
		return Claimant{}, false
	}
	since := h.at
	if cl.at.After(since) {
		since = cl.at
	}
	if now.Sub(since) >= 2*c.beat() {
		return Claimant{}, false
	}
	return q[i], true
}

// Claimant is a crown claimant that qualifies: its NATS name and its claim
// time, the server's time of its latest claim.
type Claimant struct {
	Name string
	At   time.Time
}

// Qualified is every claimant of channel that Holder considers, in its order:
// a claim younger than ClaimKeep, a fresh presence (younger than window, not
// offline, not bye) and, with member set, a member of channel; ordered by
// (claim time, stream sequence, name). nil before the claims were read. The
// crown record signs this list (RT-6.38 step 11); a reading session applies the
// home's own standing rule (lease.standing) to it with its own trust, which
// looks at every candidate, not only the first that stands.
func (c *Claims) Qualified(channel string, p PresenceOf, window time.Duration,
	member func(channel, name string) bool) []Claimant {
	if !c.Read() {
		return nil
	}
	c.mu.RLock()
	defer c.mu.RUnlock()
	return qualified(c.by[channel], channel, p, window, member, c.now())
}

// qualified is Qualified over one channel's claims at the server's time now.
func qualified(claims map[string]claim, channel string, p PresenceOf, window time.Duration,
	member func(channel, name string) bool, now time.Time) []Claimant {
	type cand struct {
		name string
		cl   claim
	}
	var cands []cand
	for name, cl := range claims {
		if now.Sub(cl.at) < ClaimKeep {
			cands = append(cands, cand{name, cl})
		}
	}
	slices.SortFunc(cands, func(a, b cand) int {
		if d := a.cl.at.Compare(b.cl.at); d != 0 {
			return d
		}
		switch {
		case a.cl.seq < b.cl.seq:
			return -1
		case a.cl.seq > b.cl.seq:
			return 1
		}
		return strings.Compare(a.name, b.name)
	})
	var out []Claimant
	for _, k := range cands {
		info, ok := p.Get(k.name)
		// As crown_candidates: a presence of window or older does not count.
		if !ok || info.At.IsZero() || now.Sub(info.At) >= window ||
			info.Status == Offline || info.Status == Bye {
			continue
		}
		if member != nil && !member(channel, k.name) {
			continue
		}
		out = append(out, Claimant{Name: k.name, At: k.cl.at})
	}
	return out
}
