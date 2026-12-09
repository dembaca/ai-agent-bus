package main

import (
	"context"
	"log/slog"
	"sync"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/dembaca/choirbus/services/bridge/internal/config"
	"github.com/dembaca/choirbus/services/bridge/internal/goal"
	"github.com/dembaca/choirbus/services/bridge/internal/homes"
	"github.com/dembaca/choirbus/services/bridge/internal/presence"
)

// switchWait is how often crownClaims looks whether the claims are wanted yet.
const switchWait = 5 * time.Second

// crownClaims reads the crown claims (RT-6.38 step 1) through the bridge's own
// consumer, bridge_crown, made at every start, into the one view that both
// piece 9 (the crown its bots show, the header line), the crown records
// (RT-6.26, the read route /register/v1/crowns/<channel id>) and the goal
// record's writer (RT-6.46) read. The consumer is made only once want says the
// claims are needed: piece 9 on in a served home, the crown records served (the
// commands' listener on), or the goal writer wired (the request prefix set,
// which CB_BRIDGE_REQ_PREFIX defaults to `req`, so in practice at every start).
// A bridge whose NATS user lacks the right therefore logs the reader's error at
// most once a minute from its start.
type crownClaims struct {
	claims  *presence.Claims
	deliver string // deliver.bridge.crown
	log     *slog.Logger
	want    func() bool
}

// run reads the claims until ctx ends.
func (c *crownClaims) run(ctx context.Context, wg *sync.WaitGroup, nc *nats.Conn) {
	cr := &presence.ClaimsReader{Log: c.log, Deliver: c.deliver, Stream: "PRESENCE", Into: c.claims}
	wg.Add(1)
	go func() {
		defer wg.Done()
		t := time.NewTicker(switchWait)
		defer t.Stop()
		for !c.want() {
			select {
			case <-ctx.Done():
				return
			case <-t.C:
			}
		}
		c.log.Info("bridge: reading the crown claims (plan B piece 9 on in a served home, the crown records served, or the goal record's writer wired)")
		if err := cr.Run(ctx, nc); err != nil && ctx.Err() == nil {
			c.log.Error("bridge: the crown claims stopped", "error", err)
		}
	}()
}

// newClaims are the crown claims with the claim order's own rule over the
// presences and memberships the bridge reads, and the hosts' crown beat, so a
// handover names its taker the holder for piece 9's crown and header line and
// for the goal record (RT-6.38 step 12, #597).
func newClaims(cfg config.Config, snapshot *presence.Snapshot) *presence.Claims {
	return &presence.Claims{Presence: snapshot, Member: snapshot.CrownMember, MembersRead: snapshot.MembersRead,
		PresencesRead: snapshot.PresencesRead, Beat: cfg.CrownBeat}
}

// goalWriter is the goal record's writer (RT-6.46): the home's crown holder by
// the claims, a member of the home as the crown records count it (#597).
func goalWriter(set *homes.Set, cfg config.Config, claims *presence.Claims, snapshot *presence.Snapshot,
	pub goal.Publisher) *goal.Writer {
	return &goal.Writer{Homes: set, Claims: claims, Presence: snapshot, Member: snapshot.CrownMember,
		MembersRead: snapshot.MembersRead, Prefix: cfg.GoalsPrefix, Publisher: pub}
}

// crownView is the crown records' view (RT-6.26, RT-6.38 step 11): the claims,
// the presences and the memberships the bridge reads, the login service's
// attestations and the plan B records (#400), and nc's state, so a record
// answers 503 while the connection is not connected.
func crownView(set *homes.Set, claims *presence.Claims, snapshot *presence.Snapshot,
	attests *presence.Attestations, planb *presence.Switches, nc *nats.Conn,
	log *slog.Logger, channelID func(context.Context, string) (string, error)) *presence.CrownView {
	return &presence.CrownView{Homes: set, Claims: claims, Presence: snapshot, Attest: attests,
		Switches: planb, Log: log, Connected: nc.IsConnected, ChannelID: channelID}
}

// unreadOnDisconnect marks the claims and the attestations unread whenever nc
// drops (RT-6.38 step 11, #400): after a reconnect they count again only from
// their reader's next caught-up point (an idle heartbeat with nothing lost, or
// a new consumer's replay), never as they stood before the outage. Piece 9 and
// the crown records both read the claims, so both say "not read yet"
// meanwhile; the crown records wait for the attestations too.
func unreadOnDisconnect(nc *nats.Conn, claims *presence.Claims, attests *presence.Attestations) {
	nc.SetDisconnectErrHandler(func(*nats.Conn, error) {
		claims.Unread()
		attests.Unread()
	})
}
