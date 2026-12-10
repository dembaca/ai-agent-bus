package inbound

// The scenario "People's posts onto NATS" (RT-6.42): a fake Mattermost
// (httptest, its REST answers scripted), an embedded nats-server with the
// operator's streams, buckets and consumers, and the bridge's inbound path
// fed with the WebSocket reader's typed events.

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"regexp"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/dembaca/choirbus/services/bridge/internal/homes"
	"github.com/dembaca/choirbus/services/bridge/internal/mirror"
	"github.com/dembaca/choirbus/services/bridge/internal/mm"
	"github.com/dembaca/choirbus/services/bridge/internal/mmws"
	"github.com/dembaca/choirbus/services/bridge/internal/presence"
	"github.com/dembaca/choirbus/services/bridge/internal/store"
)

const (
	botID   = "bbbbbbbbbbbbbbbbbbbbbbbbbb" // the bridge's own bot
	aliceID = "aaaaaaaaaaaaaaaaaaaaaaaaaa"
	bobID   = "cccccccccccccccccccccccccc"
	otherID = "dddddddddddddddddddddddddd" // another bot
	cid     = "hhhhhhhhhhhhhhhhhhhhhhhhhh" // the home's channel
	elsewID = "eeeeeeeeeeeeeeeeeeeeeeeeee" // a channel the bridge does not serve
)

func pid(n int) string { return strings.Repeat(string(rune('p'+n%10)), 25) + string(rune('0'+n%10)) }

// fakeMM answers the bridge's REST reads.
type fakeMM struct {
	mu    sync.Mutex
	posts []map[string]any // what /channels/<cid>/posts?since= returns
	since atomic.Int64
	fail  atomic.Bool // every answer a 500
	// failUser answers a 500 for that user's next reads (a count per id)
	failUser map[string]int
	users    map[string]map[string]any // the accounts /users/<id> answers
	srv      *httptest.Server
}

// setUser adds or replaces the account id answers with.
func (f *fakeMM) setUser(id string, u map[string]any) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.users[id] = u
}

func newFakeMM(t *testing.T) *fakeMM {
	t.Helper()
	users := map[string]map[string]any{
		botID:   {"id": botID, "username": "bridge", "is_bot": true},
		aliceID: {"id": aliceID, "username": "alice", "is_bot": false, "auth_service": "openid", "auth_data": "sub-alice"},
		bobID:   {"id": bobID, "username": "bob", "is_bot": false, "auth_service": "openid", "auth_data": "sub-bob"},
		otherID: {"id": otherID, "username": "ci-bot", "is_bot": true},
	}
	f := &fakeMM{failUser: map[string]int{}, users: users}
	mux := http.NewServeMux()
	mux.HandleFunc("/api/v4/", func(w http.ResponseWriter, r *http.Request) {
		if f.fail.Load() {
			w.WriteHeader(http.StatusInternalServerError)
			return
		}
		p := strings.TrimPrefix(r.URL.Path, "/api/v4")
		switch {
		case p == "/system/ping":
			_, _ = w.Write([]byte(`{"status":"OK"}`)) // net/http sets the Date header
		case p == "/users/me":
			f.mu.Lock()
			_ = json.NewEncoder(w).Encode(users[botID])
			f.mu.Unlock()
		case strings.HasPrefix(p, "/users/"):
			f.mu.Lock()
			if n := f.failUser[strings.TrimPrefix(p, "/users/")]; n > 0 {
				f.failUser[strings.TrimPrefix(p, "/users/")] = n - 1
				f.mu.Unlock()
				w.WriteHeader(http.StatusBadGateway)
				return
			}
			u, ok := users[strings.TrimPrefix(p, "/users/")]
			f.mu.Unlock()
			if !ok {
				w.WriteHeader(http.StatusNotFound)
				return
			}
			_ = json.NewEncoder(w).Encode(u)
		case p == "/teams/name/team/channels/name/home":
			_ = json.NewEncoder(w).Encode(map[string]any{"id": cid})
		case p == "/channels/"+cid+"/posts":
			var since int64
			_ = json.Unmarshal([]byte(r.URL.Query().Get("since")), &since)
			f.since.Store(since)
			f.mu.Lock()
			defer f.mu.Unlock()
			order := []string{}
			byID := map[string]any{}
			for _, post := range f.posts {
				order = append(order, post["id"].(string))
				byID[post["id"].(string)] = post
			}
			_ = json.NewEncoder(w).Encode(map[string]any{"order": order, "posts": byID})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	})
	f.srv = httptest.NewServer(mux)
	t.Cleanup(f.srv.Close)
	return f
}

func (f *fakeMM) setPosts(posts ...map[string]any) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.posts = posts
}

// lab is a server with the operator's streams, buckets and account consumer.
type lab struct {
	nc   *nats.Conn
	js   jetstream.JetStream
	kv   *store.KV
	seen *store.Seen
	acc  *Accounts
	stop context.CancelFunc // stops acc, the bridge that started first
	out  chan *nats.Msg     // everything on bus.hu.>
	sig  chan *nats.Msg     // everything on presence.bridge.>
}

func newLab(t *testing.T) *lab {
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
	js, _ := jetstream.New(nc)
	ctx := context.Background()
	for _, c := range []jetstream.StreamConfig{
		{Name: "BUS", Subjects: []string{"bus.>"}, NoAck: true, Storage: jetstream.MemoryStorage},
		{Name: "PRESENCE", Subjects: []string{"presence.>"}, NoAck: true, MaxMsgsPerSubject: 1,
			Storage: jetstream.MemoryStorage},
	} {
		if _, err := js.CreateStream(ctx, c); err != nil {
			t.Fatal(err)
		}
	}
	if err := store.CreateBucket(ctx, js); err != nil {
		t.Fatal(err)
	}
	if err := store.CreateSeenBucket(ctx, js); err != nil {
		t.Fatal(err)
	}
	l := &lab{nc: nc, js: js, out: make(chan *nats.Msg, 64), sig: make(chan *nats.Msg, 64)}
	if l.kv, err = store.Open(ctx, nc, "BUS_BRIDGE"); err != nil {
		t.Fatal(err)
	}
	if l.seen, err = store.OpenSeen(ctx, nc, "BUS_BRIDGE_SEEN"); err != nil {
		t.Fatal(err)
	}
	if _, err := nc.ChanSubscribe("bus.hu.>", l.out); err != nil {
		t.Fatal(err)
	}
	if _, err := nc.ChanSubscribe("presence.bridge.>", l.sig); err != nil {
		t.Fatal(err)
	}
	l.acc = newAccounts()
	actx, cancel := context.WithCancel(ctx)
	t.Cleanup(cancel)
	l.stop = cancel
	go func() { _ = l.acc.Run(actx, nc) }()
	<-l.acc.Ready
	// the idle heartbeat says the (empty) records are read
	deadline := time.Now().Add(3 * time.Second)
	for !l.acc.CaughtUp() {
		if time.Now().After(deadline) {
			t.Fatal("the account records were never read")
		}
		time.Sleep(10 * time.Millisecond)
	}
	return l
}

// record publishes a login service record and waits until the bridge read it.
// record publishes an account record, after the binding's proof the fake
// Mattermost's account shows (#266), so that a bound record binds.
func (l *lab) record(t *testing.T, uid, body string, want string) {
	t.Helper()
	l.proof(t, uid, "openid", "sub-"+map[string]string{aliceID: "alice", bobID: "bob"}[uid])
	if err := l.nc.Publish("presence.account.mattermost."+uid+".v1", []byte(body)); err != nil {
		t.Fatal(err)
	}
	deadline := time.Now().Add(3 * time.Second)
	for anchorOf(t, l.acc, uid) != want {
		if time.Now().After(deadline) {
			t.Fatalf("anchor of %s: %q, want %q", uid, anchorOf(t, l.acc, uid), want)
		}
		time.Sleep(10 * time.Millisecond)
	}
}

// proof publishes the proof of an account's binding (RT-6.42 step 3, #266).
func (l *lab) proof(t *testing.T, uid, service, data string) {
	t.Helper()
	if err := l.nc.Publish("presence.account.mattermost."+uid+".auth.v1", []byte(`{"v":1,"account":"`+uid+
		`","auth_service":"`+service+`","auth_data":"`+data+`","iat":1}`)); err != nil {
		t.Fatal(err)
	}
}

func anchorOf(t *testing.T, a *Accounts, uid string) string {
	t.Helper()
	t.Helper()
	return a.Anchor(uid)
}

func newAccounts() *Accounts {
	return &Accounts{Log: quiet(), Deliver: "deliver.bridge.accounts", Stream: "PRESENCE",
		Ready: make(chan struct{}), Heartbeat: 100 * time.Millisecond, Inactive: 500 * time.Millisecond}
}

func quiet() *slog.Logger { return slog.New(slog.NewTextHandler(io.Discard, nil)) }

// rig is the inbound path with hand-fed events and a settable connection.
type rig struct {
	*lab
	mm     *fakeMM
	events chan mmws.Event
	up     atomic.Uint64
	b      *Bridge
}

func newRig(t *testing.T, seen Seen) *rig {
	t.Helper()
	return newRigWith(t, seen, nil)
}

