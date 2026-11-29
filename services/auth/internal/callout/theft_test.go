package callout

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"slices"
	"sync"
	"testing"
	"time"

	gojwt "github.com/golang-jwt/jwt/v5"
	"github.com/nats-io/nats.go"

	"github.com/dembaca/ai-agent-bus/services/auth/internal/notices"
	"github.com/dembaca/ai-agent-bus/services/auth/internal/theft"
)

// lateStore answers its first Add with err, having kept the record first
// when kept says so, and keeps every later one.
type lateStore struct {
	stubStore
	err  error
	kept bool
	n    int
}

func (s *lateStore) Add(ctx context.Context, anchor, kind, verdict, agent string, at time.Time) (string, error) {
	s.n++
	if s.n == 1 {
		if s.kept {
			_, _ = s.stubStore.Add(ctx, anchor, kind, verdict, agent, at)
		}
		return "", s.err
	}
	return s.stubStore.Add(ctx, anchor, kind, verdict, agent, at)
}

// RT-6.34, the delta review of #386: an Add that timed out (or lost its
// connection) on the way may have stored the record, so its claim stays and
// the next occasion writes no second one; only a store that says it kept
// nothing (notices.ErrNotKept: a wait for the cap that ran out, the server's
// refusal) gives the claim back, and the next occasion keeps it.
func TestATimedOutKeepIsNotWrittenTwice(t *testing.T) {
	now := time.Date(2026, 11, 29, 9, 0, 0, 0, time.UTC)
	for _, c := range []struct {
		name  string
		err   error
		kept  bool
		calls int
	}{
		{"a deadline after the write", context.DeadlineExceeded, true, 1},
		{"a NATS timeout after the write", fmt.Errorf("nats: %w", nats.ErrTimeout), true, 1},
		{"a lost connection on the way", nats.ErrConnectionClosed, true, 1},
		{"refused before the write", fmt.Errorf("%w: waiting to add: %w", notices.ErrNotKept, context.DeadlineExceeded), false, 2},
		{"refused by the server", fmt.Errorf("%w: nats: maximum bytes exceeded", notices.ErrNotKept), false, 2},
	} {
		st := &lateStore{err: c.err, kept: c.kept}
		s := &Service{cfg: Config{}.WithDefaults(), log: slog.New(slog.DiscardHandler)}
		s.SetWatcher(&stubWatch{host: theft.Same, session: theft.Copied})
		s.SetNoticeStore(st)
		w := s.watchTheft("UAHOST", "sess-1", "203.0.113.7:1")
		for i := range 3 {
			s.publishNotices(context.Background(), w, "bob", "agent-abc", "UAHOST", "sess-1", now.Add(time.Duration(i)*time.Minute))
		}
		if len(st.adds) != 1 || st.n != c.calls {
			t.Errorf("%s: %d records in %d Adds, want 1 in %d", c.name, len(st.adds), st.n, c.calls)
		}
	}
}

// RT-6.34, #154 step 3: the issue is watched under the host key (reported) and
// the token's Keycloak session (refused when it alternates), from the client's
// network.
type stubWatch struct {
	mu       sync.Mutex
	host     theft.Verdict
	session  theft.Verdict
	hostIDs  []string
	sessIDs  []string
	networks []string
}

func (s *stubWatch) HostKey(nkey, network string) theft.Verdict {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.hostIDs = append(s.hostIDs, nkey)
	s.networks = append(s.networks, network)
	return s.host
}

func (s *stubWatch) Session(sid, network string) theft.Verdict {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.sessIDs = append(s.sessIDs, sid)
	s.networks = append(s.networks, network)
	return s.session
}

func (s *stubWatch) seen() (host, session []string, networks []string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]string(nil), s.hostIDs...), append([]string(nil), s.sessIDs...),
		append([]string(nil), s.networks...)
}

func TestTheSourceAddressIsItsNetwork(t *testing.T) {
	for in, want := range map[string]string{
		"203.0.113.7:51234":    "203.0.113.0/24",
		"203.0.113.9":          "203.0.113.0/24", // one network, two addresses
		"[2001:db8::1]:443":    "2001:db8::/64",
		"[2001:db8::2]":        "2001:db8::/64",
		" 198.51.100.9:1234  ": "198.51.100.0/24",
		"nats.example":         "nats.example", // no address: its own network
		"":                     "",
	} {
		if got := source(in); got != want {
			t.Errorf("source(%q) = %q, want %q", in, got, want)
		}
	}
}

