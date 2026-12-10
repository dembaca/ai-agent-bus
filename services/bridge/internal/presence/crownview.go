package presence

import (
	"context"
	"errors"
	"log/slog"
	"strings"
	"sync"
	"time"

	"github.com/dembaca/choirbus/services/bridge/internal/homes"
)

// MaxCandidates caps the candidates a crown record lists (RT-6.38 step 11). It
// equals core.MaxCrownCandidates (a test pins it) and the MCP server's
// attest.CROWN_MAX_CANDIDATES. A longer list is cut, never paged: a reader
// that would need what was cut names no holder (fails closed).
const MaxCandidates = 16

// CrownWindow is how young a holder's presence must be: the MCP server's
// PRESENCE_FRESH_SEC (RT-6.38 step 2).
const CrownWindow = 90 * time.Second

// ResolveRetry is how long a home whose channel id could not be resolved waits
// before CrownView asks again: a record read is unauthenticated, so a failing
// lookup must not cost a Mattermost call per request.
const ResolveRetry = 30 * time.Second

// ResolveTimeout bounds one channel id lookup. It runs off the request's
// context: a client that aborts its request must not leave a failure behind.
const ResolveTimeout = 5 * time.Second

// ErrClaimsUnread: the bridge cannot say who holds the crown yet (neither one
// nor none): the crown claims or the memberships were not read to their end
// since the start, or the snapshot has no server time.
var ErrClaimsUnread = errors.New("the crown claims are not read yet")

// ErrNATSDown: the bridge's NATS connection is not connected, so its view of
// the claims and the presences may be stale (neither one nor none).
var ErrNATSDown = errors.New("the bridge's NATS connection is down")

// ErrHomeUnresolved: a home's channel id could not be resolved, so whether the
// channel is that home is not known yet.
var ErrHomeUnresolved = errors.New("a home's channel id is not resolved yet")

// ErrRecordsMissing: the login service writes records (RT-6.38 step 1, #400),
// and a qualified claimant has none that is fresh (not read yet, expired, an
// outage of the login service), so nobody can tell who stands (neither one nor
// none): the sessions' own view is unknown then too (NatsPort.crown_view).
var ErrRecordsMissing = errors.New("a crown claimant's login record is missing or expired")

// RecordsPiece is plan B piece 4 (inbound.ProofPiece, a test pins it): with it
// on in a home, the home counts as having records even before one was seen, as
// the MCP server's NatsPort._records_on.
const RecordsPiece = 4

// Candidate is one qualified claimant of a home's crown.
type Candidate struct {
	Name string // its NATS name
	// Owner is its owner anchor: with records on the one its fresh attestation
	// names (which must equal its presence subject's), otherwise the one from its
	// presence subject, decoded; "" for none or one that is no anchor.
	Owner string
	Since time.Time // its claim time (its latest claim)
}

// Crown is one home's crown as the bridge's view has it: the candidates in the
// RT-6.38 order, at most MaxCandidates, Truncated when more qualified. The
// bridge does not pick the holder: the home's standing rule (lease.standing)
// depends on the reading session's trust, so each session applies that rule to
// the whole list itself (the owner's decision of 2026-11-29). No candidate:
// nobody.
type Crown struct {
	Home       string // the home's channel name, lower case
	Candidates []Candidate
	Truncated  bool
}

// Holder is the first candidate's name, "" for none: the holder by the claims
// alone, before any owner rule.
func (c Crown) Holder() string {
	if len(c.Candidates) == 0 {
		return ""
	}
	return c.Candidates[0].Name
}

// CrownView is the crown candidates of each home the bridge bridges over NATS (RT-6.38
// step 2), for the signed crown record (RT-6.26): computed at each call from
// the claims, the presences and the memberships the bridge reads on NATS,
// never from Mattermost. Only the homes' channel ids come from ChannelID: the
// bridge resolves each once and keeps it; one lookup at a time per home, off
// the request's context, and a failed one is asked again only after
// ResolveRetry and logged once until it succeeds (RT-6.38 step 11).
type CrownView struct {
	Homes     *homes.Set
	Claims    *Claims
	Presence  *Snapshot
	ChannelID func(ctx context.Context, home string) (string, error)
	// Connected says whether the bridge's NATS connection is up. While it is
	// down, and while it is nil (no connection wired), every home's record is
	// not known (503): the view fails closed.
	Connected func() bool
	// Attest is the login service's attestations (RT-6.38 step 1, #400). While
	// it is nil or its first replay is not read, and while Switches is nil or
	// not caught up, every home's record is not known (503).
	Attest *Attestations
	// Switches is the plan B records: piece 4 on in a home turns its records on.
	Switches *Switches
	Log      *slog.Logger // nil: slog.Default()
	// Clock is the local clock for ResolveRetry; nil is time.Now.
	Clock func() time.Time

	mu     sync.Mutex
	ids    map[string]string    // home -> its resolved channel id
	tried  map[string]time.Time // home -> when its lookup began (in flight) or last failed
	logged map[string]bool      // home -> its failure was logged since the last success
	// missing is, per home, the claimants without a fresh record last logged
	// (ErrRecordsMissing): a log line only when that set changes.
	missing map[string]string
}

