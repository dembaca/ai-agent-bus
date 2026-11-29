package notices

import (
	"context"
	"errors"
	"log/slog"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
)

// RT-6.35 step 6, the ADR-015 addition of 2026-11-29 (#373): an existing
// bucket with unsafe settings still refuses the start, a misconfiguration
// and no wait; the store is never handed out and nobody tries again.
func TestAnUnsafeBucketStillRefusesTheStart(t *testing.T) {
	nc, js := jsServer(t)
	short := Config()
	short.TTL = time.Hour
	if _, err := js.CreateKeyValue(ctx5(t), short); err != nil {
		t.Fatal(err)
	}
	up := false
	k, err := Starter{JS: js, NC: nc, Log: slog.New(slog.DiscardHandler), Up: func() { up = true }}.Start(ctx5(t))
	if !errors.Is(err, ErrUnsafeBucket) || k != nil || up {
		t.Fatalf("an unsafe bucket: keeper %v, up %v, err %v; want the start refused", k, up, err)
	}
}

// RT-6.35 step 6: without JetStream the start goes on with the store off: a
// write is skipped and counted, one line says so however often it tries, and
// the tries end with the context.
func TestWithoutJetStreamTheStartGoesOnWithTheStoreOff(t *testing.T) {
	srv, err := server.NewServer(&server.Options{Host: "127.0.0.1", Port: -1, NoLog: true, NoSigs: true})
	if err != nil {
		t.Fatal(err)
	}
	go srv.Start()
	if !srv.ReadyForConnections(5 * time.Second) {
		t.Fatal("nats-server not ready")
	}
	t.Cleanup(srv.Shutdown)
	nc, err := nats.Connect(srv.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	logs := &syncBuffer{}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	k, err := Starter{JS: js, NC: nc, Log: slog.New(slog.NewTextHandler(logs, &slog.HandlerOptions{Level: slog.LevelDebug})),
		Try: time.Second, Wait: 20 * time.Millisecond}.Start(ctx)
	if err != nil {
		t.Fatalf("the start refused without JetStream: %v", err)
	}
	if k.Store() != nil {
		t.Fatal("a store without JetStream")
	}
	if _, err := k.Add(ctx5(t), "bob.example", "session", "copied", "", time.Now()); !errors.Is(err, ErrOff) || k.Skipped() != 1 {
		t.Fatalf("a write while off: %v, %d skipped", err, k.Skipped())
	}
	waitFor(t, func() bool { return strings.Count(logs.String(), "tried again") >= 3 }, "three more tries")
	if n := strings.Count(logs.String(), "theft notices for the console are off"); n != 1 {
		t.Fatalf("%d lines that the notices are off, want 1: %s", n, logs.String())
	}
	cancel()
	select {
	case <-k.Done():
	case <-time.After(3 * time.Second):
		t.Fatal("the tries did not end with the context")
	}
}
