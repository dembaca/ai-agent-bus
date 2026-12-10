package commands

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/dembaca/choirbus/services/bridge/internal/homes"
	"github.com/dembaca/choirbus/services/bridge/internal/presence"
	"github.com/dembaca/choirbus/services/bridge/internal/registrar/core"
)

// syncBuffer is a log the readers write from their goroutines.
type syncBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *syncBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *syncBuffer) count(s string) int {
	b.mu.Lock()
	defer b.mu.Unlock()
	return strings.Count(b.buf.String(), s)
}

// documentedBridgePublish is the bridge's publish list as the login service's
// callout issues it, <HOME> as "home".
func documentedBridgePublish(t *testing.T) []string {
	t.Helper()
	// The bridge's rights are its credential's from the login service's callout
	// (#318, RT-6.39 step 7): the fixture its test writes, for the home <HOME>.
	raw, err := os.ReadFile("../../../auth/internal/callout/testdata/bridge_rights.json")
	if err != nil {
		t.Fatalf("the bridge's rights (the login service's callout, #318): %v", err)
	}
	var rights struct{ Publish, Subscribe []string }
	if err := json.Unmarshal(raw, &rights); err != nil {
		t.Fatalf("the bridge's rights: %v", err)
	}
	out := make([]string, 0, len(rights.Publish))
	for _, r := range rights.Publish {
		out = append(out, `"`+strings.ReplaceAll(r, "<HOME>", "home")+`"`) // as the server's conf takes it
	}
	return out
}

// crownServerConf is an in-process server with JetStream: an operator user
// with every right, and the bridge with the documented rights, without the
// bridge_crown create right unless crown.
func crownServerConf(t *testing.T, dir string, crown bool) string {
	t.Helper()
	var publish []string
	found := false
	for _, p := range documentedBridgePublish(t) {
		if strings.Contains(p, ".bridge_crown.") {
			found = true
			if !crown {
				continue
			}
		}
		publish = append(publish, p)
	}
	if !found {
		t.Fatal("the example configuration grants no bridge_crown right")
	}
	return fmt.Sprintf(`
port: -1
host: 127.0.0.1
jetstream { store_dir: %q }
authorization {
  users: [
    { user: operator, password: pw }
    { user: bridge, password: pw, permissions: {
      publish: [ %s ]
      subscribe: [ "_INBOX_bridge.>", "deliver.bridge.>", "req.>" ]
    } }
  ]
}
`, filepath.Join(dir, "js"), strings.Join(publish, ", "))
}