func TestBothTheHostKeyAndTheSessionAreWatched(t *testing.T) {
	w := &stubWatch{host: theft.Same, session: theft.Same}
	s := &Service{}
	s.SetWatcher(w)
	if res := s.watchTheft("UAHOST", "sess-1", "203.0.113.7:51234"); res.host != theft.Same || res.session != theft.Same {
		t.Fatalf("%+v", res)
	}
	hosts, sids, nets := w.seen()
	if len(hosts) != 1 || hosts[0] != "UAHOST" {
		t.Fatalf("host keys watched %v", hosts)
	}
	if len(sids) != 1 || sids[0] != "sess-1" {
		t.Fatalf("sessions watched %v", sids)
	}
	if nets[0] != "203.0.113.0/24" || nets[1] != "203.0.113.0/24" {
		t.Fatalf("networks %v", nets)
	}
	// A token without a session id: nothing to compare, no empty id.
	w = &stubWatch{}
	s.SetWatcher(w)
	s.watchTheft("UAHOST", "", "203.0.113.7:1")
	hosts, sids, _ = w.seen()
	if len(hosts) != 1 || len(sids) != 0 {
		t.Fatalf("watched hosts %v, sessions %v", hosts, sids)
	}
}

func TestACopiedSessionIsRefused(t *testing.T) {
	s := &Service{}
	s.SetWatcher(&stubWatch{host: theft.Moved, session: theft.Copied})
	if res := s.watchTheft("UAHOST", "sess-1", "203.0.113.7:1"); res.session != theft.Copied {
		t.Fatalf("a copied session: %+v, want the session copied", res)
	}
}

func TestAMoveDoesNotRefuse(t *testing.T) {
	s := &Service{}
	s.SetWatcher(&stubWatch{host: theft.Moved, session: theft.Moved})
	if res := s.watchTheft("UAHOST", "sess-1", "203.0.113.7:1"); res.session == theft.Copied {
		t.Fatalf("a network change: %+v, want no refusal", res)
	}
}

// A copied host key is reported, never refused: the owner rotates it, and a
// refusal would lock the owner out. A new session on that key is not refused
// either.
func TestACopiedHostKeyDoesNotRefuse(t *testing.T) {
	s := &Service{}
	s.SetWatcher(&stubWatch{host: theft.Copied, session: theft.Same})
	if res := s.watchTheft("UAHOST", "sess-1", "203.0.113.7:1"); res.host != theft.Copied || res.session == theft.Copied {
		t.Fatalf("a copied host key: %+v, want it reported only", res)
	}
}

func TestWithoutAWatcherNothingIsRefused(t *testing.T) {
	s := &Service{}
	if res := s.watchTheft("UAHOST", "sess-1", "203.0.113.7:1"); res.session == theft.Copied || res.host == theft.Copied {
		t.Fatalf("no watcher: %+v", res)
	}
}

type stubStore struct {
	mu   sync.Mutex
	adds []string // anchor|kind|verdict|agent
	at   []time.Time
}

func (s *stubStore) Add(_ context.Context, anchor, kind, verdict, agent string, at time.Time) (string, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.adds = append(s.adds, anchor+"|"+kind+"|"+verdict+"|"+agent)
	s.at = append(s.at, at)
	return "k3x9q2m4n5p6r7s8", nil
}

type failingNoticer struct{}

func (failingNoticer) Notice(context.Context, string, []byte) error { return errors.New("no stream") }

// slowStore keeps as stubStore does, a while after it was asked: concurrent
// callouts meet inside the write.
type slowStore struct{ stubStore }

func (s *slowStore) Add(ctx context.Context, anchor, kind, verdict, agent string, at time.Time) (string, error) {
	time.Sleep(20 * time.Millisecond)
	return s.stubStore.Add(ctx, anchor, kind, verdict, agent, at)
}

// flaky fails its first writes, then passes them on.
type flaky struct {
	mu    sync.Mutex
	fails int
}

func (f *flaky) fail() bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.fails--
	return f.fails >= 0
}

type flakyStore struct {
	flaky
	stubStore
}

func (s *flakyStore) Add(ctx context.Context, anchor, kind, verdict, agent string, at time.Time) (string, error) {
	if s.fail() {
		return "", fmt.Errorf("%w: making room: bucket unavailable", notices.ErrNotKept)
	}
	return s.stubStore.Add(ctx, anchor, kind, verdict, agent, at)
}

type flakyNoticer struct {
	flaky
	stubNoticer
}

func (n *flakyNoticer) Notice(ctx context.Context, subject string, body []byte) error {
	if n.fail() {
		return errors.New("no stream")
	}
	return n.stubNoticer.Notice(ctx, subject, body)
}

