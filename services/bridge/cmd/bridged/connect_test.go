package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"sync"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nkeys"

	"github.com/dembaca/choirbus/services/bridge/internal/config"
	"github.com/dembaca/choirbus/services/bridge/internal/homes"
	"github.com/dembaca/choirbus/services/bridge/internal/reader"
)

// #318, RT-6.36 step 9: through the login service's callout the bridge's login
// is refused while the login service is down or its brake is on. The bridge
// keeps trying past the same refusal twice (nats.go would close the connection
// for good) and is connected again once a login is accepted.
func TestTheBridgeKeepsTryingARefusedLogin(t *testing.T) {
	kp, err := nkeys.CreateUser()
	if err != nil {
		t.Fatal(err)
	}
	seed, _ := kp.Seed()
	pub, _ := kp.PublicKey()
	other, _ := nkeys.CreateUser()
	otherPub, _ := other.PublicKey()
	dir := t.TempDir()
	seedFile := filepath.Join(dir, "bridge.nk")
	if err := os.WriteFile(seedFile, seed, 0o600); err != nil {
		t.Fatal(err)
	}
	conf := filepath.Join(dir, "nats.conf")
	users := func(key string) {
		t.Helper()
		body := fmt.Sprintf("port: -1\nhost: 127.0.0.1\nauthorization { users: [ { nkey: %q } ] }\n", key)
		if err := os.WriteFile(conf, []byte(body), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	users(pub)
	opts, err := natsserver.ProcessConfigFile(conf)
	if err != nil {
		t.Fatal(err)
	}
	opts.NoLog, opts.NoSigs = true, true
	srv, err := natsserver.NewServer(opts)
	if err != nil {
		t.Fatal(err)
	}
	go srv.Start()
	if !srv.ReadyForConnections(5 * time.Second) {
		t.Fatal("nats-server not ready")
	}
	t.Cleanup(srv.Shutdown)

	nc, err := connect(config.Config{NATSURL: srv.ClientURL(), SeedFile: seedFile, Inbox: "_INBOX_bridge"})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	var mu sync.Mutex
	refused := 0
	nc.SetErrorHandler(func(_ *nats.Conn, _ *nats.Subscription, err error) {
		if errors.Is(err, nats.ErrAuthorization) {
			mu.Lock()
			refused++
			mu.Unlock()
		}
	})
	count := func() int { mu.Lock(); defer mu.Unlock(); return refused }

	// The bridge's key is no longer accepted: the connection drops and each
	// login is refused.
	users(otherPub)
	if err := srv.Reload(); err != nil {
		t.Fatal(err)
	}
	_ = nc.ForceReconnect() // as at a home change; the reload may have dropped it already
	deadline := time.Now().Add(15 * time.Second)
	for count() < 3 {
		if time.Now().After(deadline) {
			t.Fatalf("%d refusals seen, status %v", count(), nc.Status())
		}
		if nc.IsClosed() {
			t.Fatalf("the connection closed after %d refusals: the bridge would stay without NATS", count())
		}
		time.Sleep(20 * time.Millisecond)
	}
	if nc.IsClosed() {
		t.Fatal("the connection closed after the refusals")
	}

	// Accepted again: the bridge is back without a restart.
	users(pub)
	if err := srv.Reload(); err != nil {
		t.Fatal(err)
	}
	deadline = time.Now().Add(15 * time.Second)
	for !nc.IsConnected() {
		if time.Now().After(deadline) || nc.IsClosed() {
			t.Fatalf("not connected again once the login is accepted: %v", nc.Status())
		}
		time.Sleep(20 * time.Millisecond)
	}
}

// #318, RT-6.36 step 9: a home whose reader stopped (a right not there yet)
// tries again when the bridge connects again, not only after carrierRetry: a
// new home's rights come with the reconnect.
func TestCarrierTriesAStoppedHomeAgainAtAReconnect(t *testing.T) {
	srv := startNATS(t, -1)
	nc, err := nats.Connect(srv.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	quiet := slog.New(slog.NewTextHandler(io.Discard, nil))
	var mu sync.Mutex
	stuck := false
	var r *reader.Reader
	ready := make(chan struct{})
	woke := &reconnects{}
	c := &carrier{set: homes.Fixed("a"), log: quiet, retry: time.Hour, reconnected: woke,
		stuck: func(on bool) { mu.Lock(); stuck = on; mu.Unlock() },
		pipeline: func(home string) (*reader.Reader, *reader.FilterCheck) {
			// The first run fails at once, as a refused subscription would.
			r = &reader.Reader{Home: home, Deliver: "deliver.bridge. not yet", Stream: "BUS", Log: quiet, Ready: ready}
			return r, &reader.FilterCheck{Home: home, Stream: "BUS", Prefix: "bus", Log: quiet,
				Every: time.Hour, Timeout: 200 * time.Millisecond}
		}}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { defer close(done); c.run(ctx, nc) }()
	t.Cleanup(func() {
		cancel()
		select {
		case <-done:
		case <-time.After(5 * time.Second):
		}
	})
	waitUntil(t, "the home stopped", func() bool { mu.Lock(); defer mu.Unlock(); return stuck })

	// The right comes with the reconnect: the reader runs again at once.
	mu.Lock()
	r.Deliver = "deliver.bridge.a"
	mu.Unlock()
	woke.fire()
	waitReady(t, ready)
	waitUntil(t, "subscription on deliver.bridge.a", func() bool { return subsOn(srv, "deliver.bridge.a") == 1 })
	waitUntil(t, "the home no longer stuck", func() bool { mu.Lock(); defer mu.Unlock(); return !stuck })
}
