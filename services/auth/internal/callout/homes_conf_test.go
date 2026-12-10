package callout

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/dembaca/choirbus/services/auth/internal/consumers"
	"github.com/dembaca/choirbus/services/auth/internal/directory"
	"github.com/dembaca/choirbus/services/auth/internal/homes"
	"github.com/dembaca/choirbus/services/auth/internal/testrealm"
)

// #318, RT-6.50 step 8, with exactly the example configuration's rights: the
// login service's JetStream user watches the directory, publishes a home's
// record, makes its bridge consumer and answers the bridge's two requests in
// the bridge's own inbox; the bridge's user asks them and may publish no home
// record.
func TestTheHomesRunWithTheExamplesRights(t *testing.T) {
	opts, k := exampleConfig(t)
	nc, denied := startExample(t, opts, k)
	mgr, err := consumers.New(nc, consumers.Config{Bus: "bus", Presence: "presence", Log: slogTo(&syncBuffer{})})
	if err != nil {
		t.Fatal(err)
	}
	if err := mgr.EnsureStreams(ctx5(t)); err != nil {
		t.Fatalf("EnsureStreams: %v", err)
	}
	njs, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	dir, err := directory.Open(ctx5(t), njs, "", false)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := dir.Login(ctx5(t), "sub-ann", "ann", "ann"); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	log := slogTo(&syncBuffer{})
	go (&homes.Watcher{Source: dir, Pub: NATSPlanB{NC: nc}, Rooms: mgr, Presence: "presence", Log: log}).Run(ctx)
	go func() { _ = (&homes.Server{Dir: dir, Log: log}).Serve(ctx, nc) }()
	if _, err := dir.PutChannel(ctx5(t), directory.Channel{Name: "dev", Owner: "sub-ann", Members: []string{"sub-ann"},
		Bindings: map[string]string{"mattermost": "dev"}}, 0); err != nil {
		t.Fatal(err)
	}
	stream, err := njs.Stream(ctx5(t), consumers.PresenceStream)
	if err != nil {
		t.Fatal(err)
	}
	var rec homes.Record
	for wait := time.Now().Add(10 * time.Second); ; time.Sleep(50 * time.Millisecond) {
		m, err := stream.GetLastMsgForSubject(ctx5(t), "presence.home.dev.v1")
		if err == nil {
			if err := json.Unmarshal(m.Data, &rec); err != nil {
				t.Fatal(err)
			}
			break
		}
		if time.Now().After(wait) {
			t.Fatalf("no home record: %v", err)
		}
	}
	if rec.Channel != "dev" || rec.State != "active" || rec.Bindings["mattermost"] != "dev" {
		t.Fatalf("record %+v", rec)
	}
	legacy, err := nc.JetStream()
	if err != nil {
		t.Fatal(err)
	}
	for wait := time.Now().Add(10 * time.Second); ; time.Sleep(50 * time.Millisecond) {
		if _, err := legacy.ConsumerInfo(consumers.BusStream, consumers.BridgeConsumerName("dev")); err == nil {
			break
		} else if time.Now().After(wait) {
			t.Fatalf("no bridge consumer: %v", err)
		}
	}

	// The bridge logs in through the callout (#318): its key is the service's
	// Bridge.Nkey, it presents no token, and its credential carries the rights
	// of the homes the directory binds to Mattermost.
	if err := dir.MarkImported(ctx5(t), time.Now()); err != nil {
		t.Fatal(err)
	}
	brake := filepath.Join(t.TempDir(), "brake")
	if err := os.WriteFile(brake, []byte("# nobody stopped\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	chat := testrealm.NewChat()
	svc, err := New(Config{Account: "BUS", Lobby: "lobby", Bridge: Bridge{Nkey: k.bridgePub}}.WithDefaults(), k.issuer, k.xkey,
		testrealm.New(t).Verifier(chat), directory.Channels{Store: dir, Fallback: chat}, NewBrake(brake, nil), log)
	if err != nil {
		t.Fatal(err)
	}
	svcNC, err := nats.Connect(nc.ConnectedUrl(), nats.RootCAs(k.certFile), nats.TLSHandshakeFirst(),
		nats.Nkey(k.svcPub, k.svcUser.Sign))
	if err != nil {
		t.Fatalf("the callout's user cannot connect: %v", err)
	}
	served := make(chan struct{})
	go func() { _ = svc.Serve(ctx, svcNC); close(served) }()
	t.Cleanup(func() { cancel(); <-served; svcNC.Close() })
	if err := svcNC.Flush(); err != nil {
		t.Fatal(err)
	}

	bridgeDenied := make(chan error, 4)
	bnc, err := nats.Connect(nc.ConnectedUrl(), nats.RootCAs(k.certFile), nats.TLSHandshakeFirst(),
		nats.Nkey(k.bridgePub, k.bridgeUser.Sign), nats.MaxReconnects(0), nats.CustomInboxPrefix("_INBOX_bridge"),
		nats.ErrorHandler(func(_ *nats.Conn, _ *nats.Subscription, err error) { bridgeDenied <- err }))
	if err != nil {
		t.Fatalf("the bridge cannot connect: %v", err)
	}
	t.Cleanup(bnc.Close)
	var mem homes.Members
	m, err := bnc.Request(homes.MembersSubject+".dev", []byte("{}"), 5*time.Second)
	if err != nil || json.Unmarshal(m.Data, &mem) != nil || mem.Owner != "ann" || len(mem.Members) != 1 {
		t.Fatalf("members: %v %+v", err, mem)
	}
	var a homes.Answer
	m, err = bnc.Request(homes.ChatIDSubject+".dev", []byte(`{"v":1,"id":"abcdefghijklmnopqrstuvwxyz"}`), 5*time.Second)
	if err != nil || json.Unmarshal(m.Data, &a) != nil || !a.OK {
		t.Fatalf("chat id: %v %+v", err, a)
	}
	// Its own signal for the home it carries is allowed.
	if err := bnc.Publish("presence.bridge.dev.v1", []byte("{}")); err != nil {
		t.Fatal(err)
	}
	_ = bnc.Flush()
	select {
	case err := <-bridgeDenied:
		t.Fatalf("the bridge's own signal: %v", err)
	case <-time.After(300 * time.Millisecond):
	}
	if err := bnc.Publish("presence.home.dev.v1", []byte("{}")); err != nil {
		t.Fatal(err)
	}
	_ = bnc.Flush()
	select {
	case err := <-bridgeDenied:
		if !strings.Contains(err.Error(), "Permissions Violation") {
			t.Fatalf("the bridge's home record: %v", err)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("the bridge may publish a home record")
	}
	noViolation(t, nc, denied, 200*time.Millisecond)
}