// noteMissing logs which claimants of home have no fresh record, once per
// change of that set; names "" clears it.
func (v *CrownView) noteMissing(home, names string) {
	v.mu.Lock()
	if v.missing == nil {
		v.missing = map[string]string{}
	}
	same := v.missing[home] == names
	v.missing[home] = names
	v.mu.Unlock()
	if same || names == "" {
		return
	}
	log := v.Log
	if log == nil {
		log = slog.Default()
	}
	log.Warn("crown record: not known, a claimant has no fresh login record (RT-6.38)",
		"home", home, "claimants", names)
}

func (v *CrownView) now() time.Time {
	if v.Clock != nil {
		return v.Clock()
	}
	return time.Now()
}

// resolve is home's channel id, false while it is not known. The retry window
// is reserved before the call, so concurrent requests make one Mattermost call
// and one log line; they answer 503 meanwhile.
func (v *CrownView) resolve(ctx context.Context, home string) (string, bool) {
	v.mu.Lock()
	if id, ok := v.ids[home]; ok {
		v.mu.Unlock()
		return id, true
	}
	if at, ok := v.tried[home]; ok && v.now().Sub(at) < ResolveRetry {
		v.mu.Unlock()
		return "", false
	}
	if v.tried == nil {
		v.tried, v.ids, v.logged = map[string]time.Time{}, map[string]string{}, map[string]bool{}
	}
	v.tried[home] = v.now()
	v.mu.Unlock()

	lctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), ResolveTimeout)
	id, err := v.ChannelID(lctx, home)
	cancel()

	v.mu.Lock()
	if err == nil {
		v.ids[home] = id
		delete(v.tried, home)
		delete(v.logged, home)
		v.mu.Unlock()
		return id, true
	}
	// any error is a failure with its retry window: the lookup's context is
	// detached, so the caller's cancel never reaches it
	v.tried[home] = v.now()
	first := !v.logged[home]
	v.logged[home] = true
	v.mu.Unlock()
	if first {
		log := v.Log
		if log == nil {
			log = slog.Default()
		}
		log.Error("crown records: the home's channel id cannot be resolved; its record answers 503 until it is",
			"home", home, "error", err)
	}
	return "", false
}

// Of is the crown of the home whose Mattermost channel id is channelID; ok
// false when it is no home of the bridge. ErrClaimsUnread before the claims,
// the memberships, the attestations and the plan B records were read;
// ErrRecordsMissing while the home has records on and a qualified claimant's
// record is missing or expired; ErrNATSDown while the NATS connection is
// down or not wired; ErrHomeUnresolved when no home matches and
// a home's id is not resolved.
func (v *CrownView) Of(ctx context.Context, channelID string) (Crown, bool, error) {
	unresolved := false
	for _, home := range v.Homes.List() {
		id, ok := v.resolve(ctx, home)
		if !ok {
			unresolved = true
			continue
		}
		if id != channelID {
			continue
		}
		if v.Connected == nil || !v.Connected() {
			return Crown{}, false, ErrNATSDown
		}
		if v.Claims == nil || !v.Claims.Read() || v.Presence == nil ||
			!v.Presence.MembersRead() || v.Presence.ServerNow().IsZero() ||
			v.Attest == nil || !v.Attest.Read() || v.Switches == nil || !v.Switches.CaughtUp() {
			return Crown{}, false, ErrClaimsUnread
		}
		// The raw claim order, never the handover's taker: the record lists every
		// candidate, and a reading session applies its own view to it (RT-6.38
		// step 12).
		q := v.Claims.Qualified(home, v.Presence, CrownWindow, v.Presence.CrownMember)
		// As NatsPort.crown_view (#397, #400): with records on, a qualified
		// claimant without a fresh record makes the crown not known, so a login
		// service outage never lets the record name a holder the sessions do not
		// see; one whose record names another owner than its presence subject
		// does not stand at all, so it is left out. The check runs over every
		// qualified claimant, also those a cut list leaves out.
		// A plan B record older than PlanBStale reads as piece 4 off, so records then
		// turn on only by an attestation seen, as on the MCP side.
		records := v.Attest.Seen() || v.Switches.On(RecordsPiece, home)
		owner := map[string]string{}
		if records {
			var unread []string
			kept := q[:0:0]
			for _, k := range q {
				a, ok := v.Attest.Get(k.Name)
				if !ok {
					unread = append(unread, k.Name)
					continue
				}
				info, _ := v.Presence.Get(k.Name)
				if a.Owner != OwnerAnchor(info.Owner) {
					continue
				}
				owner[k.Name] = a.Owner
				kept = append(kept, k)
			}
			if len(unread) > 0 {
				v.noteMissing(home, strings.Join(unread, ", "))
				return Crown{}, false, ErrRecordsMissing
			}
			q = kept
		}
		v.noteMissing(home, "")
		c := Crown{Home: home}
		if len(q) > MaxCandidates {
			q, c.Truncated = q[:MaxCandidates], true
		}
		for _, k := range q {
			cand := Candidate{Name: k.Name, Since: k.At}
			if records {
				cand.Owner = owner[k.Name]
			} else if info, ok := v.Presence.Get(k.Name); ok && attestAnchorRE.MatchString(OwnerAnchor(info.Owner)) {
				// An owner that is no anchor by the login service's rule is none: a
				// reader refuses a record with one, which would hide every candidate.
				cand.Owner = OwnerAnchor(info.Owner)
			}
			c.Candidates = append(c.Candidates, cand)
		}
		return c, true, nil
	}
	if unresolved {
		return Crown{}, false, ErrHomeUnresolved
	}
	return Crown{}, false, nil
}
