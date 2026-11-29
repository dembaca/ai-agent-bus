package presence

import (
	"context"
	"errors"
	"time"
)

// CrownWindow is how young a holder's presence must be: the MCP server's
// PRESENCE_FRESH_SEC (RT-6.38 step 2).
const CrownWindow = 90 * time.Second

// ErrClaimsUnread: the crown claims were not read to their end yet, so no
// holder is known (neither one nor none).
var ErrClaimsUnread = errors.New("the crown claims are not read yet")

// Crown is one home's crown as the bridge's view has it.
type Crown struct {
	Home   string    // the home's channel name, lower case
	Holder string    // the holder's NATS name, "" for none
	Owner  string    // the holder's owner anchor from its presence subject
	Since  time.Time // the server's time of the holder's claim, zero for none
}

// CrownView is the crown of each home the bridge bridges over NATS (RT-6.38
// step 2), for the signed crown record (RT-6.26): computed at each call from
// the claims, the presences and the memberships the bridge reads on NATS,
// never from Mattermost. Only the homes' channel ids come from ChannelID (the
// bridge resolves each once).
type CrownView struct {
	Homes     []string
	Claims    *Claims
	Presence  *Snapshot
	ChannelID func(ctx context.Context, home string) (string, error)
}

// Of is the crown of the home whose Mattermost channel id is channelID; ok
// false when it is no home of the bridge. ErrClaimsUnread before the claims
// were read; an id that could not be resolved, with no other home matching,
// is that error.
func (v *CrownView) Of(ctx context.Context, channelID string) (Crown, bool, error) {
	var resolveErr error
	for _, home := range v.Homes {
		id, err := v.ChannelID(ctx, home)
		if err != nil {
			resolveErr = err
			continue
		}
		if id != channelID {
			continue
		}
		if v.Claims == nil || !v.Claims.Read() {
			return Crown{}, false, ErrClaimsUnread
		}
		member := func(channel, name string) bool { return v.Presence.MemberWithin(channel, name, ClaimKeep) }
		holder, since := v.Claims.HolderClaim(home, v.Presence, CrownWindow, member)
		c := Crown{Home: home, Holder: holder, Since: since}
		if holder != "" {
			if info, ok := v.Presence.Get(holder); ok {
				c.Owner = info.Owner
			}
		}
		return c, true, nil
	}
	return Crown{}, false, resolveErr
}