// RT-6.34, the review of #386: concurrent callouts of one copied session
// write one record and publish one notice: each mark is claimed before its
// write, not after it.
func TestConcurrentCalloutsKeepOneNotice(t *testing.T) {
	st := &slowStore{}
	n := &stubNoticer{}
	s := &Service{cfg: Config{}.WithDefaults(), log: slog.New(slog.DiscardHandler)}
	s.SetWatcher(&stubWatch{host: theft.Same, session: theft.Copied})
	s.SetNoticer(n)
	s.SetNoticeStore(st)
	now := time.Date(2026, 11, 29, 9, 0, 0, 0, time.UTC)
	w := s.watchTheft("UAHOST", "sess-1", "203.0.113.7:1")
	start := make(chan struct{})
	var wg sync.WaitGroup
	for range 16 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			<-start
			s.publishNotices(context.Background(), w, "bob", "agent-abc", "UAHOST", "sess-1", now)
		}()
	}
	close(start)
	wg.Wait()
	st.mu.Lock()
	kept := len(st.adds)
	st.mu.Unlock()
	n.mu.Lock()
	told := len(n.subjects)
	n.mu.Unlock()
	if kept != 1 || told != 1 {
		t.Fatalf("16 concurrent callouts kept %d records and published %d notices, want 1 and 1", kept, told)
	}
}

// RT-6.34, the review of #386: a write that failed is tried again at the next
// occasion, not 30 minutes later, and only that one: the record the bucket
// refused once is kept at the next retry without a second notice on
// PRESENCE, and a notice PRESENCE refused is published again without a
// second record.
func TestAFailedWriteIsTriedAgainAtTheNextOccasion(t *testing.T) {
	now := time.Date(2026, 11, 29, 9, 0, 0, 0, time.UTC)
	for _, c := range []struct {
		name        string
		storeFails  int
		noticeFails int
	}{{"the bucket", 1, 0}, {"PRESENCE", 0, 1}} {
		st := &flakyStore{flaky: flaky{fails: c.storeFails}}
		n := &flakyNoticer{flaky: flaky{fails: c.noticeFails}}
		s := &Service{cfg: Config{}.WithDefaults(), log: slog.New(slog.DiscardHandler)}
		s.SetWatcher(&stubWatch{host: theft.Same, session: theft.Copied})
		s.SetNoticer(n)
		s.SetNoticeStore(st)
		w := s.watchTheft("UAHOST", "sess-1", "203.0.113.7:1")
		for i := range 3 {
			s.publishNotices(context.Background(), w, "bob", "agent-abc", "UAHOST", "sess-1", now.Add(time.Duration(i)*time.Minute))
		}
		if len(st.adds) != 1 || len(n.subjects) != 1 {
			t.Errorf("%s failed once: %d records and %d notices after three retries, want 1 and 1",
				c.name, len(st.adds), len(n.subjects))
		}
	}
}

// RT-6.34, issue #373: each notice is kept for the console too, under the
// owner's anchor in its plain form, both verdicts, with the same cooldown; a
// failed publish on PRESENCE still keeps it.
func TestANoticeIsKeptForTheConsole(t *testing.T) {
	st := &stubStore{}
	s := &Service{cfg: Config{}.WithDefaults(), log: slog.New(slog.DiscardHandler)}
	s.SetWatcher(&stubWatch{host: theft.Moved, session: theft.Copied})
	s.SetNoticer(failingNoticer{})
	s.SetNoticeStore(st)
	now := time.Date(2026, 11, 29, 9, 0, 0, 0, time.UTC)
	w := s.watchTheft("UAHOST", "sess-1", "203.0.113.7:51234")
	s.publishNotices(context.Background(), w, "bob.example", "agent-abc", "UAHOST", "sess-1", now)
	if want := []string{"bob.example|host_key|moved|agent-abc", "bob.example|session|copied|agent-abc"}; !slices.Equal(st.adds, want) {
		t.Fatalf("kept %v, want %v", st.adds, want)
	}
	// a retry within the cooldown keeps nothing new
	s.publishNotices(context.Background(), w, "bob.example", "agent-abc", "UAHOST", "sess-1", now.Add(time.Minute))
	if len(st.adds) != 2 {
		t.Fatalf("a retry kept %v", st.adds)
	}
}

type stubNoticer struct {
	mu       sync.Mutex
	subjects []string
	bodies   [][]byte
}

func (n *stubNoticer) Notice(_ context.Context, subject string, body []byte) error {
	n.mu.Lock()
	defer n.mu.Unlock()
	n.subjects = append(n.subjects, subject)
	n.bodies = append(n.bodies, body)
	return nil
}

