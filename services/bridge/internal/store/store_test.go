package store

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"slices"
	"strings"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/dembaca/choirbus/services/bridge/internal/message"
	"github.com/dembaca/choirbus/services/bridge/internal/mirror"
)

func open(t *testing.T) (*KV, *nats.Conn) {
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
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	// the operator's step, not the bridge's
	if err := CreateBucket(context.Background(), js); err != nil {
		t.Fatal(err)
	}
	kv, err := Open(context.Background(), nc, "BUS_BRIDGE")
	if err != nil {
		t.Fatal(err)
	}
	return kv, nc
}

// Two homes share the stream's sequence numbers but not their positions: one
// home's replay must never move past another's unread posts (#90 review).
func TestEveryHomeHasItsOwnPosition(t *testing.T) {
	kv, _ := open(t)
	ctx := context.Background()
	if err := kv.Save(ctx, "home-a", 5, mirror.Post{ID: "mm-5"}); err != nil {
		t.Fatal(err)
	}
	if err := kv.Save(ctx, "home-b", 120, mirror.Post{ID: "mm-120"}); err != nil {
		t.Fatal(err)
	}
	if pos, ok, err := kv.Position(ctx, "home-a"); err != nil || !ok || pos != 5 {
		t.Fatalf("home-a: %d %v %v", pos, ok, err)
	}
	if pos, ok, err := kv.Position(ctx, "home-b"); err != nil || !ok || pos != 120 {
		t.Fatalf("home-b: %d %v %v", pos, ok, err)
	}
	if pos, ok, err := kv.Position(ctx, "home-c"); err != nil || ok || pos != 0 {
		t.Fatalf("home-c: %d %v %v", pos, ok, err)
	}
	if p, ok, _ := kv.Post(ctx, "home-a", 5); !ok || p.ID != "mm-5" {
		t.Fatalf("map: %+v %v", p, ok)
	}
}

func TestReactionsAreCountedPerMessageAndEmoji(t *testing.T) {
	kv, _ := open(t)
	ctx := context.Background()
	// a sender reacting twice is one reaction; the last one leaving removes it
	for _, step := range []struct {
		sender string
		add    bool
		want   int
	}{{"a", true, 1}, {"a", true, 1}, {"b", true, 2}, {"a", false, 1}, {"b", false, 0}} {
		n, err := kv.Reaction(ctx, "home", "1", "thumbsup", step.sender, step.add)
		if err != nil || n != step.want {
			t.Fatalf("step %+v: %d %v", step, n, err)
		}
	}
	// a different emoji is its own set
	if n, err := kv.Reaction(ctx, "home", "1", "eyes", "a", true); err != nil || n != 1 {
		t.Fatalf("eyes: %d %v", n, err)
	}
}

// RT-6.44: an own bot's reaction is recorded per sender and emoji, beside
// the counts, until its removal clears it.
func TestOwnReactionsAreRecordedPerSenderAndEmoji(t *testing.T) {
	kv, _ := open(t)
	ctx := context.Background()
	if err := kv.SetOwnReaction(ctx, "home", "1", "thumbsup", "agent-a", true); err != nil {
		t.Fatal(err)
	}
	for _, c := range []struct {
		emoji, sender string
		want          bool
	}{{"thumbsup", "agent-a", true}, {"eyes", "agent-a", false}, {"thumbsup", "agent-b", false}} {
		if had, err := kv.OwnReaction(ctx, "home", "1", c.emoji, c.sender); err != nil || had != c.want {
			t.Fatalf("%+v: %v %v", c, had, err)
		}
	}
	if n, _ := kv.Reaction(ctx, "home", "1", "thumbsup", "agent-b", true); n != 1 {
		t.Fatalf("the counts saw the own bot's reaction: %d", n)
	}
	for range 2 { // clearing twice is no error
		if err := kv.SetOwnReaction(ctx, "home", "1", "thumbsup", "agent-a", false); err != nil {
			t.Fatal(err)
		}
	}
	if had, err := kv.OwnReaction(ctx, "home", "1", "thumbsup", "agent-a"); err != nil || had {
		t.Fatalf("still recorded: %v %v", had, err)
	}
}