// newRigWith sets the bridge up with set before it runs.
func newRigWith(t *testing.T, seen Seen, set func(*Bridge)) *rig {
	t.Helper()
	l := newLab(t)
	r := &rig{lab: l, mm: newFakeMM(t), events: make(chan mmws.Event)}
	if seen == nil {
		seen = l.seen
	}
	client := mm.New(r.mm.srv.URL, "tok")
	pinned := homes.Pinned([]string{"home"}, func(ctx context.Context, name string) (string, error) {
		return client.ChannelIDByName(ctx, "team", name)
	})
	pinned.Begin() // the home records read: none, so the pinned home is carried
	pinned.Commit()
	r.b = &Bridge{Homes: pinned, Team: "team", BusPrefix: "bus", Log: quiet(),
		MM: client, NATS: Confirmed{NC: l.nc}, Store: l.kv, Seen: seen, Anchors: l.acc,
		Events: r.events, Up: r.up.Load, SignalEvery: 50 * time.Millisecond, Retry: 50 * time.Millisecond}
	if set != nil {
		set(r.b)
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { _ = r.b.Run(ctx); close(done) }()
	t.Cleanup(func() { cancel(); <-done })
	return r
}

// connect is the reader's marker of connection n.
func (r *rig) connect(n uint64) {
	r.up.Store(n)
	r.events <- &mmws.Reconnected{Conn: n}
}

func (r *rig) send(ev mmws.Event) { r.events <- ev }

// next is the next people's event on NATS, or a failure.
func (r *rig) next(t *testing.T) (string, map[string]any) {
	t.Helper()
	select {
	case m := <-r.out:
		var body map[string]any
		if err := json.Unmarshal(m.Data, &body); err != nil {
			t.Fatalf("%s: %v", m.Data, err)
		}
		return m.Subject, body
	case <-time.After(3 * time.Second):
		t.Fatal("nothing carried onto NATS")
	}
	return "", nil
}

// none says nothing more was carried. The events channel is unbuffered, so
// a sync event (a post of another channel) settles what came before.
func (r *rig) none(t *testing.T) {
	t.Helper()
	r.send(&mmws.Posted{PostID: pid(9), UserID: aliceID, ChannelID: elsewID})
	_ = r.nc.Flush()
	select {
	case m := <-r.out:
		t.Fatalf("carried %s: %s", m.Subject, m.Data)
	case <-time.After(150 * time.Millisecond):
	}
}

func now() int64 { return time.Now().UnixMilli() }

func alicePost(id string, at int64) *mmws.Posted {
	return &mmws.Posted{PostID: id, UserID: aliceID, ChannelID: cid, Message: "go ahead",
		CreateAt: at, UpdateAt: at, Props: map[string]any{"x_task": "t1", "from_bot": "true"},
		FileCount: 2, FileIDs: []string{pid(8), pid(9)}}
}

// RT-6.42 steps 2 to 5: a person's post goes out once, on the home's subject
// with the person's anchor last ("." as "~"), with the v1 body and no props.
func TestAPersonsPostGoesOutOnceUnderTheAnchor(t *testing.T) {
	r := newRig(t, nil)
	r.record(t, aliceID, `{"v":1,"account":"`+aliceID+`","anchor":"alice.example","name":"alice",`+
		`"approver":true,"token_iat":1,"iat":1,"exp":2}`, "alice.example")
	r.connect(1)
	// an agent's post the bridge mirrored at stream sequence 41 is the root
	if err := r.kv.Save(context.Background(), "home", 41, mirror.Post{ID: pid(0)}); err != nil {
		t.Fatal(err)
	}
	p := alicePost(pid(1), now())
	p.RootID = pid(0)
	r.send(p)
	subject, body := r.next(t)
	if subject != "bus.hu.home.alice~example" {
		t.Fatalf("subject %s", subject)
	}
	want := map[string]any{"v": 1.0, "kind": "post", "text": "go ahead", "name": "alice", "mm": pid(1),
		"mm_root": pid(0), "root": 41.0, "files": 2.0}
	if !equal(body, want) {
		t.Fatalf("body %v, want %v", body, want)
	}
	r.send(p) // the same post again (a live event and the catch-up's read)
	r.none(t)
}

// RT-6.42 step 2, RT-6.33 step 5, plan B piece 15: a person's post names its
// files' Mattermost ids while the piece is on for the home and its file handler
// is wired; otherwise only the count, even for a post that has files, so an
// older host's strict decoder (the 0.106.0 one) never meets a list.
func TestAPersonsFileIDsGoOutOnlyWhilePiece15IsOn(t *testing.T) {
	for _, tc := range []struct {
		on, handler bool
		want        any
	}{
		{true, true, []any{pid(8), pid(9)}},
		{true, false, 2.0},
		{false, true, 2.0},
		{false, false, 2.0},
	} {
		r := newRigWith(t, nil, func(b *Bridge) {
			b.Switches, b.FileCopies = allOn{15: tc.on}, tc.handler
		})
		r.connect(1)
		r.send(alicePost(pid(1), now()))
		_, body := r.next(t)
		if got := fmt.Sprint(body["files"]); got != fmt.Sprint(tc.want) {
			t.Fatalf("piece 15 %v, handler %v: files %v, want %v", tc.on, tc.handler, got, tc.want)
		}
	}
}

// RT-6.42 step 2: an id no host could read never replaces the count, and the
// body never names an empty list.
func TestAPersonsMalformedFileIDsKeepTheCount(t *testing.T) {
	r := newRigWith(t, nil, func(b *Bridge) { b.Switches, b.FileCopies = allOn{15: true}, true })
	r.connect(1)
	p := alicePost(pid(1), now())
	p.FileIDs = []string{"short", strings.Repeat("A", 26)}
	r.send(p)
	_, body := r.next(t)
	if got := fmt.Sprint(body["files"]); got != fmt.Sprint(2.0) {
		t.Fatalf("files %v, want the count 2", got)
	}
}

func equal(a, b map[string]any) bool {
	ra, _ := json.Marshal(a)
	rb, _ := json.Marshal(b)
	return string(ra) == string(rb)
}

// RT-6.42 step 2: what is no person's own post is dropped without a trace on
// NATS — a bot's (Mattermost's is_bot), a webhook's, one with
// override_username, a system post, the bridge's own, a deleted or edited one.
func TestWhatIsNoPersonsOwnPostIsDropped(t *testing.T) {
	r := newRig(t, nil)
	r.connect(1)
	at := now()
	for _, p := range []*mmws.Posted{
		{PostID: pid(1), UserID: otherID, ChannelID: cid, Message: "bot", CreateAt: at},
		{PostID: pid(2), UserID: aliceID, ChannelID: cid, Message: "hook", CreateAt: at,
			Props: map[string]any{"from_webhook": "true"}},
		{PostID: pid(3), UserID: aliceID, ChannelID: cid, Message: "as someone", CreateAt: at,
			Props: map[string]any{"override_username": "boss"}},
		{PostID: pid(4), UserID: aliceID, ChannelID: cid, Type: "system_join_channel", CreateAt: at},
		{PostID: pid(5), UserID: botID, ChannelID: cid, Message: "mirror", CreateAt: at},
		{PostID: pid(6), UserID: aliceID, ChannelID: cid, Message: "gone", CreateAt: at, DeleteAt: at},
		{PostID: pid(7), UserID: aliceID, ChannelID: cid, Message: "changed", CreateAt: at, EditAt: at},
		{PostID: pid(8), UserID: aliceID, ChannelID: elsewID, Message: "elsewhere", CreateAt: at},
		{PostID: "not-an-id", UserID: aliceID, ChannelID: cid, Message: "x", CreateAt: at},
	} {
		r.send(p)
	}
	r.none(t)
	// a bot's reaction and the bridge's own are dropped too
	r.send(&mmws.Reaction{PostID: pid(1), UserID: otherID, ChannelID: cid, EmojiName: "+1", CreateAt: at, Added: true})
	r.send(&mmws.Reaction{PostID: pid(1), UserID: botID, ChannelID: cid, EmojiName: "+1", CreateAt: at, Added: true})
	r.none(t)
}

// RT-6.42 step 3 (points 3, 4, 10): without a record, with a record that
// does not decode, or with anchor null, the account is carried under "-".
func TestAnUnboundAccountIsCarriedUnderTheDash(t *testing.T) {
	r := newRig(t, nil)
	r.connect(1)
	r.send(alicePost(pid(1), now()))
	if subject, _ := r.next(t); subject != "bus.hu.home.-" {
		t.Fatalf("no record: %s", subject)
	}
	r.record(t, aliceID, `{"v":1,"account":"`+aliceID+`","anchor":"alice","name":"alice",`+
		`"approver":false,"token_iat":1,"iat":1,"exp":2}`, "alice")
	// a stray answer erases the record: unbound again, fails closed
	r.record(t, aliceID, `{"type":"io.nats.jetstream.api.v1.stream_msg_get_response"}`, "")
	r.send(alicePost(pid(2), now()))
	if subject, _ := r.next(t); subject != "bus.hu.home.-" {
		t.Fatalf("a record that does not decode: %s", subject)
	}
	r.record(t, aliceID, `{"v":1,"account":"`+aliceID+`","anchor":"alice","name":"alice",`+
		`"approver":false,"token_iat":1,"iat":1,"exp":2}`, "alice")
	r.record(t, aliceID, `{"v":1,"account":"`+aliceID+`","anchor":null,"name":"alice",`+
		`"approver":false,"token_iat":2,"iat":2,"exp":3}`, "")
	r.send(alicePost(pid(3), now()))
	if subject, _ := r.next(t); subject != "bus.hu.home.-" {
		t.Fatalf("anchor null: %s", subject)
	}
}

// RT-6.42 step 1: a reaction's key is its post, emoji, sender and kind, and
// the opposite kind clears it, so a 👍 taken back and given again counts.
func TestAReactionCountsOncePerKindAndAgainAfterItsRemoval(t *testing.T) {
	r := newRig(t, nil)
	r.connect(1)
	ctx := context.Background()
	if err := r.kv.Save(ctx, "home", 7, mirror.Post{ID: pid(1)}); err != nil {
		t.Fatal(err)
	}
	add := &mmws.Reaction{PostID: pid(1), UserID: bobID, ChannelID: cid, EmojiName: "+1", CreateAt: now(), Added: true}
	del := &mmws.Reaction{PostID: pid(1), UserID: bobID, ChannelID: cid, EmojiName: "+1", Added: false}
	r.send(add)
	_, body := r.next(t)
	if !equal(body, map[string]any{"v": 1.0, "kind": "reaction", "emoji": "+1", "name": "bob", "mm": pid(1), "ref": 7.0}) {
		t.Fatalf("reaction %v", body)
	}
	r.send(add)
	r.none(t)
	r.send(del)
	if _, body := r.next(t); body["kind"] != "unreaction" {
		t.Fatalf("removal %v", body)
	}
	r.send(del)
	r.none(t)
	r.send(add)
	if _, body := r.next(t); body["kind"] != "reaction" {
		t.Fatalf("given again %v", body)
	}
}

// RT-6.42 step 1 (point 11): after a reconnect the bridge reads the home's
// posts since its watermark minus a margin and carries what the socket
// missed: a new post, a reaction on an older post (an ask), a removal of a
// reaction it carried; never an older edited post, and nothing beyond ten
// minutes back. On the first start it carries nothing from before.
func TestTheCatchUpCarriesWhatTheSocketMissed(t *testing.T) {
	r := newRig(t, nil)
	t0 := now()
	r.mm.setPosts(map[string]any{"id": pid(1), "user_id": aliceID, "channel_id": cid, "message": "before",
		"create_at": t0 - 1000, "update_at": t0 - 1000})
	r.connect(1) // first start: no watermark, nothing from before
	r.none(t)
	wm, ok, err := r.kv.Watermark(context.Background(), "home")
	if !ok || err != nil || wm < t0-1000 || wm > now() {
		t.Fatalf("first start's watermark %d %v %v", wm, ok, err)
	}
	// a reaction carried live, later removed during the gap
	r.send(&mmws.Reaction{PostID: pid(2), UserID: bobID, ChannelID: cid, EmojiName: "eyes", CreateAt: wm + 1, Added: true})
	r.next(t)
	r.send(&mmws.Reaction{PostID: pid(7), UserID: bobID, ChannelID: cid, EmojiName: "eyes", CreateAt: wm + 1, Added: true})
	r.next(t)
	wm, _, _ = r.kv.Watermark(context.Background(), "home")
	r.up.Store(0) // the socket drops
	ask := pid(3) // an agent's ask, older than the watermark
	r.mm.setPosts(
		map[string]any{"id": pid(4), "user_id": aliceID, "channel_id": cid, "message": "old, edited",
			"create_at": wm - 60000, "update_at": wm + 100, "edit_at": wm + 100, "metadata": map[string]any{}},
		map[string]any{"id": ask, "user_id": otherID, "channel_id": cid, "message": "may I?",
			"create_at": wm - 120000, "update_at": wm + 200, "metadata": map[string]any{
				"reactions": []any{map[string]any{"user_id": aliceID, "post_id": ask, "emoji_name": "+1", "create_at": wm + 200}}}},
		map[string]any{"id": pid(2), "user_id": otherID, "channel_id": cid, "message": "watched",
			"create_at": wm - 1000, "update_at": wm + 300, "metadata": map[string]any{}},
		map[string]any{"id": pid(5), "user_id": aliceID, "channel_id": cid, "message": "during the gap",
			"create_at": wm + 400, "update_at": wm + 400, "metadata": map[string]any{}},
		// deleted since: its reactions are gone with it, which is no removal
		map[string]any{"id": pid(7), "user_id": otherID, "channel_id": cid, "message": "deleted",
			"create_at": wm - 2000, "update_at": wm + 500, "delete_at": wm + 500, "metadata": map[string]any{}},
	)
	r.connect(2)
	got := map[string]string{}
	for range 3 {
		_, body := r.next(t)
		got[body["mm"].(string)] = body["kind"].(string)
	}
	want := map[string]string{ask: "reaction", pid(2): "unreaction", pid(5): "post"}
	if !equal(toAny(got), toAny(want)) {
		t.Fatalf("caught up %v, want %v", got, want)
	}
	if since := r.mm.since.Load(); since != wm-DefaultMargin.Milliseconds() {
		t.Fatalf("read since %d, want the watermark %d minus the margin", since, wm)
	}
	r.none(t)
	// the same read again carries nothing twice
	r.connect(3)
	r.none(t)
	// a gap past ten minutes: what is older is not carried
	r.up.Store(0)
	time.Sleep(100 * time.Millisecond) // no signal tick moves the watermark now
	if err := r.kv.SetWatermark(context.Background(), "home", t0-30*60000); err != nil {
		t.Fatal(err)
	}
	r.mm.setPosts(map[string]any{"id": pid(6), "user_id": aliceID, "channel_id": cid, "message": "too old",
		"create_at": t0 - 20*60000, "update_at": t0 - 20*60000})
	r.connect(4)
	r.none(t) // settles the catch-up: the events channel is unbuffered
	if since := r.mm.since.Load(); since < t0-DefaultReach.Milliseconds()-1000 {
		t.Fatalf("read since %d: more than ten minutes back", since)
	}
}

func toAny(m map[string]string) map[string]any {
	out := map[string]any{}
	for k, v := range m {
		out[k] = v
	}
	return out
}

// RT-6.42 step 7 (point 12): the signal goes out while the socket the home
// caught up on is up, and not once it dropped; a refused bucket write stops
// the home and its signal, and the retry carries on once the bucket takes
// writes again.
func TestTheSignalFollowsTheSocketAndTheBuckets(t *testing.T) {
	broken := &flakySeen{}
	r := newRig(t, broken)
	broken.inner = r.seen
	r.connect(1)
	m := waitSignal(t, r.sig)
	var sig map[string]any
	if err := json.Unmarshal(m.Data, &sig); err != nil || m.Subject != "presence.bridge.home.v1" {
		t.Fatalf("%s %s", m.Subject, m.Data)
	}
	if sig["v"] != 1.0 || sig["home"] != "home" || sig["people"] != true ||
		sig["exp"].(float64)-sig["iat"].(float64) != DefaultSignalValid.Seconds() {
		t.Fatalf("signal %v", sig)
	}
	r.up.Store(0) // the socket dropped
	drain(r.sig)
	noSignal(t, r.sig)
	r.connect(2)
	waitSignal(t, r.sig)
	// the bucket refuses: the home stops, its signal with it
	broken.fail.Store(true)
	post := map[string]any{"id": pid(1), "user_id": aliceID, "channel_id": cid, "message": "go ahead",
		"create_at": now(), "update_at": now()}
	r.mm.setPosts(post)
	r.send(alicePost(pid(1), post["create_at"].(int64)))
	drain(r.sig)
	noSignal(t, r.sig)
	// and once it takes writes again, the retry's catch-up carries the post
	// the refusal held back, and the signal comes back
	broken.fail.Store(false)
	if _, body := r.next(t); body["mm"] != pid(1) {
		t.Fatalf("after the refusal %v", body)
	}
	waitSignal(t, r.sig)
}

type flakySeen struct {
	inner Seen
	fail  atomic.Bool
}

var errFull = errors.New("maximum bytes exceeded")

func (f *flakySeen) Post(ctx context.Context, p string) (bool, error) {
	if f.fail.Load() {
		return false, errFull
	}
	return f.inner.Post(ctx, p)
}
func (f *flakySeen) MarkPost(ctx context.Context, p string) error {
	if f.fail.Load() {
		return errFull
	}
	return f.inner.MarkPost(ctx, p)
}
func (f *flakySeen) Reactions(ctx context.Context, p string) (map[string]string, error) {
	if f.fail.Load() {
		return nil, errFull
	}
	return f.inner.Reactions(ctx, p)
}
func (f *flakySeen) SetReactions(ctx context.Context, p string, k map[string]string) error {
	if f.fail.Load() {
		return errFull
	}
	return f.inner.SetReactions(ctx, p, k)
}

// RT-6.44 (RT-6.42 step 7): the signal names bot_prefix only while the
// agents' own bots are on; hosts before that release refuse the field.
func TestTheSignalNamesTheBotPrefixOnlyWhileOn(t *testing.T) {
	for _, prefix := range []string{"", "bb-"} {
		r := newRigWith(t, nil, func(b *Bridge) { b.BotPrefix = prefix })
		r.connect(1)
		var sig map[string]any
		if err := json.Unmarshal(waitSignal(t, r.sig).Data, &sig); err != nil {
			t.Fatal(err)
		}
		got, has := sig["bot_prefix"]
		if has != (prefix != "") || (has && got != prefix) {
			t.Fatalf("prefix %q: signal %v", prefix, sig)
		}
	}
}

func waitSignal(t *testing.T, ch chan *nats.Msg) *nats.Msg {
	t.Helper()
	select {
	case m := <-ch:
		return m
	case <-time.After(3 * time.Second):
		t.Fatal("no signal")
	}
	return nil
}

func noSignal(t *testing.T, ch chan *nats.Msg) {
	t.Helper()
	select {
	case m := <-ch:
		t.Fatalf("a signal while it must not: %s", m.Data)
	case <-time.After(300 * time.Millisecond):
	}
}

func drain(ch chan *nats.Msg) {
	time.Sleep(100 * time.Millisecond)
	for {
		select {
		case <-ch:
		default:
			return
		}
	}
}

// RT-6.42 step 3: every start makes a consumer of its own, so a restart —
// also one within the old consumer's inactive threshold — reads the last
// record of every account again; no home signals before it has.
func TestAfterARestartABoundPersonKeepsTheAnchor(t *testing.T) {
	r := newRig(t, nil)
	r.record(t, aliceID, `{"v":1,"account":"`+aliceID+`","anchor":"alice","name":"alice",`+
		`"approver":true,"token_iat":1,"iat":1,"exp":2}`, "alice")
	r.stop()               // the bridge stops ...
	again := newAccounts() // ... and starts again, its old consumer still there
	r.b.Anchors = again
	r.connect(1)
	noSignal(t, r.sig) // the records are not read yet
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go func() { _ = again.Run(ctx, r.nc) }()
	<-again.Ready
	waitSignal(t, r.sig) // the retry catches up once they are
	if got := anchorOf(t, again, aliceID); got != "alice" || !again.CaughtUp() {
		t.Fatalf("after the restart: %q", got)
	}
	r.send(alicePost(pid(1), now()))
	if subject, _ := r.next(t); subject != "bus.hu.home.alice" {
		t.Fatalf("after the restart: %s", subject)
	}
}

// Why a fresh name per start (RT-6.42 step 3): a create with the config of a
// consumer that still exists returns that consumer, which hands out nothing
// it handed out before, and one with another config is refused.
func TestACreateOfAnExistingConsumerHandsOutNothingAgain(t *testing.T) {
	l := newLab(t)
	ctx := context.Background()
	if err := l.nc.Publish("presence.account.mattermost."+aliceID+".v1", []byte("rec")); err != nil {
		t.Fatal(err)
	}
	got := make(chan *nats.Msg, 8)
	if _, err := l.nc.ChanSubscribe("deliver.probe", got); err != nil {
		t.Fatal(err)
	}
	cfg := jetstream.ConsumerConfig{Name: "probe", FilterSubject: AccountsFilter, DeliverSubject: "deliver.probe",
		DeliverPolicy: jetstream.DeliverLastPerSubjectPolicy, AckPolicy: jetstream.AckNonePolicy,
		InactiveThreshold: 30 * time.Second}
	if _, err := l.js.CreatePushConsumer(ctx, "PRESENCE", cfg); err != nil {
		t.Fatal(err)
	}
	select {
	case <-got:
	case <-time.After(3 * time.Second):
		t.Fatal("the first consumer delivered nothing")
	}
	if _, err := l.js.CreatePushConsumer(ctx, "PRESENCE", cfg); err != nil {
		t.Fatalf("(a) the same config again: %v", err)
	}
	select {
	case m := <-got:
		t.Fatalf("(a) the same config handed out again: %s", m.Data)
	case <-time.After(300 * time.Millisecond):
	}
	cfg.InactiveThreshold = 31 * time.Second
	if _, err := l.js.CreatePushConsumer(ctx, "PRESENCE", cfg); err == nil {
		t.Fatal("(b) another config was taken")
	}
}

// RT-6.42 step 3 (point 10): before the login service writes any record, the
// idle heartbeat says nothing is pending; every account goes out under "-".
func TestWithoutRecordsTheHeartbeatSaysCaughtUp(t *testing.T) {
	newLab(t) // waits until the idle heartbeat says the records are read
}

// RT-6.42 step 1 and its error table: a catch-up that fails half way moves
// no watermark, so the retry carries the older posts too; the read goes
// oldest first, a root before its reply.
func TestAnInterruptedCatchUpLosesNothing(t *testing.T) {
	r := newRig(t, nil)
	r.connect(1) // the first start sets the watermark
	r.none(t)
	wm, _, _ := r.kv.Watermark(context.Background(), "home")
	r.up.Store(0)
	r.mm.mu.Lock()
	r.mm.failUser[bobID] = 1 // Mattermost fails once on bob, the older post
	r.mm.mu.Unlock()
	r.mm.setPosts(
		map[string]any{"id": pid(2), "user_id": aliceID, "channel_id": cid, "message": "newer",
			"create_at": wm + 200, "update_at": wm + 200, "metadata": map[string]any{}},
		map[string]any{"id": pid(1), "user_id": bobID, "channel_id": cid, "message": "older",
			"create_at": wm + 100, "update_at": wm + 100, "metadata": map[string]any{}},
	)
	r.connect(2)
	// the retry (every 50 ms here) carries both, the older first
	_, first := r.next(t)
	_, second := r.next(t)
	if first["mm"] != pid(1) || second["mm"] != pid(2) {
		t.Fatalf("carried %v then %v, want the older then the newer", first["mm"], second["mm"])
	}
	r.none(t)
}

// RT-6.42 step 4: a publish the server refuses is an error, nothing is
// marked carried, the home stops and its signal with it.
func TestARefusedPublishStopsTheHome(t *testing.T) {
	r := newRig(t, nil)
	refusing := &refuser{}
	r.b.NATS = refusing
	r.connect(1)
	at := now()
	// the retry's catch-up finds the post again, and is refused again
	r.mm.setPosts(map[string]any{"id": pid(1), "user_id": aliceID, "channel_id": cid, "message": "go ahead",
		"create_at": at, "update_at": at})
	r.send(alicePost(pid(1), at))
	r.none(t)
	if done, _ := r.seen.Post(context.Background(), pid(1)); done {
		t.Fatal("a refused post is marked carried")
	}
	before := refusing.signals.Load()
	time.Sleep(300 * time.Millisecond)
	if refusing.signals.Load() != before {
		t.Fatal("a stopped home still signals")
	}
}

// #318, RT-6.36: between a home's record and the reconnect that brings its
// rights through the login service's callout, the bridge's publishes in that
// home are refused. The home stops and nothing is marked carried; once the
// right has come its retry carries the post, so nothing is lost.
func TestAPostRefusedUntilTheHomesRightComesIsCarriedAfterwards(t *testing.T) {
	r := newRig(t, nil)
	gate := &untilRight{next: r.b.NATS}
	r.b.NATS = gate
	r.connect(1)
	at := now()
	r.mm.setPosts(map[string]any{"id": pid(1), "user_id": aliceID, "channel_id": cid, "message": "go ahead",
		"create_at": at, "update_at": at})
	r.send(alicePost(pid(1), at))
	r.none(t)
	if done, _ := r.seen.Post(context.Background(), pid(1)); done {
		t.Fatal("a refused post is marked carried")
	}
	gate.open.Store(true) // the reconnect brought the home's rights
	if _, got := r.next(t); got["mm"] != pid(1) {
		t.Fatalf("carried %v after the right came, want the refused post", got["mm"])
	}
	// The mark is written after the publish returns (Bridge.post: publish, then
	// Seen.MarkPost), so the test can read the post before the mark is there:
	// it waits for the mark, as the release suite's run showed (bridge run
	// 48508556926, also seen without -race).
	deadline := time.Now().Add(3 * time.Second)
	for {
		if done, _ := r.seen.Post(context.Background(), pid(1)); done {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("the post is not marked carried once it went out")
		}
		time.Sleep(5 * time.Millisecond)
	}
}

// untilRight refuses the people's subjects until open, as a credential
// without the home's right does; then it publishes through next.
type untilRight struct {
	next Publisher
	open atomic.Bool
}

func (g *untilRight) Publish(subject string, data []byte) error {
	if !g.open.Load() && strings.HasPrefix(subject, "bus.hu.") {
		return errors.New("publish " + subject + ": refused: permissions violation")
	}
	return g.next.Publish(subject, data)
}

type refuser struct{ signals atomic.Int64 }

func (f *refuser) Publish(subject string, _ []byte) error {
	if strings.HasPrefix(subject, "presence.bridge.") {
		f.signals.Add(1)
		return nil
	}
	return errors.New("publish " + subject + ": refused: permissions violation")
}

// Confirmed returns the server's refusal of a publish as an error.
func TestConfirmedSeesARefusal(t *testing.T) {
	dir := t.TempDir()
	opts := &natsserver.Options{Host: "127.0.0.1", Port: -1, NoLog: true, NoSigs: true, StoreDir: dir,
		Users: []*natsserver.User{{Username: "u", Password: "pw",
			Permissions: &natsserver.Permissions{Publish: &natsserver.SubjectPermission{Allow: []string{"bus.hu.home.*"}}}}}}
	srv, err := natsserver.NewServer(opts)
	if err != nil {
		t.Fatal(err)
	}
	go srv.Start()
	if !srv.ReadyForConnections(5 * time.Second) {
		t.Fatal("nats-server not ready")
	}
	t.Cleanup(srv.Shutdown)
	nc, err := nats.Connect(srv.ClientURL(), nats.UserInfo("u", "pw"),
		nats.ErrorHandler(func(*nats.Conn, *nats.Subscription, error) {}))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	c := Confirmed{NC: nc}
	if err := c.Publish("bus.hu.home.alice", []byte("{}")); err != nil {
		t.Fatalf("an allowed publish: %v", err)
	}
	if err := c.Publish("bus.hu.other.alice", []byte("{}")); err == nil {
		t.Fatal("a refused publish passed")
	}
	if err := c.Publish("bus.hu.home.bob", []byte("{}")); err != nil {
		t.Fatalf("an allowed publish after a refusal: %v", err)
	}
}

// RT-6.42 step 1: while a home is connected and quiet its watermark moves
// along with Mattermost's clock, a minute behind, so a later reconnect does
// not reach back to the last carried post.
func TestAQuietHomesWatermarkMovesAlong(t *testing.T) {
	r := newRig(t, nil)
	if err := r.kv.SetWatermark(context.Background(), "home", now()-5*60000); err != nil {
		t.Fatal(err)
	}
	r.connect(1)
	deadline := time.Now().Add(3 * time.Second)
	for {
		wm, _, _ := r.kv.Watermark(context.Background(), "home")
		if wm >= now()-liveSlack.Milliseconds()-2000 {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("the watermark stays at %d", wm)
		}
		time.Sleep(20 * time.Millisecond)
	}
}

// RT-6.42 step 3: a consumer that is gone (NATS away past its threshold, or
// removed) goes silent; the bridge makes a new one and reads the records.
func TestAGoneConsumerIsMadeAgain(t *testing.T) {
	l := newLab(t)
	ctx := context.Background()
	name, deliver := accountConsumer(t, l)
	if name == "" {
		t.Fatal("no account consumer")
	}
	if err := l.js.DeleteConsumer(ctx, "PRESENCE", name); err != nil {
		t.Fatal(err)
	}
	l.record(t, aliceID, `{"v":1,"account":"`+aliceID+`","anchor":"alice","name":"alice",`+
		`"approver":true,"token_iat":1,"iat":1,"exp":2}`, "alice")
	if again, to := accountConsumer(t, l); again != AccountsConsumer || to == deliver {
		t.Fatalf("consumer %q to %q after one to %q", again, to, deliver)
	}
}

// accountConsumer is the bridge's current consumer of the account records.
func accountConsumer(t *testing.T, l *lab) (name, deliver string) {
	t.Helper()
	ctx := context.Background()
	st, err := l.js.Stream(ctx, "PRESENCE")
	if err != nil {
		t.Fatal(err)
	}
	lister := st.ListConsumers(ctx)
	for info := range lister.Info() {
		if info.Name == AccountsConsumer {
			name, deliver = info.Name, info.Config.DeliverSubject
		}
	}
	return name, deliver // "" while there is none
}

// RT-6.42 step 3: a new consumer reads the records into a map of its own,
// so an account whose record went away meanwhile keeps no old anchor.
func TestANewConsumerKeepsNoStaleAnchor(t *testing.T) {
	l := newLab(t)
	ctx := context.Background()
	l.record(t, aliceID, `{"v":1,"account":"`+aliceID+`","anchor":"alice","name":"alice",`+
		`"approver":true,"token_iat":1,"iat":1,"exp":2}`, "alice")
	st, err := l.js.Stream(ctx, "PRESENCE")
	if err != nil {
		t.Fatal(err)
	}
	if err := st.Purge(ctx, jetstream.WithPurgeSubject("presence.account.mattermost."+aliceID+".v1")); err != nil {
		t.Fatal(err)
	}
	name, deliver := accountConsumer(t, l)
	if name == "" {
		t.Fatal("no account consumer")
	}
	if err := l.js.DeleteConsumer(ctx, "PRESENCE", name); err != nil {
		t.Fatal(err)
	}
	deadline := time.Now().Add(3 * time.Second)
	for {
		if again, to := accountConsumer(t, l); again != "" && to != deliver && l.acc.CaughtUp() && l.acc.Anchor(aliceID) == "" {
			return
		}
		if time.Now().After(deadline) {
			t.Fatalf("after a new consumer: anchor %q, caught up %v", l.acc.Anchor(aliceID), l.acc.CaughtUp())
		}
		time.Sleep(20 * time.Millisecond)
	}
}

// RT-6.42 step 3: with ack none a delivery lost on the way shows as a gap
// in the consumer's sequence; the bridge starts over with a new consumer.
func TestAGapInTheDeliveriesStartsOver(t *testing.T) {
	l := newLab(t)
	name, deliver := accountConsumer(t, l)
	if name == "" {
		t.Fatal("no account consumer")
	}
	// a heartbeat that says five were delivered, which the bridge never got
	// (the server refuses a forged $JS.ACK reply, so the heartbeat stands in)
	hb := nats.NewMsg(deliver)
	hb.Header.Set("Status", "100")
	hb.Header.Set("Description", "Idle Heartbeat")
	hb.Header.Set("Nats-Last-Consumer", "5")
	if err := l.nc.PublishMsg(hb); err != nil {
		t.Fatal(err)
	}
	// the old consumer is still there: the bridge waits for it to go, then
	// makes a new one with a fresh delivery subject
	deadline := time.Now().Add(5 * time.Second)
	for {
		if again, to := accountConsumer(t, l); again != "" && to != deliver && l.acc.CaughtUp() {
			return
		}
		if time.Now().After(deadline) {
			t.Fatal("no new consumer after a gap")
		}
		time.Sleep(20 * time.Millisecond)
	}
}

// RT-6.42 step 3: a restart within the old consumer's threshold finds it
// still there; the bridge stays unsubscribed for the threshold, creates
// again and reads the records.
func TestARestartWithinTheThresholdWaitsForTheOldConsumer(t *testing.T) {
	l := newLab(t)
	l.record(t, aliceID, `{"v":1,"account":"`+aliceID+`","anchor":"alice","name":"alice",`+
		`"approver":true,"token_iat":1,"iat":1,"exp":2}`, "alice")
	_, old := accountConsumer(t, l)
	l.stop() // the bridge stops, and starts again at once
	again := newAccounts()
	start := time.Now()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go func() { _ = again.Run(ctx, l.nc) }()
	deadline := time.Now().Add(5 * time.Second)
	for !again.CaughtUp() || again.Anchor(aliceID) != "alice" {
		if time.Now().After(deadline) {
			t.Fatal("the restarted bridge never read the records")
		}
		time.Sleep(20 * time.Millisecond)
	}
	if _, to := accountConsumer(t, l); to == old {
		t.Fatal("still the old consumer")
	}
	t.Logf("read again after %s", time.Since(start).Round(10*time.Millisecond))
}

// RT-6.42 step 1: the quiet home's watermark moves at the signal only when no
// event is queued; a queued one may be older than the minute's slack.
func TestTheWatermarkWaitsForQueuedEvents(t *testing.T) {
	l := newLab(t)
	ctx := context.Background()
	events := make(chan mmws.Event, 1)
	b := &Bridge{Homes: homes.Fixed("home"), Log: quiet(), NATS: Confirmed{NC: l.nc}, Store: l.kv, Seen: l.seen,
		Anchors: l.acc, Events: events, Up: func() uint64 { return 1 }}
	b.defaults()
	h := b.homes[0]
	h.stopped, h.caughtUp, h.wm = false, 1, 1000
	events <- &mmws.Posted{}
	b.signal(ctx, h)
	if wm, ok, _ := l.kv.Watermark(ctx, "home"); ok || h.wm != 1000 {
		t.Fatalf("moved with an event queued: %d", wm)
	}
	<-events
	b.signal(ctx, h)
	if wm, ok, _ := l.kv.Watermark(ctx, "home"); !ok || wm <= 1000 {
		t.Fatalf("did not move when nothing was queued: %d %v", wm, ok)
	}
}

// RT-6.42 step 7: while the account records are read afresh (a new
// consumer), a quiet home sends no signal.
func TestNoSignalWhileTheRecordsAreReadAgain(t *testing.T) {
	r := newRig(t, nil)
	r.connect(1)
	waitSignal(t, r.sig)
	pending := &notCaughtUp{r.acc}
	r.b.Anchors = pending
	r.send(&mmws.Posted{PostID: pid(9), UserID: aliceID, ChannelID: elsewID}) // hands the swap over
	drain(r.sig)
	noSignal(t, r.sig)
}

type notCaughtUp struct{ *Accounts }

func (notCaughtUp) CaughtUp() bool { return false }

// RT-6.42 step 4: each event carried is one INFO line with the home, what it
// was, the Mattermost post id and the subject, and nothing of the text or the
// person's name.
func TestACarriedEventIsLoggedWithoutItsText(t *testing.T) {
	var buf syncBuf
	r := newRig(t, nil)
	r.b.Log = slog.New(slog.NewTextHandler(&buf, nil))
	r.record(t, aliceID, `{"v":1,"account":"`+aliceID+`","anchor":"alice.example","name":"alice",`+
		`"approver":true,"token_iat":1,"iat":1,"exp":2}`, "alice.example")
	r.connect(1)
	r.send(alicePost(pid(1), now()))
	r.next(t)
	r.send(&mmws.Reaction{PostID: pid(1), UserID: aliceID, ChannelID: cid, EmojiName: "thumbsup", CreateAt: now(), Added: true})
	r.next(t)
	r.send(&mmws.Reaction{PostID: pid(1), UserID: aliceID, ChannelID: cid, EmojiName: "thumbsup", CreateAt: now(), Added: false})
	r.next(t)
	r.send(alicePost(pid(1), now())) // a repeat is carried no more
	r.none(t)
	var lines []string
	for _, l := range strings.Split(strings.TrimSpace(buf.String()), "\n") {
		if strings.Contains(l, "inbound: carried") {
			lines = append(lines, l)
		}
	}
	if len(lines) != 3 {
		t.Fatalf("%d carried lines in %s", len(lines), buf.String())
	}
	for i, what := range []string{"post", "reaction", "unreaction"} {
		for _, want := range []string{"level=INFO", "home=home", "what=" + what, "post=" + pid(1),
			"subject=bus.hu.home.alice~example"} {
			if !strings.Contains(lines[i], want) {
				t.Errorf("%q misses %q", lines[i], want)
			}
		}
	}
	for _, leak := range []string{"go ahead", "thumbsup", `alice\b`, "x_task"} {
		if regexp.MustCompile(leak).MatchString(strings.ReplaceAll(strings.Join(lines, "\n"), "alice~example", "")) {
			t.Errorf("a carried line leaks %q: %s", leak, lines)
		}
	}
}

// syncBuf is a log sink the bridge's goroutine and the test share.
type syncBuf struct {
	mu sync.Mutex
	b  strings.Builder
}

func (s *syncBuf) Write(p []byte) (int, error) { s.mu.Lock(); defer s.mu.Unlock(); return s.b.Write(p) }
func (s *syncBuf) String() string              { s.mu.Lock(); defer s.mu.Unlock(); return s.b.String() }

// RT-6.42 step 4: a publish NATS refuses is no carried event and logs no
// "carried" line.
func TestARefusedPublishLogsNoCarriedLine(t *testing.T) {
	var buf syncBuf
	r := newRig(t, nil)
	r.b.Log = slog.New(slog.NewTextHandler(&buf, nil))
	r.b.NATS = &refuser{}
	r.record(t, aliceID, `{"v":1,"account":"`+aliceID+`","anchor":"alice.example","name":"alice",`+
		`"approver":true,"token_iat":1,"iat":1,"exp":2}`, "alice.example")
	r.connect(1)
	r.send(alicePost(pid(1), now()))
	r.none(t)
	time.Sleep(150 * time.Millisecond)
	if strings.Contains(buf.String(), "inbound: carried") {
		t.Fatalf("a refused publish is logged as carried: %s", buf.String())
	}
}

// RT-6.44: Owner reads the records the other way round, anchor to account:
// nothing before they are read, nothing for an anchor no record binds or two
// records bind, and a record's change moves it.
func TestOwnerIsTheOneAccountWhoseRecordBindsTheAnchor(t *testing.T) {
	const a1, a2 = "aaaaaaaaaaaaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbbbbbbbbbbbb"
	rec := func(uid, anchor string) []byte {
		return []byte(`{"v":1,"account":"` + uid + `","anchor":` + anchor + `,"name":"x",` +
			`"approver":false,"token_iat":1,"iat":1,"exp":9999999999}`)
	}
	acc := newAccounts()
	acc.one("presence.account.mattermost."+a1+".v1", rec(a1, `"alice"`))
	if acc.Owner("alice") != "" {
		t.Fatal("an owner before the records are read")
	}
	acc.caught()
	if got := acc.Owner("alice"); got != a1 {
		t.Fatalf("owner %q", got)
	}
	if acc.Owner("bob") != "" || acc.Owner("") != "" {
		t.Fatal("an owner without a record")
	}
	acc.one("presence.account.mattermost."+a2+".v1", rec(a2, `"alice"`))
	if acc.Owner("alice") != "" {
		t.Fatal("an owner although two records bind the anchor")
	}
	acc.one("presence.account.mattermost."+a1+".v1", rec(a1, `null`))
	if got := acc.Owner("alice"); got != a2 {
		t.Fatalf("after the change: %q", got)
	}
}

// #318 (the manage page's walk): Watch tells the home keeper when an account
// may have become bound anew, so a person is added to their homes' channels
// at once: at the catch-up, for a new or changed anchor and for a new or
// changed proof; never while a new consumer stages, and never for a record or
// a proof each login writes again as it was.
func TestWatchTellsOfAnAccountBoundAnew(t *testing.T) {
	const uid = "aaaaaaaaaaaaaaaaaaaaaaaaaa"
	rec := func(anchor string, iat int) []byte {
		return []byte(fmt.Sprintf(`{"v":1,"account":"%s","anchor":%s,"name":"x","approver":false,`+
			`"token_iat":%d,"iat":%d,"exp":9999999999}`, uid, anchor, iat, iat))
	}
	proof := func(data string, iat int) []byte {
		return []byte(fmt.Sprintf(`{"v":1,"account":"%s","auth_service":"openid","auth_data":"%s","iat":%d}`,
			uid, data, iat))
	}
	acc := newAccounts()
	w := acc.Watch()
	told := func() bool {
		select {
		case <-w:
			return true
		default:
			return false
		}
	}
	acc.one("presence.account.mattermost."+uid+".v1", rec(`"carol"`, 1))
	acc.one("presence.account.mattermost."+uid+".auth.v1", proof("sub-carol", 1))
	if told() {
		t.Fatal("told while the new consumer stages")
	}
	acc.caught()
	if !told() {
		t.Fatal("not told at the catch-up")
	}
	acc.one("presence.account.mattermost."+uid+".v1", rec(`"carol"`, 2))
	acc.one("presence.account.mattermost."+uid+".auth.v1", proof("sub-carol", 2))
	if told() {
		t.Fatal("told for a record and a proof written again as they were")
	}
	acc.one("presence.account.mattermost."+uid+".v1", rec(`"dave"`, 3))
	if !told() {
		t.Fatal("not told for a changed anchor")
	}
	acc.one("presence.account.mattermost."+uid+".v1", rec(`null`, 4))
	if told() {
		t.Fatal("told for an account unbound")
	}
	acc.one("presence.account.mattermost."+uid+".auth.v1", proof("sub-dave", 5))
	if !told() {
		t.Fatal("not told for a changed proof")
	}
	const other = "bbbbbbbbbbbbbbbbbbbbbbbbbb"
	acc.one("presence.account.mattermost."+other+".v1", []byte(`{"v":1,"account":"`+other+
		`","anchor":"erin","name":"x","approver":false,"token_iat":1,"iat":1,"exp":9999999999}`))
	if !told() {
		t.Fatal("not told for a new account")
	}
	// A new consumer (as after a reconnect) reads the records again: told only
	// when a binding differs from the records it replaces (#755's review).
	again := func(anchor, data string) {
		acc.mu.Lock()
		acc.staging, acc.sproofs, acc.caughtUp = map[string]Account{}, map[string]Proof{}, false
		acc.mu.Unlock()
		acc.one("presence.account.mattermost."+uid+".v1", rec(anchor, 9))
		acc.one("presence.account.mattermost."+uid+".auth.v1", proof(data, 9))
		acc.one("presence.account.mattermost."+other+".v1", []byte(`{"v":1,"account":"`+other+
			`","anchor":"erin","name":"x","approver":false,"token_iat":9,"iat":9,"exp":9999999999}`))
		acc.caught()
	}
	again(`null`, "sub-dave")
	if told() {
		t.Fatal("told at a re-read that changed no binding")
	}
	again(`"dave"`, "sub-dave")
	if !told() {
		t.Fatal("not told at a re-read with a binding new since the last read")
	}
	again(`"dave"`, "sub-dave2")
	if !told() {
		t.Fatal("not told at a re-read with a changed proof")
	}
	again(`"dave"`, "sub-dave2")
	if told() {
		t.Fatal("told at a second re-read as the first")
	}
}

// ADR-014 phase 5 piece 5: Record is the record itself, which a history answer
// carries beside a person's post, and false for an account that is unbound or
// has none.
func TestRecordIsTheAccountsNewestRecord(t *testing.T) {
	const uid = "aaaaaaaaaaaaaaaaaaaaaaaaaa"
	rec := []byte(`{"v":1,"account":"` + uid + `","anchor":"alice","name":"Alice",` +
		`"approver":true,"token_iat":10,"iat":11,"exp":9999999999}`)
	acc := newAccounts()
	acc.one("presence.account.mattermost."+uid+".v1", rec)
	if _, ok := acc.Record(uid); ok {
		t.Fatal("a record before the consumer caught up")
	}
	acc.caught()
	got, ok := acc.Record(uid)
	if !ok || got.Anchor != "alice" || got.Name != "Alice" || !got.Approver ||
		got.TokenIat != 10 || got.Iat != 11 || got.Exp != 9999999999 {
		t.Fatalf("the record: %+v %v", got, ok)
	}
	if _, ok := acc.Record("bbbbbbbbbbbbbbbbbbbbbbbbbb"); ok {
		t.Fatal("a record for an account without one")
	}
	// unbound: the record is no person's any more
	acc.one("presence.account.mattermost."+uid+".v1",
		[]byte(`{"v":1,"account":"`+uid+`","anchor":null,"name":"Alice","approver":true,`+
			`"token_iat":12,"iat":12,"exp":9999999999}`))
	if _, ok := acc.Record(uid); ok {
		t.Fatal("an unbound account's record")
	}
}

type allOn map[int]bool

func (a allOn) On(piece int, _ string) bool { return a[piece] }
func (allOn) CaughtUp() bool                { return true }

// RT-6.11 step 7, plan B piece 6: the signal names piece 6 only while its
// switch is on, so a host sends an ask over NATS only to a bridge that posts it.
func TestTheSignalNamesPiece6OnlyWhileItsSwitchIsOn(t *testing.T) {
	for _, on := range []bool{false, true} {
		r := newRigWith(t, nil, func(b *Bridge) { b.Switches = allOn{6: on} })
		r.connect(1)
		var sig map[string]any
		if err := json.Unmarshal(waitSignal(t, r.sig).Data, &sig); err != nil {
			t.Fatal(err)
		}
		got, has := sig["pieces"]
		if list, _ := got.([]any); has != on || (on && (len(list) != 1 || list[0] != float64(6))) {
			t.Fatalf("on %v: signal %v", on, sig)
		}
	}
}

// RT-6.42 step 13, plan B piece 7: the signal names piece 7 beside piece 6,
// each only while its switch is on.
func TestTheSignalNamesPiece7OnlyWhileItsSwitchIsOn(t *testing.T) {
	for _, tc := range []struct {
		on   allOn
		want []any
	}{{allOn{7: true}, []any{float64(7)}}, {allOn{6: true, 7: true}, []any{float64(6), float64(7)}}, {allOn{}, nil}} {
		r := newRigWith(t, nil, func(b *Bridge) { b.Switches = tc.on })
		r.connect(1)
		var sig map[string]any
		if err := json.Unmarshal(waitSignal(t, r.sig).Data, &sig); err != nil {
			t.Fatal(err)
		}
		got, _ := sig["pieces"].([]any)
		if fmt.Sprint(got) != fmt.Sprint(tc.want) {
			t.Fatalf("on %v: signal %v", tc.on, sig)
		}
	}
}

// RT-6.13, plan B piece 10: the signal names piece 10 only while its switch is
// on in the home AND the permission handler is wired (PermissionDMs).
func TestTheSignalNamesPiece10OnlyWhileSwitchAndHandlerAreOn(t *testing.T) {
	for _, tc := range []struct {
		on      allOn
		handler bool
		want    []any
	}{
		{allOn{10: true}, true, []any{float64(10)}},
		{allOn{6: true, 7: true, 10: true}, true, []any{float64(6), float64(7), float64(10)}},
		{allOn{10: true}, false, nil},
		{allOn{}, true, nil},
	} {
		r := newRigWith(t, nil, func(b *Bridge) { b.Switches, b.PermissionDMs = tc.on, tc.handler })
		r.connect(1)
		var sig map[string]any
		if err := json.Unmarshal(waitSignal(t, r.sig).Data, &sig); err != nil {
			t.Fatal(err)
		}
		got, _ := sig["pieces"].([]any)
		if fmt.Sprint(got) != fmt.Sprint(tc.want) {
			t.Fatalf("on %v handler %v: signal %v", tc.on, tc.handler, sig)
		}
	}
}

// RT-6.33, plan B piece 8 (#411): the signal names piece 8 only while its
// switch is on in the home AND the file handler is wired (FileCopies).
func TestTheSignalNamesPiece8OnlyWhileSwitchAndHandlerAreOn(t *testing.T) {
	for _, tc := range []struct {
		on      allOn
		handler bool
		want    []any
	}{
		{allOn{8: true}, true, []any{float64(8)}},
		{allOn{6: true, 8: true, 10: true}, true, []any{float64(6), float64(8)}},
		{allOn{8: true}, false, nil},
		{allOn{}, true, nil},
	} {
		r := newRigWith(t, nil, func(b *Bridge) { b.Switches, b.FileCopies = tc.on, tc.handler })
		r.connect(1)
		var sig map[string]any
		if err := json.Unmarshal(waitSignal(t, r.sig).Data, &sig); err != nil {
			t.Fatal(err)
		}
		got, _ := sig["pieces"].([]any)
		if fmt.Sprint(got) != fmt.Sprint(tc.want) {
			t.Fatalf("on %v handler %v: signal %v", tc.on, tc.handler, sig)
		}
	}
}

// A person's post by the account uid.
func postBy(uid, id string, at int64) *mmws.Posted {
	return &mmws.Posted{PostID: id, UserID: uid, ChannelID: cid, Message: "go ahead", CreateAt: at, UpdateAt: at}
}

// piece4 switches plan B piece 4 on in every home.
type piece4 struct{}

func (piece4) On(piece int, _ string) bool { return piece == ProofPiece }
func (piece4) CaughtUp() bool              { return true }

// proofHome: piece 4 on, and the accounts read with a token that sees how
// they log in (the fake Mattermost shows it to every token).
func proofHome(b *Bridge) { b.Switches, b.Users = piece4{}, b.MM }

// RT-6.42 step 3 (#266, the owner's decision of 2026-11-27), in a home with
// plan B piece 4 on: the login service proved the binding once and published
// its proof; the bridge binds a later post or reaction of the account by what
// Mattermost shows of it now, read with its admin token: the same
// auth_service and auth_data as the proof. An
// OpenID proof and an LDAP proof bind alike; a changed auth_data, another way
// of logging in, a deactivated or a guest account bind nothing: "-".
func TestALaterPostIsBoundOnlyWhileTheAccountLogsInAsProven(t *testing.T) {
	r := newRigWith(t, nil, proofHome)
	r.connect(1)
	rec := func(uid, anchor string) string {
		return `{"v":1,"account":"` + uid + `","anchor":"` + anchor + `","name":"` + anchor +
			`","approver":false,"token_iat":1,"iat":1,"exp":2}`
	}
	for i, tc := range []struct {
		name         string
		proof, shown [2]string // auth_service and auth_data: the proof's, and Mattermost's now
		deact, guest bool
		want         string
	}{
		{"OpenID, as proven", [2]string{"openid", "sub-x"}, [2]string{"openid", "sub-x"}, false, false, "bus.hu.home.p0"},
		{"LDAP, as proven", [2]string{"ldap", "0f1e-uuid"}, [2]string{"ldap", "0f1e-uuid"}, false, false, "bus.hu.home.p1"},
		{"another auth_data", [2]string{"ldap", "0f1e-uuid"}, [2]string{"ldap", "77aa-uuid"}, false, false, "bus.hu.home.-"},
		{"another way of logging in", [2]string{"openid", "sub-x"}, [2]string{"ldap", "sub-x"}, false, false, "bus.hu.home.-"},
		{"a password now", [2]string{"openid", "sub-x"}, [2]string{"", ""}, false, false, "bus.hu.home.-"},
		{"deactivated", [2]string{"openid", "sub-x"}, [2]string{"openid", "sub-x"}, true, false, "bus.hu.home.-"},
		{"a guest", [2]string{"openid", "sub-x"}, [2]string{"openid", "sub-x"}, false, true, "bus.hu.home.-"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			uid := strings.Repeat(string(rune('k'+i)), 26)
			anchor := fmt.Sprintf("p%d", i)
			u := map[string]any{"id": uid, "username": anchor, "is_bot": false,
				"auth_service": tc.shown[0], "auth_data": tc.shown[1]}
			if tc.deact {
				u["delete_at"] = 1
			}
			if tc.guest {
				u["roles"] = "system_guest"
			}
			r.mm.setUser(uid, u)
			r.proof(t, uid, tc.proof[0], tc.proof[1])
			if err := r.nc.Publish("presence.account.mattermost."+uid+".v1", []byte(rec(uid, anchor))); err != nil {
				t.Fatal(err)
			}
			deadline := time.Now().Add(3 * time.Second)
			for r.acc.Bound(uid, tc.proof[0], tc.proof[1]) != anchor {
				if time.Now().After(deadline) {
					t.Fatal("the record and its proof were never read")
				}
				time.Sleep(10 * time.Millisecond)
			}
			r.send(postBy(uid, pid(10+i), now()))
			if subject, _ := r.next(t); subject != tc.want {
				t.Fatalf("post: %s, want %s", subject, tc.want)
			}
			r.send(&mmws.Reaction{PostID: pid(10 + i), UserID: uid, ChannelID: cid, EmojiName: "+1", CreateAt: now(), Added: true})
			if subject, _ := r.next(t); subject != tc.want {
				t.Fatalf("reaction: %s, want %s", subject, tc.want)
			}
		})
	}
}

