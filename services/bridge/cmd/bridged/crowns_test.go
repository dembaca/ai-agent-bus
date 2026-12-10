package main

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"net"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"

	"github.com/dembaca/choirbus/services/bridge/internal/homes"
	"github.com/dembaca/choirbus/services/bridge/internal/presence"
)

const crownHomeID = "c1111111111111111111111111"

func startNATS(t *testing.T, port int) *natsserver.Server {
	t.Helper()
	srv, err := natsserver.NewServer(&natsserver.Options{Host: "127.0.0.1", Port: port, NoLog: true, NoSigs: true})
	if err != nil {
		t.Fatal(err)
	}
	go srv.Start()
	if !srv.ReadyForConnections(5 * time.Second) {
		t.Fatal("nats-server not ready")
	}
	t.Cleanup(srv.Shutdown)
	return srv
}

func waitUntil(t *testing.T, what string, ok func() bool) {
	t.Helper()
	deadline := time.Now().Add(10 * time.Second)
	for !ok() {
		if time.Now().After(deadline) {
			t.Fatal(what)
		}
		time.Sleep(10 * time.Millisecond)
	}
}

// RT-6.38 step 11, #390: the crown records' view as run() wires it. It reads
// the connection's own state, so a record is not known (503) while NATS is
// down; a dropped connection marks the claims unread, so after the reconnect
// the record names nobody from before the outage until the reader commits
// the claims again.
func TestTheCrownViewFollowsTheNATSConnection(t *testing.T) {
	srv := startNATS(t, -1)
	nc, err := nats.Connect(srv.ClientURL(), nats.MaxReconnects(-1), nats.ReconnectWait(20*time.Millisecond))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	claims := &presence.Claims{}
	attests := recordsRead()
	unreadOnDisconnect(nc, claims, attests)
	claims.Begin()
	claims.Observed("home", "agent-a", 1, time.Now().Add(-time.Minute))
	claims.Seed(time.Now())
	claims.Commit()
	snap := presence.New()
	snap.Seed(time.Now())
	snap.Observed("agent-a", "anchor~a", "", presence.Online, time.Now())
	snap.ObservedMember("home", "agent-a", time.Now().Add(-time.Hour), 1)
	snap.MarkMembersRead()
	v := crownView(homes.Fixed("home"), claims, snap, attests, switchesRead(), nc, slog.New(slog.NewTextHandler(io.Discard, nil)),
		func(context.Context, string) (string, error) { return crownHomeID, nil })
	ctx := context.Background()
	if c, ok, err := v.Of(ctx, crownHomeID); err != nil || !ok || c.Holder() != "agent-a" {
		t.Fatalf("connected: %+v %v %v", c, ok, err)
	}

	p := srv.Addr().(*net.TCPAddr).Port
	srv.Shutdown()
	waitUntil(t, "the claims stayed read after the drop", func() bool { return !claims.Read() })
	if _, ok, err := v.Of(ctx, crownHomeID); ok || !errors.Is(err, presence.ErrNATSDown) {
		t.Fatalf("down: %v %v", ok, err)
	}

	startNATS(t, p)
	waitUntil(t, "no reconnect", nc.IsConnected)
	if _, ok, err := v.Of(ctx, crownHomeID); ok || !errors.Is(err, presence.ErrClaimsUnread) {
		t.Fatalf("reconnected, before the reader caught up: %v %v", ok, err)
	}
	claims.Commit() // the claims reader's next caught-up point
	if _, ok, err := v.Of(ctx, crownHomeID); ok || !errors.Is(err, presence.ErrClaimsUnread) {
		t.Fatalf("reconnected, before the attestations caught up (#400): %v %v", ok, err)
	}
	attests.CaughtUp() // the attestation reader's
	if c, ok, err := v.Of(ctx, crownHomeID); err != nil || !ok || c.Holder() != "agent-a" {
		t.Fatalf("caught up: %+v %v %v", c, ok, err)
	}
}

// recordsRead and switchesRead are replays read to their end that held no
// attestation and no plan B record (#400).
func recordsRead() *presence.Attestations {
	a := &presence.Attestations{Now: time.Now}
	a.CaughtUp()
	return a
}

func switchesRead() *presence.Switches {
	s := &presence.Switches{}
	s.Commit()
	return s
}