// A bucket with direct get on would answer a request with a key's value onto
// the request's reply subject, which the server does not check against publish
// permissions; the bridge refuses such a bucket instead of using it.
func TestABucketWithDirectGetIsRefused(t *testing.T) {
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
	// `nats kv add`: the client's own create, which turns direct get on
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := js.CreateKeyValue(context.Background(), jetstream.KeyValueConfig{
		Bucket: "BUS_BRIDGE", History: 1}); err != nil {
		t.Fatal(err)
	}
	if _, err := Open(context.Background(), nc, "BUS_BRIDGE"); err == nil {
		t.Fatal("the bridge accepted a bucket with direct get")
	}
}

// The code and the operator's file agree: the embedded configuration is a KV
// bucket with direct get off and one value per key.
func TestTheOperatorConfigIsTheBucketTheStoreNeeds(t *testing.T) {
	cfg, err := OperatorConfig()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.Name != "KV_BUS_BRIDGE" || cfg.AllowDirect || cfg.MaxMsgsPerSubject != 1 ||
		len(cfg.Subjects) != 1 || cfg.Subjects[0] != "$KV.BUS_BRIDGE.>" {
		t.Fatalf("bucket.json: %+v", cfg)
	}
	// #476: every key of the bucket (the id map, the way back, the position, the reaction
	// counts) expires 400 days after its last write, so the link to the copy of an old post
	// still holds; the operator sets it on an existing bucket (RT-6.15 step 7).
	if cfg.MaxAge != 400*24*time.Hour {
		t.Fatalf("bucket.json max_age is %v, want 400 days", cfg.MaxAge)
	}
}

// RT-6.42 steps 1 and 5: a mirrored post's way back from its Mattermost id to
// its sequence, and a home's watermark.
func TestTheWayBackAndTheWatermark(t *testing.T) {
	kv, _ := open(t)
	ctx := context.Background()
	if _, ok, _ := kv.Seq(ctx, "home", "q1w2e3r4t5y6u7i8o9p0a1s2d3"); ok {
		t.Fatal("a sequence before any save")
	}
	if err := kv.Save(ctx, "home", 12, mirror.Post{ID: "q1w2e3r4t5y6u7i8o9p0a1s2d3"}); err != nil {
		t.Fatal(err)
	}
	if seq, ok, err := kv.Seq(ctx, "home", "q1w2e3r4t5y6u7i8o9p0a1s2d3"); err != nil || !ok || seq != 12 {
		t.Fatalf("%d %v %v", seq, ok, err)
	}
	if _, ok, _ := kv.Seq(ctx, "other", "q1w2e3r4t5y6u7i8o9p0a1s2d3"); ok {
		t.Fatal("the way back crosses homes")
	}
	if _, ok, _ := kv.Watermark(ctx, "home"); ok {
		t.Fatal("a watermark before any")
	}
	if err := kv.SetWatermark(ctx, "home", 1700000000123); err != nil {
		t.Fatal(err)
	}
	if wm, ok, err := kv.Watermark(ctx, "home"); err != nil || !ok || wm != 1700000000123 {
		t.Fatalf("%d %v %v", wm, ok, err)
	}
}

// RT-6.42 step 1: the seen bucket is the operator's, with an age limit and
// discard old; a bucket without them is refused, and a reaction's kind is
// replaced by the opposite one.
func TestTheSeenBucket(t *testing.T) {
	_, nc := open(t)
	ctx := context.Background()
	js, _ := jetstream.New(nc)
	if _, err := OpenSeen(ctx, nc, "BUS_BRIDGE_SEEN"); err == nil {
		t.Fatal("bound to a bucket nobody made")
	}
	if _, err := js.CreateStream(ctx, jetstream.StreamConfig{Name: "KV_BAD", Subjects: []string{"$KV.BAD.>"},
		MaxMsgsPerSubject: 1, Discard: jetstream.DiscardNew}); err != nil {
		t.Fatal(err)
	}
	if _, err := OpenSeen(ctx, nc, "BAD"); err == nil {
		t.Fatal("bound to a bucket without an age limit")
	}
	if err := CreateSeenBucket(ctx, js); err != nil {
		t.Fatal(err)
	}
	seen, err := OpenSeen(ctx, nc, "BUS_BRIDGE_SEEN")
	if err != nil {
		t.Fatal(err)
	}
	post := "q1w2e3r4t5y6u7i8o9p0a1s2d3"
	if done, err := seen.Post(ctx, post); done || err != nil {
		t.Fatalf("%v %v", done, err)
	}
	if err := seen.MarkPost(ctx, post); err != nil {
		t.Fatal(err)
	}
	if done, err := seen.Post(ctx, post); !done || err != nil {
		t.Fatalf("%v %v", done, err)
	}
	if err := seen.SetReactions(ctx, post, map[string]string{"+1 u": "reaction"}); err != nil {
		t.Fatal(err)
	}
	if err := seen.SetReactions(ctx, post, map[string]string{"+1 u": "unreaction"}); err != nil {
		t.Fatal(err)
	}
	if kinds, err := seen.Reactions(ctx, post); err != nil || kinds["+1 u"] != "unreaction" {
		t.Fatalf("%v %v", kinds, err)
	}
	if err := seen.MarkPost(ctx, "a.b"); err == nil {
		t.Fatal("a key that is no id")
	}
}