// RT-6.42 step 3 (#266), piece 4 on: a record without a proof, or with one
// that does not decode or names another account, binds nothing; a proof read
// again after it binds again.
func TestARecordWithoutAProofBindsNothing(t *testing.T) {
	r := newRigWith(t, nil, proofHome)
	r.connect(1)
	if err := r.nc.Publish("presence.account.mattermost."+bobID+".v1", []byte(`{"v":1,"account":"`+bobID+
		`","anchor":"bob","name":"bob","approver":true,"token_iat":1,"iat":1,"exp":2}`)); err != nil {
		t.Fatal(err)
	}
	deadline := time.Now().Add(3 * time.Second)
	for anchorOf(t, r.acc, bobID) != "bob" {
		if time.Now().After(deadline) {
			t.Fatal("the record was never read")
		}
		time.Sleep(10 * time.Millisecond)
	}
	r.send(postBy(bobID, pid(1), now()))
	if subject, _ := r.next(t); subject != "bus.hu.home.-" {
		t.Fatalf("no proof: %s", subject)
	}
	for i, bad := range []string{
		`{"v":1,"account":"` + aliceID + `","auth_service":"openid","auth_data":"sub-bob","iat":1}`,
		`{"v":1,"account":"` + bobID + `","auth_service":"saml","auth_data":"sub-bob","iat":1}`,
		`{"v":1,"account":"` + bobID + `","auth_service":"openid","auth_data":"sub-bob","iat":1,"anchor":"bob"}`,
		`{"type":"io.nats.jetstream.api.v1.stream_msg_get_response"}`,
	} {
		if err := r.nc.Publish("presence.account.mattermost."+bobID+".auth.v1", []byte(bad)); err != nil {
			t.Fatal(err)
		}
		_ = r.nc.Flush()
		time.Sleep(100 * time.Millisecond)
		if got := r.acc.Bound(bobID, "openid", "sub-bob"); got != "" {
			t.Fatalf("proof %d binds %q", i, got)
		}
	}
	r.proof(t, bobID, "openid", "sub-bob")
	deadline = time.Now().Add(3 * time.Second)
	for r.acc.Bound(bobID, "openid", "sub-bob") != "bob" {
		if time.Now().After(deadline) {
			t.Fatal("the proof was never read")
		}
		time.Sleep(10 * time.Millisecond)
	}
	r.send(postBy(bobID, pid(2), now()))
	if subject, _ := r.next(t); subject != "bus.hu.home.bob" {
		t.Fatalf("with its proof: %s", subject)
	}
}

