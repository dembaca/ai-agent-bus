package notices

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
)

// The notices bucket and the owner's "Seen" (RT-6.34, the ADR-015 addition of
// 2026-11-29): the login service is the only writer; a copied notice stays
// open until its owner confirms it or 30 days pass, a moved one lives a day;
// a confirmation names the sender's own anchor by its subject, and anything
// else is refused, logged and counted, never answered.

const login = "uabcdefghijklmnopqrstuvwxyz234567abcdefghijklmnopqrstuvw" // 56: u and 55 base32

type syncBuffer struct {
	mu sync.Mutex
	b  bytes.Buffer
}

func (s *syncBuffer) Write(p []byte) (int, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.b.Write(p)
}

func (s *syncBuffer) String() string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.b.String()
}

func ctx5(t *testing.T) context.Context {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	t.Cleanup(cancel)
	return ctx
}

func jsServer(t *testing.T) (*nats.Conn, jetstream.JetStream) {
	t.Helper()
	srv, err := server.NewServer(&server.Options{Host: "127.0.0.1", Port: -1, JetStream: true,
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
	return nc, js
}

func open(t *testing.T) (*Store, *nats.Conn, jetstream.JetStream, *syncBuffer) {
	t.Helper()
	nc, js := jsServer(t)
	logs := &syncBuffer{}
	s, err := Open(ctx5(t), js, slog.New(slog.NewTextHandler(logs, nil)))
	if err != nil {
		t.Fatal(err)
	}
	return s, nc, js, logs
}

func record(t *testing.T, s *Store, anchor, key string) (Record, uint64, bool) {
	t.Helper()
	e, err := s.kv.Get(ctx5(t), AnchorKey(anchor)+"."+key)
	if errors.Is(err, jetstream.ErrKeyNotFound) {
		return Record{}, 0, false
	}
	if err != nil {
		t.Fatal(err)
	}
	var r Record
	if err := json.Unmarshal(e.Value(), &r); err != nil {
		t.Fatal(err)
	}
	return r, e.Revision(), true
}

// RT-6.34: the bucket is made safe and found again; one made otherwise is refused.
func TestTheBucketIsSafe(t *testing.T) {
	_, _, js, _ := open(t)
	if _, err := Open(ctx5(t), js, nil); err != nil {
		t.Fatalf("opened again: %v", err)
	}
	st, _ := js.Stream(ctx5(t), Stream)
	c := st.CachedInfo().Config
	if c.Storage != jetstream.FileStorage || c.MaxAge != CopiedLife || c.MaxMsgsPerSubject != 1 ||
		c.MaxBytes != MaxBytes || c.MaxMsgSize != MaxValue || c.RePublish != nil {
		t.Fatalf("bucket %+v", c)
	}

	_, js2 := jsServer(t)
	unsafe := Config()
	unsafe.Storage, unsafe.TTL = jetstream.MemoryStorage, 0
	if _, err := js2.CreateKeyValue(ctx5(t), unsafe); err != nil {
		t.Fatal(err)
	}
	if _, err := Open(ctx5(t), js2, nil); !errors.Is(err, ErrUnsafeBucket) {
		t.Fatalf("an unsafe bucket opened: %v", err)
	}

	// A shorter age loses open copied notices before their 30 days: the start
	// stops, saying why.
	_, js3 := jsServer(t)
	short := Config()
	short.TTL = time.Hour
	if _, err := js3.CreateKeyValue(ctx5(t), short); err != nil {
		t.Fatal(err)
	}
	if _, err := Open(ctx5(t), js3, nil); !errors.Is(err, ErrUnsafeBucket) || !strings.Contains(err.Error(), "max_age is not 720h0m0s") {
		t.Fatalf("a bucket of an hour's age opened: %v", err)
	}

	// What the service relies on, each alone: the age of 30 days exactly,
	// discard new (a full bucket refuses the new record, never drops an open
	// one) and direct get (the service's one read right on the records).
	good := st.CachedInfo()
	if err := checkBucket(good); err != nil {
		t.Fatalf("the bucket made here: %v", err)
	}
	for want, edit := range map[string]func(*jetstream.StreamConfig){
		"max_age is not":      func(c *jetstream.StreamConfig) { c.MaxAge = 2 * CopiedLife },
		"discard is not new":  func(c *jetstream.StreamConfig) { c.Discard = jetstream.DiscardOld },
		"allow_direct is off": func(c *jetstream.StreamConfig) { c.AllowDirect = false },
	} {
		info := *good
		edit(&info.Config)
		if err := checkBucket(&info); !errors.Is(err, ErrUnsafeBucket) || !strings.Contains(err.Error(), want) {
			t.Errorf("%s: %v", want, err)
		}
	}
}

// RT-6.34, the review of #386: at the cap the open moved reports go before
// any open copied notice, so a thief who keeps logging in from fresh networks
// cannot push the copy out with moves that lapse a day later.
func TestMovedReportsNeverPushOutACopiedNotice(t *testing.T) {
	s, _, _, logs := open(t)
	at := time.Unix(1764061800, 0)
	copiedKey, err := s.Add(ctx5(t), "ann", "host_key", "copied", "agent-a", at)
	if err != nil {
		t.Fatal(err)
	}
	seen, err := s.Add(ctx5(t), "ann", "session", "copied", "agent-a", at.Add(time.Second))
	if err != nil {
		t.Fatal(err)
	}
	if err := s.Confirm(ctx5(t), "ann", login, seen, at.Add(2*time.Second)); err != nil {
		t.Fatal(err)
	}
	var moves []string
	for i := range PerAnchor + 20 {
		k, err := s.Add(ctx5(t), "ann", "session", "moved", "agent-a", at.Add(time.Duration(i+1)*time.Minute))
		if err != nil {
			t.Fatal(err)
		}
		moves = append(moves, k)
	}
	if r, _, ok := record(t, s, "ann", copiedKey); !ok || r.State != StateOpen {
		t.Fatalf("the open copied notice went under a flood of moves: %+v %v", r, ok)
	}
	if _, _, ok := record(t, s, "ann", seen); ok {
		t.Fatal("the confirmed record outlived open ones")
	}
	kept := 0
	for i, k := range moves {
		if _, _, ok := record(t, s, "ann", k); ok {
			kept++
		} else if i >= len(moves)-(PerAnchor-1) {
			t.Fatalf("a newer move (%d) went before an older one", i)
		}
	}
	if kept != PerAnchor-1 {
		t.Fatalf("%d moves kept, want %d beside the copy", kept, PerAnchor-1)
	}
	if strings.Contains(logs.String(), "copied=true") {
		t.Fatalf("a copied notice was dropped: %s", logs.String())
	}
}

// RT-6.34, the review of #386: an Add waiting for another Add of this process
// (the cap's lock) gives up with its context.
func TestAnAddWaitingForTheCapGivesUpWithItsContext(t *testing.T) {
	s, _, _, _ := open(t)
	s.add <- struct{}{} // another Add holds the cap
	ctx, cancel := context.WithTimeout(context.Background(), 50*time.Millisecond)
	defer cancel()
	// nothing was written: the caller may try again (ErrNotKept)
	if _, err := s.Add(ctx, "ann", "session", "copied", "", time.Now()); !errors.Is(err, context.DeadlineExceeded) ||
		!errors.Is(err, ErrNotKept) {
		t.Fatalf("a waiting Add: %v", err)
	}
	<-s.add
	if _, err := s.Add(ctx5(t), "ann", "session", "copied", "", time.Now()); err != nil {
		t.Fatalf("once free: %v", err)
	}
}

// RT-6.34: a copied notice is kept open for 30 days, a moved one for a day,
// under the owner's anchor, with no session id, host key or network.
func TestANoticeIsKeptOpenForItsLife(t *testing.T) {
	s, _, _, _ := open(t)
	at := time.Unix(1764061800, 0)
	ck, err := s.Add(ctx5(t), "ann.k", "session", "copied", "agent-b", at)
	if err != nil {
		t.Fatal(err)
	}
	mk, err := s.Add(ctx5(t), "ann.k", "host_key", "moved", "", at)
	if err != nil {
		t.Fatal(err)
	}
	if !keyRE.MatchString(ck) || !keyRE.MatchString(mk) || ck == mk {
		t.Fatalf("keys %q %q", ck, mk)
	}
	c, _, ok := record(t, s, "ann.k", ck)
	if !ok || c.State != StateOpen || c.Verdict != "copied" || c.Kind != "session" || c.Agent != "agent-b" ||
		c.Iat != at.Unix() || c.Exp != at.Add(30*24*time.Hour).Unix() || c.Key != ck {
		t.Fatalf("copied %+v", c)
	}
	m, _, ok := record(t, s, "ann.k", mk)
	if !ok || m.State != StateOpen || m.Exp != at.Add(24*time.Hour).Unix() {
		t.Fatalf("moved %+v", m)
	}
	for _, bad := range [][4]string{{"Ann", "session", "copied", ""}, {"-", "session", "copied", ""},
		{"ann", "token", "copied", ""}, {"ann", "session", "stolen", ""}, {"ann", "session", "copied", "a.b"}} {
		if _, err := s.Add(ctx5(t), bad[0], bad[1], bad[2], bad[3], at); !errors.Is(err, ErrInvalid) || !errors.Is(err, ErrNotKept) {
			t.Errorf("Add%v: %v", bad, err)
		}
	}
}

// RT-6.34: an owner keeps at most 64 records; the oldest confirmed goes
// first, then the oldest open one; another owner's records are not touched.
func TestAnOwnerKeepsAtMost64Notices(t *testing.T) {
	s, _, _, logs := open(t)
	at := time.Unix(1764061800, 0)
	bob, err := s.Add(ctx5(t), "bob", "session", "copied", "", at)
	if err != nil {
		t.Fatal(err)
	}
	var keys []string
	for i := range PerAnchor {
		k, err := s.Add(ctx5(t), "ann", "session", "copied", "", at.Add(time.Duration(i)*time.Second))
		if err != nil {
			t.Fatal(err)
		}
		keys = append(keys, k)
	}
	if err := s.Confirm(ctx5(t), "ann", login, keys[10], at.Add(time.Hour)); err != nil {
		t.Fatal(err)
	}
	// the 65th: the confirmed one goes, every open one stays
	if _, err := s.Add(ctx5(t), "ann", "session", "copied", "", at.Add(time.Hour)); err != nil {
		t.Fatal(err)
	}
	if _, _, ok := record(t, s, "ann", keys[10]); ok {
		t.Fatal("the confirmed record stayed at the cap")
	}
	if _, _, ok := record(t, s, "ann", keys[0]); !ok {
		t.Fatal("an open record went while a confirmed one was there")
	}
	// the 66th: now the oldest open one goes
	if _, err := s.Add(ctx5(t), "ann", "session", "copied", "", at.Add(2*time.Hour)); err != nil {
		t.Fatal(err)
	}
	if _, _, ok := record(t, s, "ann", keys[0]); ok {
		t.Fatal("the oldest open record stayed above the cap")
	}
	if _, _, ok := record(t, s, "ann", keys[1]); !ok {
		t.Fatal("more than the oldest went")
	}
	lister, err := s.kv.ListKeysFiltered(ctx5(t), AnchorKey("ann")+".*")
	if err != nil {
		t.Fatal(err)
	}
	n := 0
	for range lister.Keys() {
		n++
	}
	if n != PerAnchor {
		t.Fatalf("%d records of the owner, want %d", n, PerAnchor)
	}
	if _, _, ok := record(t, s, "bob", bob); !ok {
		t.Fatal("another owner's record went")
	}
	if !strings.Contains(logs.String(), "notice dropped at the cap") {
		t.Fatalf("no log of the drop: %s", logs.String())
	}
}

// RT-6.34: a confirmation of another owner's key is unknown under the
// sender's anchor; an unknown, malformed, past or already confirmed one
// writes nothing.
func TestAConfirmationOfAnotherOwnersKeyIsUnknown(t *testing.T) {
	s, _, _, _ := open(t)
	at := time.Unix(1764061800, 0)
	bob, _ := s.Add(ctx5(t), "bob", "session", "copied", "", at)
	if err := s.Confirm(ctx5(t), "ann", login, bob, at); !errors.Is(err, ErrUnknown) {
		t.Fatalf("ann confirmed bob's notice: %v", err)
	}
	if r, _, _ := record(t, s, "bob", bob); r.State != StateOpen {
		t.Fatalf("bob's record %+v", r)
	}
	if err := s.Confirm(ctx5(t), "ann", login, "zzzzzzzzzzzzzzzz", at); !errors.Is(err, ErrUnknown) {
		t.Fatalf("an unknown key: %v", err)
	}
	for _, bad := range [][3]string{{"-", login, bob}, {"bob.x", login, bob}, {"bob", "u" + login[1:20], bob},
		{"bob", login, "SHORT"}, {"bob", login, bob + "x"}} {
		if err := s.Confirm(ctx5(t), bad[0], bad[1], bad[2], at); !errors.Is(err, ErrInvalid) {
			t.Errorf("Confirm%v: %v", bad, err)
		}
	}
	moved, _ := s.Add(ctx5(t), "bob", "session", "moved", "", at)
	if err := s.Confirm(ctx5(t), "bob", login, moved, at.Add(25*time.Hour)); !errors.Is(err, ErrExpired) {
		t.Fatalf("a moved notice past its day: %v", err)
	}
	if err := s.Confirm(ctx5(t), "bob", login, bob, at.Add(time.Minute)); err != nil {
		t.Fatal(err)
	}
	r, rev, _ := record(t, s, "bob", bob)
	if r.State != StateConfirmed || r.ConfirmedBy != login || r.ConfirmedAt != at.Add(time.Minute).Unix() {
		t.Fatalf("confirmed %+v", r)
	}
	if err := s.Confirm(ctx5(t), "bob", login, bob, at.Add(2*time.Minute)); !errors.Is(err, ErrConfirmed) {
		t.Fatalf("confirmed twice: %v", err)
	}
	if _, rev2, _ := record(t, s, "bob", bob); rev2 != rev {
		t.Fatalf("a second confirmation wrote: revision %d, then %d", rev, rev2)
	}
}

// RT-6.34: an unconfirmed copied notice survives the old 24 h + 24 h of the
// console: it stays open, and confirmable, until its 30 days.
func TestAnUnconfirmedNoticeSurvivesTheOldExpiry(t *testing.T) {
	s, _, _, _ := open(t)
	at := time.Unix(1764061800, 0)
	k, _ := s.Add(ctx5(t), "ann", "session", "copied", "", at)
	r, _, ok := record(t, s, "ann", k)
	if !ok || r.State != StateOpen || r.Exp <= at.Add(49*time.Hour).Unix() {
		t.Fatalf("record %+v", r)
	}
	if err := s.Confirm(ctx5(t), "ann", login, k, at.Add(29*24*time.Hour)); err != nil {
		t.Fatalf("confirmed after 29 days: %v", err)
	}
}

// RT-6.34: the handler takes a confirmation from the subject's anchor alone,
// refuses everything else (logged and counted), and answers nothing.
func TestTheHandlerRefusesAndNeverAnswers(t *testing.T) {
	s, nc, _, logs := open(t)
	at := time.Now()
	s.Now = func() time.Time { return at }
	k, _ := s.Add(ctx5(t), "ann.k", "session", "copied", "", at)
	bob, _ := s.Add(ctx5(t), "bob", "session", "copied", "", at)
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	if err := s.Serve(ctx, nc); err != nil {
		t.Fatal(err)
	}
	body := func(key string) []byte { return []byte(`{"v":1,"key":"` + key + `"}`) }
	refusals := []struct {
		subject string
		data    []byte
	}{
		{ConfirmSubject("ann~k", login), body(bob)},                                 // another owner's key
		{ConfirmSubject("ann~k", login), body("zzzzzzzzzzzzzzzz")},                  // unknown
		{ConfirmSubject("ann~k", login), []byte(`{"v":1,"key":"` + k + `","x":1}`)}, // a field more
		{ConfirmSubject("ann~k", login), []byte(`{"v":2,"key":"` + k + `"}`)},
		{ConfirmSubject("ann~k", login), []byte(`not json`)},
		{ConfirmSubject("ann~k", login), append(body(k), []byte(strings.Repeat(" ", MaxRequest))...)},
		{ConfirmSubject("-", login), body(k)},
		{ConfirmSubject("ann~k", "notalogin"), body(k)},
	}
	for _, r := range refusals {
		// a request: had the service answered, the reply would come
		if _, err := nc.Request(r.subject, r.data, 200*time.Millisecond); !errors.Is(err, nats.ErrTimeout) &&
			!errors.Is(err, nats.ErrNoResponders) {
			t.Fatalf("%s %s: answered (%v)", r.subject, r.data, err)
		}
	}
	waitFor(t, func() bool { return s.Refused() == int64(len(refusals)) }, "every refusal counted")
	if rec, _, _ := record(t, s, "ann.k", k); rec.State != StateOpen {
		t.Fatalf("a refused confirmation wrote: %+v", rec)
	}
	if rec, _, _ := record(t, s, "bob", bob); rec.State != StateOpen {
		t.Fatalf("bob's record changed: %+v", rec)
	}
	if err := nc.Publish(ConfirmSubject("ann~k", login), body(k)); err != nil {
		t.Fatal(err)
	}
	waitFor(t, func() bool { r, _, _ := record(t, s, "ann.k", k); return r.State == StateConfirmed }, "the own confirmation kept")
	if got := strings.Count(logs.String(), "confirmation refused"); got != len(refusals) {
		t.Fatalf("%d refusals logged, want %d", got, len(refusals))
	}
}

// RT-6.34: one owner's confirmations are rate-limited; the rest are refused.
func TestConfirmationsAreRateLimited(t *testing.T) {
	s, nc, _, _ := open(t)
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	if err := s.Serve(ctx, nc); err != nil {
		t.Fatal(err)
	}
	for range ConfirmBurst + 5 {
		if err := nc.Publish(ConfirmSubject("ann", login), []byte(`{"v":1,"key":"zzzzzzzzzzzzzzzz"}`)); err != nil {
			t.Fatal(err)
		}
	}
	waitFor(t, func() bool { return s.Refused() == int64(ConfirmBurst+5) }, "all refused")
	s.lmu.Lock()
	o := s.owners["ann"]
	s.lmu.Unlock()
	if o == nil || o.rate.TokensAt(s.Now()) >= 1 {
		t.Fatal("the owner's rate was not spent")
	}
}

// RT-6.34, the review of #386: a flood over one owner's rate is counted in
// full but logged once per owner in RateLogEvery, the next line saying how
// many went unlogged; another owner's refusals are logged on their own.
func TestRateRefusalsAreLoggedOncePerInterval(t *testing.T) {
	s, nc, _, logs := open(t)
	var mu sync.Mutex
	at := time.Now()
	s.Now = func() time.Time { mu.Lock(); defer mu.Unlock(); return at }
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	if err := s.Serve(ctx, nc); err != nil {
		t.Fatal(err)
	}
	send := func(tok string, n int) {
		t.Helper()
		for range n {
			if err := nc.Publish(ConfirmSubject(tok, login), []byte(`{"v":1,"key":"zzzzzzzzzzzzzzzz"}`)); err != nil {
				t.Fatal(err)
			}
		}
	}
	rateLines := func() int { return strings.Count(logs.String(), "reason=rate") }
	const flood = 200
	send("ann", ConfirmBurst+flood)
	waitFor(t, func() bool { return s.Refused() == int64(ConfirmBurst+flood) }, "the flood counted")
	if got := rateLines(); got != 1 {
		t.Fatalf("%d lines for a flood of %d over the rate, want 1", got, flood)
	}
	send("bob", ConfirmBurst+1)
	waitFor(t, func() bool { return s.Refused() == int64(2*ConfirmBurst+flood+1) }, "bob's counted")
	if got := rateLines(); got != 2 {
		t.Fatalf("%d rate lines after another owner's, want 2", got)
	}
	mu.Lock()
	at = at.Add(RateLogEvery)
	mu.Unlock()
	send("ann", ConfirmBurst+1)
	waitFor(t, func() bool { return s.Refused() == int64(3*ConfirmBurst+flood+2) }, "the next interval counted")
	if got := rateLines(); got != 3 || !strings.Contains(logs.String(), "unlogged="+strconv.Itoa(flood-1)) {
		t.Fatalf("%d rate lines, want 3 with unlogged=%d: %s", got, flood-1, logs.String())
	}
}

func waitFor(t *testing.T, ok func() bool, what string) {
	t.Helper()
	deadline := time.Now().Add(3 * time.Second)
	for !ok() {
		if time.Now().After(deadline) {
			t.Fatalf("timed out: %s", what)
		}
		time.Sleep(20 * time.Millisecond)
	}
}