// RT-6.38 step 11, #390 point 5: a bridge whose NATS user lacks the
// bridge_crown create right starts and serves its other records; its crown
// records answer 503 not known yet for as long as the right is missing, the
// claims' error is logged at most once a minute, and once the right is
// granted (a configuration reload, no restart) the records name the holder.
func TestTheBridgeStartsWithoutTheCrownConsumerRight(t *testing.T) {
	dir := t.TempDir()
	conf := filepath.Join(dir, "nats.conf")
	if err := os.WriteFile(conf, []byte(crownServerConf(t, dir, false)), 0o600); err != nil {
		t.Fatal(err)
	}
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
	connect := func(user string, o ...nats.Option) *nats.Conn {
		o = append([]nats.Option{nats.UserInfo(user, "pw"),
			nats.ErrorHandler(func(*nats.Conn, *nats.Subscription, error) {})}, o...)
		nc, err := nats.Connect(srv.ClientURL(), o...)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(nc.Close)
		return nc
	}
	op := connect("operator")
	js, err := jetstream.New(op)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	if _, err := js.CreateStream(ctx, jetstream.StreamConfig{Name: "PRESENCE", Subjects: []string{"presence.>"},
		NoAck: true, MaxMsgsPerSubject: 1, Storage: jetstream.MemoryStorage}); err != nil {
		t.Fatal(err)
	}
	for _, subj := range []string{"presence.crown.home.agent-a", "presence.member.home.agent-a"} {
		if err := op.Publish(subj, []byte(`{"v":1}`)); err != nil {
			t.Fatal(err)
		}
	}
	if err := op.Flush(); err != nil {
		t.Fatal(err)
	}

	bridge := connect("bridge", nats.CustomInboxPrefix("_INBOX_bridge"))
	var logs syncBuffer
	log := slog.New(slog.NewTextHandler(&logs, &slog.HandlerOptions{Level: slog.LevelDebug}))
	var clockMu sync.Mutex
	clock := time.Now()
	now := func() time.Time { clockMu.Lock(); defer clockMu.Unlock(); return clock }

	snap := presence.New()
	members := &presence.MembersReader{Log: log, Deliver: "deliver.bridge.members", Stream: "PRESENCE",
		Into: snap, CaughtUp: make(chan struct{}), Heartbeat: 100 * time.Millisecond, Inactive: 500 * time.Millisecond}
	claims := &presence.Claims{}
	cr := &presence.ClaimsReader{Log: log, Deliver: "deliver.bridge.crown", Stream: "PRESENCE", Into: claims,
		CaughtUp: make(chan struct{}), Heartbeat: 100 * time.Millisecond, Inactive: 500 * time.Millisecond,
		Backoff: 10 * time.Millisecond, Clock: now, CreateWait: 200 * time.Millisecond}
	var wg sync.WaitGroup
	for _, run := range []func(context.Context, *nats.Conn) error{members.Run, cr.Run} {
		wg.Add(1)
		go func() { defer wg.Done(); _ = run(ctx, bridge) }()
	}
	t.Cleanup(func() { cancel(); wg.Wait() })
	select {
	case <-members.CaughtUp:
	case <-time.After(10 * time.Second):
		t.Fatal("the memberships were not read: the bridge's other consumers must work")
	}
	snap.Observed("agent-a", "anchor~a", "", presence.Online, time.Now())

	recNow := testNow
	s := newTestServer(t, nil, &recNow, []string{"mode-a"}, nil, nil)
	s.SetCrowns(&presence.CrownView{Homes: homes.Fixed("home"), Claims: claims, Presence: snap, Attest: noRecords(), Switches: caughtSwitches(), Log: log,
		Connected: bridge.IsConnected,
		ChannelID: func(context.Context, string) (string, error) { return homeChan, nil }})
	cmd, read := s.Commands(), reads(s)

	// Several refused creates: one error line, the rest at debug.
	waitFor := func(what string, ok func() bool) {
		t.Helper()
		deadline := time.Now().Add(15 * time.Second)
		for !ok() {
			if time.Now().After(deadline) {
				t.Fatalf("%s; log:\n%s", what, logs.buf.String())
			}
			time.Sleep(10 * time.Millisecond)
		}
	}
	const errLine, debugLine = "the claims cannot be read", "still cannot be read"
	waitFor("no refused create was retried", func() bool { return logs.count(debugLine) >= 3 })
	if n := logs.count(errLine); n != 1 {
		t.Fatalf("%d error lines within a minute", n)
	}
	if rr := get(t, read, "/register/v1/crowns/"+homeChan); rr.Code != http.StatusServiceUnavailable ||
		!strings.Contains(rr.Body.String(), `"not known yet"`) {
		t.Fatalf("crown without the right: %d %s", rr.Code, rr.Body.String())
	}
	// The other records are served meanwhile.
	if txt := ephemeral(t, slash(t, cmd, "/register/v1/mode", "mode-a", human, modeChan, "coordinator")); !strings.Contains(txt, "coordinator") {
		t.Fatalf("mode command: %s", txt)
	}
	if rr := get(t, read, "/register/v1/modes/"+modeChan); rr.Code != http.StatusOK {
		t.Fatalf("mode record: %d %s", rr.Code, rr.Body.String())
	}
	// A minute later the next refusal is logged again, once.
	clockMu.Lock()
	clock = clock.Add(time.Minute)
	clockMu.Unlock()
	waitFor("no second error line after a minute", func() bool { return logs.count(errLine) == 2 })
	if logs.count(errLine) != 2 {
		t.Fatal("more than one error line in the second minute")
	}

	// The right is granted by a reload: the claims are read without a restart.
	if err := os.WriteFile(conf, []byte(crownServerConf(t, dir, true)), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := srv.Reload(); err != nil {
		t.Fatal(err)
	}
	select {
	case <-cr.CaughtUp:
	case <-time.After(15 * time.Second):
		t.Fatalf("the claims were not read once the right was granted; log:\n%s", logs.buf.String())
	}
	rr := get(t, read, "/register/v1/crowns/"+homeChan)
	c, err := core.VerifyCrown(recordOf(t, rr), testPub(), recNow)
	if err != nil || len(c.Candidates) != 1 || c.Candidates[0].Name != "agent-a" || c.Candidates[0].Owner != "anchor.a" || c.Home != "home" {
		t.Fatalf("crown after the grant: %+v %v", c, err)
	}
}