func TestDecodeProofIsStrict(t *testing.T) {
	ok := `{"v":1,"account":"` + aliceID + `","auth_service":"ldap","auth_data":"0f1e","iat":5}`
	if p, err := DecodeProof([]byte(ok)); err != nil || p.Account != aliceID || p.AuthService != "ldap" ||
		p.AuthData != "0f1e" || p.Iat != 5 {
		t.Fatalf("%+v %v", p, err)
	}
	for _, bad := range []string{"", "{}", `{"v":2,"account":"` + aliceID + `","auth_service":"ldap","auth_data":"x","iat":1}`,
		`{"v":1,"account":"short","auth_service":"ldap","auth_data":"x","iat":1}`,
		`{"v":1,"account":"` + aliceID + `","auth_service":"","auth_data":"x","iat":1}`,
		`{"v":1,"account":"` + aliceID + `","auth_service":"ldap","auth_data":"","iat":1}`,
		`{"v":1,"account":"` + aliceID + `","auth_service":"ldap","auth_data":null,"iat":1}`,
		`{"v":1,"account":"` + aliceID + `","auth_service":"ldap","auth_data":"x"}`,
		`{"v":1,"v":1,"account":"` + aliceID + `","auth_service":"ldap","auth_data":"x","iat":1}`,
		ok + " {}"} {
		if _, err := DecodeProof([]byte(bad)); err == nil {
			t.Errorf("decoded %q", bad)
		}
	}
}

