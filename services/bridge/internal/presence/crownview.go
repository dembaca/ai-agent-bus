package presence

import (
	"context"
	"errors"
	"log/slog"
	"sync"
	"time"
)

// CrownWindow is how young a holder's presence must be: the MCP server's
// PRESENCE_FRESH_SEC (RT-6.38 step 2).
const CrownWindow = 90 * time.Second

// ResolveRetry is how long a home whose channel id could not be resolved waits
// before CrownView asks again: a record read is unauthenticated, so a failing
// lookup must not cost a Mattermost call per request.
const ResolveRetry = 30 * time.Second

// ErrClaimsUnread: the bridge cannot say who holds the crown yet (neither one
// nor none): the crown claims or the memberships were not read to their end
// since the start, or the snapshot has no server time.
var ErrClaimsUnread = errors.New("the crown claims are not read yet")

// ErrHomeUnresolved: a home's channel id could not be resolved, so whether the
// channel is that home is not known yet.
var ErrHomeUnresolved = errors.New("a home's channel id is not resolved yet")

// Crown is one home's crown as the bridge's view has it.
type Crown struct {
	Home   string    // the home's channel name, lower case
	Holder string    // the holder's NATS name, "" for none
	Owner  string    // the holder's owner anchor from its presence subject, decoded
	Since  time.Time // the holder's claim time (its latest claim), zero for none
}

// CrownView is the crown of each home the bridge bridges over NATS (RT-6.38
// step 2), for the signed crown record (RT-6.26): computed at each call from
// the claims, the presences and the memberships the bridge reads on NATS,
// never from Mattermost. Only the homes' channel ids come from ChannelID (the
// bridge resolves each once; a failed lookup is asked again after
// ResolveRetry and logged once until it succeeds).
type CrownView struct {
	Homes     []string
	Claims    *Claims
	Presence  *Snapshot
	ChannelID func(ctx context.Context, home string) (string, error)
	Log       *slog.Logger // nil: slog.Default()
	// Clock is the local clock for ResolveRetry; nil is time.Now.
	Clock func() time.Time

	mu     sync.Mutex
	failed map[string]time.Time // home -> when its lookup last failed
}

func (v *CrownView) resolve(ctx context.Context, home string) (string, bool) {
	now := time.Now
	if v.Clock != nil {
		now = v.Clock
	}
	v.mu.Lock()
	at, had := v.failed[home]
	v.mu.Unlock()
	if had && now().Sub(at) < ResolveRetry {
		return "", false
	}
	id, err := v.ChannelID(ctx, home)
	v.mu.Lock()
	defer v.mu.Unlock()
	if err != nil {
		if v.failed == nil {
			v.failed = map[string]time.Time{}
		}
		if !had {
			log := v.Log
			if log == nil {
				log = slog.Default()
			}
			log.Error("crown records: the home's channel id cannot be resolved; its record answers 503 until it is",
				"home", home, "error", err)
		}
		v.failed[home] = now()
		return "", false
	}
	if had {
		delete(v.failed, home)
	}
	return id, true
}

// Of is the crown of the home whose Mattermost channel id is channelID; ok
// false when it is no home of the bridge. ErrClaimsUnread before the claims
// and the memberships were read; ErrHomeUnresolved when no home matches and
// a home's id is not resolved.
func (v *CrownView) Of(ctx context.Context, channelID string) (Crown, bool, error) {
	unresolved := false
	for _, home := range v.Homes {
		id, ok := v.resolve(ctx, home)
		if !ok {
			unresolved = true
			continue
		}
		if id != channelID {
			continue
		}
		if v.Claims == nil || !v.Claims.Read() || v.Presence == nil ||
			!v.Presence.MembersRead() || v.Presence.ServerNow().IsZero() {
			return Crown{}, false, ErrClaimsUnread
		}
		member := func(channel, name string) bool { return v.Presence.MemberWithin(channel, name, ClaimKeep) }
		holder, since := v.Claims.HolderClaim(home, v.Presence, CrownWindow, member)
		c := Crown{Home: home, Holder: holder, Since: since}
		if holder != "" {
			if info, ok := v.Presence.Get(holder); ok {
				c.Owner = OwnerAnchor(info.Owner)
			}
		}
		return c, true, nil
	}
	if unresolved {
		return Crown{}, false, ErrHomeUnresolved
	}
	return Crown{}, false, nil
}
