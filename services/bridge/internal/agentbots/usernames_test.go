package agentbots

import (
	"context"
	"errors"
	"slices"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/dembaca/ai-agent-bus/services/bridge/internal/presence"
	"github.com/dembaca/ai-agent-bus/services/bridge/internal/store"
)

// bucket is the bridge's real bucket on an embedded NATS server (#525), and a
// raw handle on it for values the bridge would never write.
func bucket(t *testing.T) (*store.KV, jetstream.KeyValue) {
	t.Helper()
	srv, err := natsserver.NewServer(&natsserver.Options{Host: "127.0.0.1", Port: -1, JetStream: true,
		StoreDir: t.TempDir(), NoLog: true, NoSigs: true})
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
	ctx := context.Background()
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	if err := store.CreateBucket(ctx, js); err != nil { // the operator's step
		t.Fatal(err)
	}
	kv, err := store.Open(ctx, nc, "BUS_BRIDGE")
	if err != nil {
		t.Fatal(err)
	}
	raw, err := js.KeyValue(ctx, "BUS_BRIDGE")
	if err != nil {
		t.Fatal(err)
	}
	return kv, raw
}

// restarted is a bridge started at t0+at whose memory holds no alias: the
// agents' presence records left the stream (#525), only the bucket is there.
func restarted(t *testing.T, f *fakeMM, at time.Duration, u Usernames) (*Bots, *presence.Snapshot, *clock, *Sweeper) {
	t.Helper()
	b, snap, c := emptyWorld(t, f, at)
	b.Aliases = fakeAliases{}
	b.Usernames = u
	return b, snap, c, &Sweeper{Bots: b, Keep: time.Hour, Start: c.now()}
}

// The bucket keeps the same username form the bridge makes bots under.
func TestTheStoresUsernameFormIsTheBridges(t *testing.T) {
	if store.UsernameForm != username.String() {
		t.Fatalf("store %q, agentbots %q", store.UsernameForm, username.String())
	}
}

// RT-6.44 steps 3 and 8, #525: a readable bot the bridge made is kept in its
// bucket; a bridge restarted after the agent's presence records left the
// stream (no alias in memory) still sweeps it after one keep from its start,
// and enables it again when the agent comes back. The entry stays.
func TestRT644AReadableBotIsSweptAfterARestartPastThePresenceAge(t *testing.T) {
	f := newFake(t)
	kv, _ := bucket(t)
	ctx := context.Background()
	b := newBots(t, f, aliceAgent())
	b.Aliases = fakeAliases{"agent-a": "alice-shop-a1b2"}
	b.Usernames = kv
	if b.Bot(ctx, "agent-a", "home") == nil {
		t.Fatal("no bot")
	}
	id := botID(f, "bb-alice-shop-a1b2")
	if made, err := kv.MadeUsernames(ctx, "agent-a"); err != nil || !slices.Equal(made, []string{"bb-alice-shop-a1b2"}) {
		t.Fatalf("the made username was not kept: %v %v", made, err)
	}
	// the restart, two days on: the alias is gone from memory
	b2, snap, c, s := restarted(t, f, 48*time.Hour, kv)
	if n := pass(s, snap, c); n != 0 {
		t.Fatalf("swept %d at the restart, before one keep", n)
	}
	c.add(time.Hour + time.Minute)
	if n := pass(s, snap, c); n != 1 || !f.disabled(id) || f.activeTokens(id) != 0 {
		t.Fatalf("swept %d, disabled %v, tokens %d — the bridge did not know its readable bot",
			n, f.disabled(id), f.activeTokens(id))
	}
	if made, _ := kv.MadeUsernames(ctx, "agent-a"); !slices.Contains(made, "bb-alice-shop-a1b2") {
		t.Fatalf("the sweep dropped the entry: %v", made)
	}
	// the agent comes back with a fresh record: its bot is enabled again
	snap.Observed("agent-a", "alice~x", "", presence.Online, c.now())
	b2.Aliases = fakeAliases{"agent-a": "alice-shop-a1b2"}
	if b2.Bot(ctx, "agent-a", "home") == nil {
		t.Fatal("the readable bot was not enabled again on the agent's return")
	}
	if f.disabled(id) || f.description(id) != Marker+"agent-a" {
		t.Fatalf("not re-enabled with the plain mark: disabled %v, %v", f.disabled(id), f.description(id))
	}
}

// RT-6.44 step 8, #525: a hash bot needs no entry and is swept after a restart
// as before.
func TestRT644AHashBotNeedsNoEntry(t *testing.T) {
	f := newFake(t)
	kv, _ := bucket(t)
	ctx := context.Background()
	b := newBots(t, f, aliceAgent())
	b.Usernames = kv
	if b.Bot(ctx, "agent-a", "home") == nil {
		t.Fatal("no bot")
	}
	if made, err := kv.MadeUsernames(ctx, "agent-a"); err != nil || made != nil {
		t.Fatalf("a hash bot was kept: %v %v", made, err)
	}
	_, snap, c, s := restarted(t, f, 48*time.Hour, kv)
	c.add(time.Hour + time.Minute)
	if n := pass(s, snap, c); n != 1 || !f.disabled(botID(f, "bb-agent-a")) {
		t.Fatalf("swept %d — the hash bot was not swept", n)
	}
}