// adminUsers reads the accounts as a system admin's token does: with how
// they log in, which the posting bot's token does not see.
type adminUsers struct {
	inner         Mattermost
	service, data string
}

func (a adminUsers) GetUser(ctx context.Context, id string) (mm.User, error) {
	u, err := a.inner.GetUser(ctx, id)
	u.AuthService, u.AuthData = a.service, a.data
	return u, err
}

// RT-6.42 step 3 (#266), piece 4 on: the accounts are read with the admin
// bot's token (Bridge.Users) when there is one: the posting bot's token does
// not see how an account logs in, and without the admin token no person of
// such a home is bound.
func TestTheAccountIsReadWithTheAdminTokenForItsBinding(t *testing.T) {
	const zedID = "zzzzzzzzzzzzzzzzzzzzzzzzzz"
	for _, admin := range []bool{false, true} {
		r := newRigWith(t, nil, func(b *Bridge) {
			b.Switches = piece4{}
			if admin {
				b.Users = adminUsers{inner: b.MM, service: "openid", data: "sub-zed"}
			}
		})
		r.mm.setUser(zedID, map[string]any{"id": zedID, "username": "zed", "is_bot": false}) // as the posting bot sees it
		r.proof(t, zedID, "openid", "sub-zed")
		if err := r.nc.Publish("presence.account.mattermost."+zedID+".v1", []byte(`{"v":1,"account":"`+zedID+
			`","anchor":"zed","name":"zed","approver":false,"token_iat":1,"iat":1,"exp":2}`)); err != nil {
			t.Fatal(err)
		}
		deadline := time.Now().Add(3 * time.Second)
		for r.acc.Bound(zedID, "openid", "sub-zed") != "zed" {
			if time.Now().After(deadline) {
				t.Fatal("the record and its proof were never read")
			}
			time.Sleep(10 * time.Millisecond)
		}
		r.connect(1)
		r.send(postBy(zedID, pid(1), now()))
		want := map[bool]string{false: "bus.hu.home.-", true: "bus.hu.home.zed"}[admin]
		if subject, _ := r.next(t); subject != want {
			t.Fatalf("admin token %v: %s, want %s", admin, subject, want)
		}
	}
}