// RT-6.42 step 1: a seen bucket that keeps its keys less than an hour lets an
// event go out twice; it is refused.
func TestASeenBucketShorterThanAnHourIsRefused(t *testing.T) {
	_, nc := open(t)
	ctx := context.Background()
	js, _ := jetstream.New(nc)
	if _, err := js.CreateStream(ctx, jetstream.StreamConfig{Name: "KV_SHORT", Subjects: []string{"$KV.SHORT.>"},
		MaxMsgsPerSubject: 1, Discard: jetstream.DiscardOld, MaxAge: time.Minute}); err != nil {
		t.Fatal(err)
	}
	if _, err := OpenSeen(ctx, nc, "SHORT"); err == nil {
		t.Fatal("bound to a bucket that keeps its keys a minute")
	}
}

type idSink struct{ n int }

func (s *idSink) Create(context.Context, string, string, string, map[string]any) (string, error) {
	s.n++
	return fmt.Sprintf("mm%d", s.n), nil
}
func (*idSink) React(context.Context, string, string) error   { return nil }
func (*idSink) Unreact(context.Context, string, string) error { return nil }

// RT-6.36 step 6, #297: an agent's reaction mirrored onto the
// copy never replaces the copy's way back, so a person's reply or reaction on
// the copy names the post's sequence, also after the entry is read again.
func TestAMirroredReactionLeavesThePostsWayBack(t *testing.T) {
	kv, _ := open(t)
	ctx := context.Background()
	m := &mirror.Mirror{Home: "home", Prefix: "a2a.", Log: slog.New(slog.NewTextHandler(io.Discard, nil)),
		Sink: &idSink{}, Store: kv, Links: mirror.LinksNone{}}
	ch := func(context.Context) (string, error) { return "chan", nil }
	if err := m.Handle(ctx, ch, "agent-b", 5, message.Msg{Kind: message.Post, Text: "hi"}); err != nil {
		t.Fatal(err)
	}
	ref := uint64(5)
	for _, r := range []struct {
		seq  uint64
		kind message.Kind
	}{{6, message.Reaction}, {7, message.Unreaction}, {8, message.Reaction}} {
		seq, kind := r.seq, r.kind
		if err := m.Handle(ctx, ch, "agent-c", seq, message.Msg{Kind: kind, Ref: &ref, Emoji: "thumbsup"}); err != nil {
			t.Fatal(err)
		}
	}
	// a replay of the reaction after a crash changes nothing either
	if err := m.Handle(ctx, ch, "agent-c", 6, message.Msg{Kind: message.Reaction, Ref: &ref, Emoji: "thumbsup"}); err != nil {
		t.Fatal(err)
	}
	// the root of a person's reply and the ref of a person's reaction both come from Seq
	if seq, ok, err := kv.Seq(ctx, "home", "mm1"); err != nil || !ok || seq != 5 {
		t.Fatalf("the post's way back: %d %v %v", seq, ok, err)
	}
	if p, ok, err := kv.Post(ctx, "home", 6); err != nil || !ok || p.ID != "mm1" || !p.Reaction {
		t.Fatalf("the reaction's entry: %+v %v %v", p, ok, err)
	}
	if p, ok, err := kv.Post(ctx, "home", 5); err != nil || !ok || p.ID != "mm1" || p.Reaction {
		t.Fatalf("the post's entry: %+v %v %v", p, ok, err)
	}
}