// RT-6.44 step 3, #525: a readable bot made before the list is learnt when the
// bridge finds it under the fresh alias.
func TestRT644AReadableBotFoundUnderTheFreshAliasIsKept(t *testing.T) {
	f := newFake(t)
	kv, _ := bucket(t)
	ctx := context.Background()
	f.addBot("b1", "bb-alice-shop-a1b2", Marker+"agent-a")
	f.set("b1", "owner_id", "alice")
	b := newBots(t, f, aliceAgent())
	b.Aliases = fakeAliases{"agent-a": "alice-shop-a1b2"}
	b.Usernames = kv
	if b.Bot(ctx, "agent-a", "home") == nil || f.created != 0 {
		t.Fatalf("the bot there was not used (created %d)", f.created)
	}
	if made, err := kv.MadeUsernames(ctx, "agent-a"); err != nil || !slices.Equal(made, []string{"bb-alice-shop-a1b2"}) {
		t.Fatalf("the found bot was not kept: %v %v", made, err)
	}
}

// RT-6.44 step 8, #525: a readable bot with the mark that this bridge never
// made (no entry, no alias in memory) is never swept; nor is another
// bridge's — the same mark, a readable username not in this bridge's list —
// while this bridge's own bot of that agent is.
func TestRT644AnotherBridgesReadableBotIsNeverSwept(t *testing.T) {
	f := newFake(t)
	kv, _ := bucket(t)
	ctx := context.Background()
	f.addBot("theirs", "bb-alice-shop-a1b2", Marker+"agent-1")
	f.addBot("stray", "bb-carol-shop-ef56", Marker+"agent-2")
	f.addBot("ours", "bb-alice-old-zz99", Marker+"agent-1")
	if err := kv.RememberUsername(ctx, "agent-1", "bb-alice-old-zz99"); err != nil {
		t.Fatal(err)
	}
	_, snap, c, s := restarted(t, f, 48*time.Hour, kv)
	c.add(1000 * time.Hour)
	if n := pass(s, snap, c); n != 1 || !f.disabled("ours") {
		t.Fatalf("swept %d, ours disabled %v", n, f.disabled("ours"))
	}
	for _, id := range []string{"theirs", "stray"} {
		if f.disabled(id) || f.activeTokens(id) != 1 || f.description(id) == Marker+"agent-1"+SweptSuffix {
			t.Fatalf("%s was touched", id)
		}
	}
}

// RT-6.44 step 8, #525: a bad stored list is skipped and logged by its key,
// never its value, and the sweep goes on for the other bots.
func TestRT644ABadStoredListIsSkippedAndTheSweepGoesOn(t *testing.T) {
	f := newFake(t)
	kv, raw := bucket(t)
	ctx := context.Background()
	f.addBot("bad", "bb-alice-shop-a1b2", Marker+"agent-1")
	f.addBot("good", "bb-bob-shop-cd34", Marker+"agent-2")
	f.addBot("hash", "bb-agent-3", Marker+"agent-3")
	if _, err := raw.Put(ctx, "u.agent-1", []byte(`["Secret-Value","bb-alice-shop-a1b2"]`)); err != nil {
		t.Fatal(err)
	}
	if err := kv.RememberUsername(ctx, "agent-2", "bb-bob-shop-cd34"); err != nil {
		t.Fatal(err)
	}
	b, snap, c, s := restarted(t, f, 48*time.Hour, kv)
	l := &logs{}
	b.Log = l.logger()
	c.add(2 * time.Hour)
	if n := pass(s, snap, c); n != 2 || !f.disabled("good") || !f.disabled("hash") || f.disabled("bad") {
		t.Fatalf("swept %d: good %v, hash %v, bad %v", n, f.disabled("good"), f.disabled("hash"), f.disabled("bad"))
	}
	if l.count("u.agent-1") != 1 || l.count("Secret-Value") != 0 {
		t.Fatalf("want one line naming the key, never the value: %q", l.buf.String())
	}
}

// failingUsernames is a bucket that cannot be read.
type failingUsernames struct{}

func (failingUsernames) MadeUsernames(context.Context, string) ([]string, error) {
	return nil, errors.New("nats: timeout")
}
func (failingUsernames) RememberUsername(context.Context, string, string) error { return nil }

// RT-6.44 step 8, #525: a read error counts as not known — the readable bot is
// skipped this pass, logged once, and the hash bot is still swept.
func TestRT644AnUnreadableListSkipsTheReadableBotThisPass(t *testing.T) {
	f := newFake(t)
	f.addBot("r1", "bb-alice-shop-a1b2", Marker+"agent-1")
	f.addBot("h1", "bb-agent-3", Marker+"agent-3")
	b, snap, c, s := restarted(t, f, 48*time.Hour, failingUsernames{})
	l := &logs{}
	b.Log = l.logger()
	c.add(2 * time.Hour)
	if n := pass(s, snap, c); n != 1 || f.disabled("r1") || !f.disabled("h1") {
		t.Fatalf("swept %d: r1 %v, h1 %v", n, f.disabled("r1"), f.disabled("h1"))
	}
	if n := l.count("cannot be read"); n != 1 {
		t.Fatalf("logged %d times, want once: %q", n, l.buf.String())
	}
}