// RT-6.42 step 3 (#266): with plan B piece 4 off in the home (no switches, a
// record that switches only other pieces, or one older than two hours), the
// bridge carries a person's post under the anchor of the account record alone,
// as before: no proof, no admin token needed. A fresh piece 4 applies the
// proof rules: the same account goes out under "-".
func TestWithPiece4OffTheRecordAloneBindsAsBefore(t *testing.T) {
	const zedID = "zzzzzzzzzzzzzzzzzzzzzzzzzz"
	t0 := time.Now()
	stale := &presence.Switches{}
	stale.Observed("home", []int{4}, t0.Add(-3*time.Hour))
	stale.Observed("other", []int{1}, t0) // the server's time has gone on
	fresh := &presence.Switches{}
	fresh.Observed("home", []int{4}, t0)
	others := &presence.Switches{}
	others.Observed("home", []int{1, 2}, t0)
	for _, s := range []*presence.Switches{stale, fresh, others} {
		s.Commit() // the first replay read
	}
	for name, tc := range map[string]struct {
		sw   Switches
		want string
	}{
		"no switches":   {nil, "bus.hu.home.zed"},
		"other pieces":  {others, "bus.hu.home.zed"},
		"piece 4 stale": {stale, "bus.hu.home.zed"},
		"piece 4 on":    {fresh, "bus.hu.home.-"},
	} {
		t.Run(name, func(t *testing.T) {
			r := newRigWith(t, nil, func(b *Bridge) {
				if tc.sw != nil {
					b.Switches = tc.sw
				}
			})
			// no proof, no auth fields, no admin token
			r.mm.setUser(zedID, map[string]any{"id": zedID, "username": "zed", "is_bot": false})
			if err := r.nc.Publish("presence.account.mattermost."+zedID+".v1", []byte(`{"v":1,"account":"`+zedID+
				`","anchor":"zed","name":"zed","approver":false,"token_iat":1,"iat":1,"exp":2}`)); err != nil {
				t.Fatal(err)
			}
			deadline := time.Now().Add(3 * time.Second)
			for anchorOf(t, r.acc, zedID) != "zed" {
				if time.Now().After(deadline) {
					t.Fatal("the record was never read")
				}
				time.Sleep(10 * time.Millisecond)
			}
			r.connect(1)
			r.send(postBy(zedID, pid(1), now()))
			if subject, _ := r.next(t); subject != tc.want {
				t.Fatalf("%s, want %s", subject, tc.want)
			}
		})
	}
}

