package main

import (
	"context"
	"io"
	"log/slog"
	"sync"
	"testing"
	"time"

	"github.com/dembaca/choirbus/services/bridge/internal/agentbots"
	"github.com/dembaca/choirbus/services/bridge/internal/config"
	"github.com/dembaca/choirbus/services/bridge/internal/homes"
	"github.com/dembaca/choirbus/services/bridge/internal/mm"
	"github.com/dembaca/choirbus/services/bridge/internal/presence"
)

func TestPiece9NeedsTheAgentsOwnBots(t *testing.T) {
	p := newPiece9(config.Config{}, homes.Fixed("home"), slog.New(slog.NewTextHandler(io.Discard, nil)),
		mm.New("http://127.0.0.1:1", "x"), nil, presence.New(), &presence.Switches{}, &presence.Claims{})
	if p != nil || len(p.handlers()) != 0 || p.shownStore() != nil {
		t.Fatal("piece 9 runs without the agents' own bots")
	}
	p.run(context.Background(), &sync.WaitGroup{}) // nothing to run
	if p.on() {
		t.Fatal("piece 9 on without the agents' own bots")
	}
}

// Without the agents' own bots (how the lab runs the bridge) the request
// wiring in run adds the permission, history and file pieces to what piece 9
// returns; that map must accept them (plan B request scaffold, ADR-014 phase 5;
// seen as "assignment to entry in nil map" on 0.105.0).
func TestPiece9HandlersAcceptOtherPiecesWithoutBots(t *testing.T) {
	h := (*piece9)(nil).handlers()
	if h == nil {
		t.Fatal("handlers is nil without the agents' own bots")
	}
	h["permission"] = nil
	h["history"] = nil
	h["file"] = nil
	h["goal"] = nil
	if len(h) != 4 {
		t.Fatalf("handlers = %v", h)
	}
}

// While no served home has piece 9 on and no crown record is served, the
// claims reader makes no consumer (a nil connection would panic) and logs
// nothing; it ends with its context (RT-6.38 step 1).
func TestTheClaimsReaderWaitsForPiece9(t *testing.T) {
	sw := &presence.Switches{}
	p := newPiece9(config.Config{Deliver: "deliver.bridge"}, homes.Fixed("home", "other"),
		slog.New(slog.NewTextHandler(io.Discard, nil)), mm.New("http://127.0.0.1:1", "x"),
		&agentbots.Bots{}, presence.New(), sw, &presence.Claims{})
	if p == nil || p.handlers()["header"] == nil || p.shownStore() == nil {
		t.Fatal("piece 9 is not wired with the agents' own bots")
	}
	if p.on() {
		t.Fatal("on without a record")
	}
	sw.Observed("other", []int{2, 4}, time.Now())
	if p.on() {
		t.Fatal("on without piece 9")
	}
	ctx, cancel := context.WithCancel(context.Background())
	var wg sync.WaitGroup
	p.run(ctx, &wg)
	(&crownClaims{claims: p.claims, deliver: "deliver.bridge.crown",
		log: slog.New(slog.NewTextHandler(io.Discard, nil)), want: p.on}).run(ctx, &wg, nil)
	time.Sleep(50 * time.Millisecond)
	cancel()
	done := make(chan struct{})
	go func() { wg.Wait(); close(done) }()
	select {
	case <-done:
	case <-time.After(15 * time.Second):
		t.Fatal("run did not end with its context")
	}
	sw.Observed("other", []int{9}, time.Now())
	if !p.on() {
		t.Fatal("piece 9 on in a served home reads off")
	}
}

// #597: the status mirror, the header writer, the goal writer and the claims
// count a membership as the crown records do, so a claimant first in the claim
// order that is no member of the home is skipped; the claims carry the claim
// order's rule for their handovers and the hosts' crown beat.
func TestTheCrownsMembershipIsWired(t *testing.T) {
	now := time.Now()
	snap := presence.New()
	snap.Observed("a", "o", "", presence.Online, now)
	snap.Observed("b", "o", "", presence.Online, now)
	snap.ObservedMember("home", "b", now, 1)
	cfg := config.Config{CrownBeat: 30 * time.Second}
	set := homes.Fixed("home")
	claims := newClaims(cfg, snap)
	if claims.Presence == nil || claims.Member == nil || claims.MembersRead == nil || claims.PresencesRead == nil ||
		claims.Beat != 30*time.Second {
		t.Fatalf("claims %+v", claims)
	}
	claims.Clock = func() time.Time { return now }
	claims.Begin()
	claims.Observed("home", "a", 1, now.Add(-2*time.Hour)) // first, no member
	claims.Observed("home", "b", 2, now.Add(-time.Hour))
	claims.Seed(now)
	claims.Commit()
	p := newPiece9(cfg, set, slog.New(slog.NewTextHandler(io.Discard, nil)), mm.New("http://127.0.0.1:1", "x"),
		&agentbots.Bots{}, snap, &presence.Switches{}, claims)
	gw := goalWriter(set, cfg, claims, snap, nil)
	for what, read := range map[string]func() bool{
		"claims": claims.MembersRead, "status": p.mirror.MembersRead, "header": p.writer.MembersRead, "goal": gw.MembersRead,
	} {
		if read == nil || read() {
			t.Fatalf("%s: the memberships' read is not wired", what)
		}
	}
	snap.MarkMembersRead()
	if !claims.MembersRead() {
		t.Fatal("the memberships read but not seen")
	}
	for what, member := range map[string]func(string, string) bool{
		"claims": claims.Member, "status": p.mirror.Member, "header": p.writer.Member, "goal": gw.Member,
	} {
		if member == nil {
			t.Fatalf("%s: no membership", what)
		}
		if got := claims.Holder("home", snap, presence.CrownWindow, member); got != "b" {
			t.Errorf("%s: holder %q", what, got)
		}
	}
}