// #434: the join record is one key per agent and channel, cleared with the bot
// the sweep disabled, and a key that is no channel token is refused.
func TestTheJoinRecordPerAgentAndChannel(t *testing.T) {
	kv, _ := open(t)
	ctx := context.Background()
	if joined, err := kv.Joined(ctx, "agentname", "guest"); err != nil || joined {
		t.Fatalf("before the join: %v %v", joined, err)
	}
	if err := kv.MarkJoined(ctx, "agentname", "guest"); err != nil {
		t.Fatal(err)
	}
	if err := kv.MarkJoined(ctx, "agentname", "other"); err != nil {
		t.Fatal(err)
	}
	if joined, err := kv.Joined(ctx, "agentname", "guest"); err != nil || !joined {
		t.Fatalf("after the join: %v %v", joined, err)
	}
	if joined, err := kv.Joined(ctx, "agentname", "elsewhere"); err != nil || joined {
		t.Fatalf("another channel: %v %v", joined, err)
	}
	// a key that is no token reads as not joined and is never written
	if joined, err := kv.Joined(ctx, "agent.name", "guest"); err != nil || joined {
		t.Fatalf("a dotted name: %v %v", joined, err)
	}
	if err := kv.MarkJoined(ctx, "agent.name", "guest"); err == nil {
		t.Fatal("a dotted name was written as a key")
	}
	// only a failed join's own mark goes; the other channels keep theirs
	if err := kv.UnmarkJoined(ctx, "agentname", "guest"); err != nil {
		t.Fatal(err)
	}
	if joined, err := kv.Joined(ctx, "agentname", "guest"); err != nil || joined {
		t.Fatalf("after the unmark: %v %v", joined, err)
	}
	if joined, err := kv.Joined(ctx, "agentname", "other"); err != nil || !joined {
		t.Fatalf("the other channel's mark went too: %v %v", joined, err)
	}
}

// #434: a store that is gone is an error, not a "never joined".
func TestAJoinRecordWithoutTheBucketIsAnError(t *testing.T) {
	kv, _ := open(t)
	ctx, cancel := context.WithCancel(context.Background())
	cancel() // every further call on this store fails
	if _, err := kv.Joined(ctx, "agentname", "guest"); err == nil {
		t.Fatal("a cancelled context read as a join")
	}
}

// #525, RT-6.44 steps 3 and 8: `u.<name>` keeps the readable usernames the
// bridge made for an agent's bot, newest last, de-duplicated, at most
// MaxMadeUsernames (the oldest dropped), across a new store on the same bucket.
func TestRT644TheMadeUsernamesPerAgent(t *testing.T) {
	kv, nc := open(t)
	ctx := context.Background()
	if made, err := kv.MadeUsernames(ctx, "agent-a"); err != nil || made != nil {
		t.Fatalf("before the first: %v %v", made, err)
	}
	for _, u := range []string{"bb-alice-shop-a1b2", "bb-alice-old-zz99", "bb-alice-shop-a1b2"} {
		if err := kv.RememberUsername(ctx, "agent-a", u); err != nil {
			t.Fatal(err)
		}
	}
	// a restart: another store on the same bucket reads the same list
	again, err := Open(ctx, nc, "BUS_BRIDGE")
	if err != nil {
		t.Fatal(err)
	}
	made, err := again.MadeUsernames(ctx, "agent-a")
	if err != nil || !slices.Equal(made, []string{"bb-alice-old-zz99", "bb-alice-shop-a1b2"}) {
		t.Fatalf("made %v %v, want de-duplicated and newest last", made, err)
	}
	if made, _ := kv.MadeUsernames(ctx, "agent-b"); made != nil {
		t.Fatalf("another agent's list: %v", made)
	}
	// the bound: a ninth name drops the oldest
	for i := range MaxMadeUsernames {
		if err := kv.RememberUsername(ctx, "agent-c", fmt.Sprintf("bb-name-%d", i)); err != nil {
			t.Fatal(err)
		}
	}
	if err := kv.RememberUsername(ctx, "agent-c", "bb-name-new"); err != nil {
		t.Fatal(err)
	}
	made, err = kv.MadeUsernames(ctx, "agent-c")
	if err != nil || len(made) != MaxMadeUsernames || made[0] != "bb-name-1" || made[len(made)-1] != "bb-name-new" {
		t.Fatalf("made %v %v, want the oldest dropped", made, err)
	}
	// no key token, or a username off the form: nothing written, nothing read
	if err := kv.RememberUsername(ctx, "a.b", "bb-x-y"); err == nil {
		t.Fatal("a dotted name was written as a key")
	}
	if err := kv.RememberUsername(ctx, "agent-d", "BB-Upper"); err == nil {
		t.Fatal("a username off the form was kept")
	}
	if made, err := kv.MadeUsernames(ctx, "a.b"); err != nil || made != nil {
		t.Fatalf("a dotted name: %v %v", made, err)
	}
}