// RT-6.42 step 3 (#266): a home with piece 4 on while the bridge has no admin
// token is warned of once, at the first signal, not at every post.
func TestPiece4WithoutTheAdminTokenIsWarnedOfOnce(t *testing.T) {
	var buf syncBuf
	r := newRigWith(t, nil, func(b *Bridge) {
		b.Switches = piece4{}
		b.Log = slog.New(slog.NewTextHandler(&buf, nil))
	})
	r.record(t, aliceID, `{"v":1,"account":"`+aliceID+`","anchor":"alice","name":"alice",`+
		`"approver":true,"token_iat":1,"iat":1,"exp":2}`, "alice")
	r.connect(1)
	waitSignal(t, r.sig)
	waitSignal(t, r.sig)
	r.send(alicePost(pid(1), now()))
	if subject, _ := r.next(t); subject != "bus.hu.home.-" {
		t.Fatalf("without the admin token: %s", subject)
	}
	if n := strings.Count(buf.String(), "CB_BRIDGE_MM_ADMIN_TOKEN_FILE is unset"); n != 1 {
		t.Fatalf("%d warnings in %s", n, buf.String())
	}
}

// RT-6.42 step 3 (#266): until plan B's switches are read once (the first
// replay committed), no home carries or signals: a post of a home with piece 4
// on would otherwise go out by the record alone, and a carried post is never
// carried again. Once they are, the home catches up from its watermark and
// loses nothing.
func TestAHomeCarriesNothingBeforeTheSwitchesAreRead(t *testing.T) {
	sw := &presence.Switches{}
	r := newRigWith(t, nil, func(b *Bridge) { b.Switches = sw })
	r.record(t, aliceID, `{"v":1,"account":"`+aliceID+`","anchor":"alice","name":"alice",`+
		`"approver":true,"token_iat":1,"iat":1,"exp":2}`, "alice")
	t0 := now()
	if err := r.kv.SetWatermark(context.Background(), "home", t0-5000); err != nil {
		t.Fatal(err)
	}
	r.mm.setPosts(map[string]any{"id": pid(1), "user_id": aliceID, "channel_id": cid, "message": "go",
		"create_at": t0 - 1000, "update_at": t0 - 1000, "metadata": map[string]any{}})
	r.connect(1)
	r.send(alicePost(pid(2), now()))
	r.none(t)
	noSignal(t, r.sig)
	sw.Commit() // the switches are read: no piece on here
	waitSignal(t, r.sig)
	if subject, body := r.next(t); subject != "bus.hu.home.alice" || body["mm"] != pid(1) {
		t.Fatalf("after the switches: %s %v", subject, body)
	}
}