// RT-6.34, #154 step 3: a move and a copy are published for the owner on a
// subject only the login service may publish, with no token and no address
// beyond the prefix; a same verdict publishes nothing.
func TestANoticeGoesToTheOwner(t *testing.T) {
	n := &stubNoticer{}
	s := &Service{cfg: Config{}.WithDefaults()}
	s.SetWatcher(&stubWatch{host: theft.Moved, session: theft.Copied})
	s.SetNoticer(n)
	now := time.Date(2026, 11, 26, 9, 0, 0, 0, time.UTC)
	w := s.watchTheft("UAHOST", "sess-1", "203.0.113.7:51234")
	s.publishNotices(context.Background(), w, "bob.example", "agent-abc", "UAHOST", "sess-1", now)

	if len(n.subjects) != 2 {
		t.Fatalf("published %d notices, want 2 (the host key's move, the session's copy)", len(n.subjects))
	}
	if n.subjects[0] != "presence.notice.bob~example.moved.v1" || n.subjects[1] != "presence.notice.bob~example.copied.v1" {
		t.Fatalf("subjects %v", n.subjects)
	}
	var host, session Notice
	if err := json.Unmarshal(n.bodies[0], &host); err != nil {
		t.Fatalf("%v", err)
	}
	if err := json.Unmarshal(n.bodies[1], &session); err != nil {
		t.Fatalf("%v", err)
	}
	if host.Kind != "host_key" || host.Verdict != "moved" || host.SID != "UAHOST" {
		t.Fatalf("host key notice %+v", host)
	}
	if session.Kind != "session" || session.Verdict != "copied" || session.SID != "sess-1" ||
		session.Network != "203.0.113.0/24" || session.Agent != "agent-abc" {
		t.Fatalf("session notice %+v", session)
	}
	if session.V != 1 || session.Exp <= session.Iat || session.Exp-session.Iat != int64(NoticeLifetime/time.Second) {
		t.Fatalf("session notice lifetime %+v", session)
	}

	// A same verdict publishes nothing.
	n2 := &stubNoticer{}
	s.SetNoticer(n2)
	s.SetWatcher(&stubWatch{host: theft.Same, session: theft.Same})
	w = s.watchTheft("UAHOST", "sess-1", "203.0.113.7:1")
	s.publishNotices(context.Background(), w, "bob", "agent-abc", "UAHOST", "sess-1", now)
	if len(n2.subjects) != 0 {
		t.Fatalf("a same verdict published %v", n2.subjects)
	}
}

// RT-6.34, #154 step 3: an issue that fails before the token checks never
// reaches the guard — the watcher sees a good issue and nothing of a bad one,
// and the callout's own wiring is what is exercised.
func TestAnUnauthenticatedIssueNeverTouchesTheWatcher(t *testing.T) {
	l := newLab(t)
	w := &stubWatch{}
	l.svc.SetWatcher(w)
	// A token the realm will not accept (another audience): the issue is refused
	// before the watch, so a refused request cannot be counted as a network use.
	bad := l.realm.Token("alice", func(c gojwt.MapClaims) { c["aud"] = "not-this-client" })
	if _, err := l.connectAt(l.url, "alice", bad, Hello{Home: "home"}, nil, 0); err == nil {
		t.Fatal("a token with another audience connected")
	}
	if hosts, sids, _ := w.seen(); len(hosts) != 0 || len(sids) != 0 {
		t.Fatalf("the guard saw a refused issue: %v %v", hosts, sids)
	}
	withSID := l.realm.Token("alice", func(c gojwt.MapClaims) { c["sid"] = "sess-lab" })
	if _, err := l.connect("alice", withSID, Hello{Home: "home"}, nil); err != nil {
		t.Fatalf("the good issue: %v", err)
	}
	hosts, sids, _ := w.seen()
	if len(hosts) == 0 {
		t.Fatal("the guard saw no host key of a good issue")
	}
	if len(sids) != 1 || sids[0] != "sess-lab" {
		t.Fatalf("the sessions the guard saw: %v, want sess-lab", sids)
	}
}

// RT-6.34: a refused session's retries publish nothing new within the block.
func TestARetryDoesNotTellAgain(t *testing.T) {
	n := &stubNoticer{}
	s := &Service{cfg: Config{}.WithDefaults()}
	s.SetWatcher(&stubWatch{host: theft.Same, session: theft.Copied})
	s.SetNoticer(n)
	now := time.Date(2026, 11, 26, 9, 0, 0, 0, time.UTC)
	for i := 0; i < 5; i++ {
		w := s.watchTheft("UAHOST", "sess-1", "203.0.113.7:1")
		s.publishNotices(context.Background(), w, "bob", "agent-abc", "UAHOST", "sess-1", now.Add(time.Duration(i)*time.Minute))
	}
	if len(n.subjects) != 1 {
		t.Fatalf("five retries published %d notices, want 1", len(n.subjects))
	}
	// After the cooldown a new copy tells again.
	w := s.watchTheft("UAHOST", "sess-1", "203.0.113.7:1")
	s.publishNotices(context.Background(), w, "bob", "agent-abc", "UAHOST", "sess-1", now.Add(NoticeCooldown))
	if len(n.subjects) != 2 {
		t.Fatalf("after the cooldown: %d notices, want 2", len(n.subjects))
	}
}