// #525: a `u.<name>` value that is no JSON list, holds more than
// MaxMadeUsernames names or one off the username form reads as
// ErrBadUsernames, naming the key and never the value; a write replaces it.
func TestRT644ABadMadeUsernamesValue(t *testing.T) {
	kv, nc := open(t)
	ctx := context.Background()
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	raw, err := js.KeyValue(ctx, "BUS_BRIDGE")
	if err != nil {
		t.Fatal(err)
	}
	many := `["bb-a1","bb-a2","bb-a3","bb-a4","bb-a5","bb-a6","bb-a7","bb-a8","bb-a9"]`
	for _, bad := range []string{`secret{`, many, `["Secret-Name"]`, `{"x":1}`} {
		if _, err := raw.Put(ctx, "u.agent-a", []byte(bad)); err != nil {
			t.Fatal(err)
		}
		made, err := kv.MadeUsernames(ctx, "agent-a")
		if !errors.Is(err, ErrBadUsernames) || made != nil {
			t.Fatalf("%s: %v %v, want ErrBadUsernames", bad, made, err)
		}
		if !strings.Contains(err.Error(), "u.agent-a") || strings.Contains(err.Error(), "ecret") ||
			strings.Contains(err.Error(), "bb-a9") {
			t.Fatalf("the error must name the key, never the value: %v", err)
		}
	}
	if err := kv.RememberUsername(ctx, "agent-a", "bb-alice-shop-a1b2"); err != nil {
		t.Fatal(err)
	}
	if made, err := kv.MadeUsernames(ctx, "agent-a"); err != nil || !slices.Equal(made, []string{"bb-alice-shop-a1b2"}) {
		t.Fatalf("after the write: %v %v", made, err)
	}
}

// RT-6.42 step 14: a person's last answer per ask, and a home's counted
// answers, kept in the bucket across a restart.
func TestTheAnswersAndTheCountedOnes(t *testing.T) {
	kv, _ := open(t)
	ctx := context.Background()
	if _, ok, err := kv.Answer(ctx, "home", 7, "alice~k"); err != nil || ok {
		t.Fatalf("none yet: %v %v", ok, err)
	}
	want := mirror.Answer{Post: "askpost", Choice: "go", Noted: true}
	if err := kv.SetAnswer(ctx, "home", 7, "alice~k", want); err != nil {
		t.Fatal(err)
	}
	if got, ok, err := kv.Answer(ctx, "home", 7, "alice~k"); err != nil || !ok || got != want {
		t.Fatalf("the answer: %+v %v %v", got, ok, err)
	}
	if f, err := kv.Folds(ctx, "home"); err != nil || len(f) != 0 {
		t.Fatalf("no folds yet: %+v %v", f, err)
	}
	folds := map[string]mirror.Fold{"alice~k": {Due: 60000, Seq: 9, Asks: []mirror.FoldedAsk{{Ask: 7, Choice: "go"}},
		Listed: 10, More: 2}}
	if err := kv.SetFolds(ctx, "home", folds); err != nil {
		t.Fatal(err)
	}
	if f, err := kv.Folds(ctx, "home"); err != nil || len(f) != 1 || f["alice~k"].More != 2 ||
		f["alice~k"].Listed != 10 || f["alice~k"].Asks[0].Ask != 7 {
		t.Fatalf("the folds: %+v %v", f, err)
	}
	// a write too big for the server is told apart from other failures
	big := mirror.Fold{}
	for i := range 40000 {
		big.Asks = append(big.Asks, mirror.FoldedAsk{Ask: uint64(i), Choice: "go"})
	}
	if err := kv.SetFolds(ctx, "home", map[string]mirror.Fold{"bob": big}); !errors.Is(err, mirror.ErrFoldsTooBig) {
		t.Fatalf("a write beyond the payload limit: %v", err)
	}
}