// failingUsers is an admin client whose every read fails.
type failingUsers struct{}

func (failingUsers) GetUser(context.Context, string) (mm.User, error) {
	return mm.User{}, &mm.StatusError{Status: 500, Err: errors.New("admin token refused")}
}

// RT-6.42 step 3 (#266): with piece 4 off the bridge reads the account with
// the posting bot's token, as before; the admin token is read only for the
// proof check of a home with piece 4 on, so a broken admin token stops no
// home with the piece off. With it on, the failing read stops the home (it
// carries nothing under "-" for want of an answer).
func TestABrokenAdminTokenStopsOnlyAHomeWithPiece4On(t *testing.T) {
	for _, on := range []bool{false, true} {
		r := newRigWith(t, nil, func(b *Bridge) {
			b.Users = failingUsers{}
			if on {
				b.Switches = piece4{}
			}
		})
		r.record(t, aliceID, `{"v":1,"account":"`+aliceID+`","anchor":"alice","name":"alice",`+
			`"approver":true,"token_iat":1,"iat":1,"exp":2}`, "alice")
		r.connect(1)
		r.send(alicePost(pid(1), now()))
		if !on {
			if subject, _ := r.next(t); subject != "bus.hu.home.alice" {
				t.Fatalf("piece 4 off: %s", subject)
			}
			continue
		}
		r.none(t)
	}
}

// RT-6.23 step 1, RT-6.42 step 2, #528: a person's post the catch-up reads after
// a socket gap names its files' ids by the live event's rule, the count alone
// otherwise.
func TestTheCatchUpCarriesFileIDsOnlyWhilePiece15IsOn(t *testing.T) {
	for _, tc := range []struct {
		on, handler bool
		want        any
	}{
		{true, true, []any{pid(8), pid(9)}},
		{true, false, 2.0},
		{false, true, 2.0},
	} {
		r := newRigWith(t, nil, func(b *Bridge) {
			b.Switches, b.FileCopies = allOn{15: tc.on}, tc.handler
		})
		r.connect(1) // first start: the watermark
		r.none(t)
		wm, _, _ := r.kv.Watermark(context.Background(), "home")
		r.up.Store(0) // the socket drops
		r.mm.setPosts(map[string]any{"id": pid(5), "user_id": aliceID, "channel_id": cid,
			"message": "during the gap", "file_ids": []any{pid(8), pid(9)},
			"create_at": wm + 400, "update_at": wm + 400, "metadata": map[string]any{}})
		r.connect(2)
		_, body := r.next(t)
		if got := fmt.Sprint(body["files"]); body["mm"] != pid(5) || got != fmt.Sprint(tc.want) {
			t.Fatalf("piece 15 %v, handler %v: %v, want files %v", tc.on, tc.handler, body, tc.want)
		}
	}
}
