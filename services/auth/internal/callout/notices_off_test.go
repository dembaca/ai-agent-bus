package callout

import (
	"context"
	"errors"
	"log/slog"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/dembaca/choirbus/services/auth/internal/consumers"
	"github.com/dembaca/choirbus/services/auth/internal/notices"
	"github.com/dembaca/choirbus/services/auth/internal/theft"
)

// RT-6.35 step 6, the ADR-015 addition of 2026-11-29 (#373): a NATS server
// whose login-service JetStream user lacks the theft notices' rights (a server
// not updated yet, a rollout in the wrong order) does not stop the login
// service. Agents and persons log in, the console's store is off with one
// throttled line, and once a reload grants the rights the store comes up
// without a restart and an owner's "Seen" is taken.

// jsold connects as the lab's JetStream user without the notices' rights.
func (l *lab) jsold() *nats.Conn { return l.jsUser("jsold") }

// jsUser connects as one of the lab's JetStream users.
func (l *lab) jsUser(name string) *nats.Conn {
	l.t.Helper()
	nc, err := nats.Connect(l.url, nats.UserInfo(name, "pwd"),
		nats.ErrorHandler(func(*nats.Conn, *nats.Subscription, error) {})) // the refused requests, expected here
	if err != nil {
		l.t.Fatal(err)
	}
	l.t.Cleanup(nc.Close)
	return nc
}

func TestTheLoginServiceStartsWithoutTheNoticesRights(t *testing.T) {
	l := newLabCfg(t, nil, 2800*time.Millisecond, func(c *Config) {
		c.Console = Console{ClientID: consoleClient, OperatorGroup: operators}.withDefaults()
	})
	c := &cl{lab: l}
	c.nc = l.jsold()
	var err error
	if c.js, err = c.nc.JetStream(); err != nil {
		t.Fatal(err)
	}
	if c.mgr, err = consumers.New(c.nc, consumers.Config{Bus: "bus", Presence: "presence", Log: slogTo(l.logs)}); err != nil {
		t.Fatal(err)
	}
	if err := c.mgr.EnsureStreams(ctx5(t)); err != nil {
		t.Fatal(err)
	}
	js, err := jetstream.New(c.nc)
	if err != nil {
		t.Fatal(err)
	}
	// As the app wires it: the persons' notices consumers off until the store is up.
	starts := &syncBuffer{}
	c.mgr.SetNoticesOpen(false)
	ctx, cancel := context.WithCancel(context.Background())
	keeper, err := notices.Starter{JS: js, NC: l.jsold(),
		Log: slog.New(slog.NewJSONHandler(starts, &slog.HandlerOptions{Level: slog.LevelDebug})),
		Up:  func() { c.mgr.SetNoticesOpen(true) }, Try: 300 * time.Millisecond, Wait: 100 * time.Millisecond}.Start(ctx)
	if err != nil {
		cancel()
		t.Fatalf("the start refused without the notices' rights: %v", err)
	}
	t.Cleanup(func() { cancel(); <-keeper.Done() })
	if keeper.Store() != nil {
		t.Fatal("a store without the notices' rights")
	}
	l.svc.SetNoticeStore(keeper)
	l.svc.SetConsumers(c.mgr)
	c.personPath()

	// An agent logs in.
	a, err := c.login("alice", newHost(), Hello{Home: "home"})
	if err != nil {
		t.Fatalf("an agent's login: %v", err)
	}
	if len(c.consumersOf(a)) == 0 {
		t.Fatal("the agent has no consumers")
	}
	// A person logs in, with their presence and stats consumers and none on
	// the notices bucket, which is not there.
	k1 := newHost()
	if _, err := c.operator(c.consoleToken("ann", nil), k1); err != nil {
		t.Fatalf("a person's login: %v", err)
	}
	pres, stats := consumers.PersonConsumerNames("person-ann~k", loginToken(k1))
	if c.info(consumers.PresenceStream, pres) == nil || c.info(consumers.StatsStream, stats) == nil {
		t.Fatal("the person's presence or stats consumer is missing")
	}
	_, admin := l.admin()
	if _, err := admin.ConsumerInfo(notices.Stream, consumers.PersonNoticesName("person-ann~k", loginToken(k1))); err == nil {
		t.Fatal("a notices consumer while the store is off")
	}
	// One line that the console's notices are off, however often it tries.
	waitFor(t, "three more tries", func() bool { return strings.Count(starts.String(), "tried again") >= 3 })
	if n := strings.Count(starts.String(), "theft notices for the console are off"); n != 1 {
		t.Fatalf("%d lines that the notices are off, want 1: %s", n, starts.String())
	}
	if !strings.Contains(starts.String(), "lacks its rights on KV_BUS_NOTICES") {
		t.Fatalf("the line does not name the likely cause: %s", starts.String())
	}

	// The rights granted by a reload: the store comes up, no restart.
	l.grantNotices()
	select {
	case <-keeper.Done():
	case <-time.After(5 * time.Second):
		t.Fatalf("the store did not come up: %s", starts.String())
	}
	if keeper.Store() == nil || !strings.Contains(starts.String(), "theft notices for the console are on") {
		t.Fatalf("the store is not up: %s", starts.String())
	}
	// The next login gets its notices consumer, and its owner's "Seen" is taken.
	k2 := newHost()
	a2, err := c.operator(c.consoleToken("ann", nil), k2)
	if err != nil {
		t.Fatalf("a person's login after the reload: %v", err)
	}
	got := c.listen(a2, "deliver.person."+loginToken(k2)+".notices")
	key, err := keeper.Add(ctx5(t), "ann.k", "session", "copied", "agent-x", time.Now())
	if err != nil {
		t.Fatalf("a notice kept after the reload: %v", err)
	}
	noticeState(t, got, key, notices.StateOpen)
	if err := a2.nc.Publish(notices.ConfirmSubject("ann~k", loginToken(k2)), []byte(`{"v":1,"key":"`+key+`"}`)); err != nil {
		t.Fatal(err)
	}
	noticeState(t, got, key, notices.StateConfirmed)
	if keeper.Store().Refused() != 0 {
		t.Fatalf("%d confirmations refused", keeper.Store().Refused())
	}
}

// RT-6.35 step 6 (#398): with the bucket's rights but without the subscribe
// right on notice.confirm.*.*, the server refuses the confirmations'
// subscription only after the subscribe call returned, and no owner's "Seen"
// would be taken. The store stays off as without the bucket's rights, with one
// throttled line that names the subscription, and once a reload grants the
// right it comes up without a restart and takes a "Seen".
func TestARefusedConfirmSubscribeKeepsTheStoreOff(t *testing.T) {
	l := newLabCfg(t, nil, 2800*time.Millisecond, nil)
	nc := l.jsUser("jsnosub")
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	logs := &syncBuffer{}
	var up atomic.Bool
	ctx, cancel := context.WithCancel(context.Background())
	keeper, err := notices.Starter{JS: js, NC: nc,
		Log: slog.New(slog.NewJSONHandler(logs, &slog.HandlerOptions{Level: slog.LevelDebug})),
		Up:  func() { up.Store(true) }, Try: 300 * time.Millisecond, Wait: 100 * time.Millisecond}.Start(ctx)
	if err != nil {
		cancel()
		t.Fatalf("the start refused without the confirmations' subscribe right: %v", err)
	}
	t.Cleanup(func() { cancel(); <-keeper.Done() })
	if keeper.Store() != nil || up.Load() {
		t.Fatal("the store is on without the confirmations' subscription")
	}
	waitFor(t, "three more tries", func() bool { return strings.Count(logs.String(), "tried again") >= 3 })
	if keeper.Store() != nil || up.Load() {
		t.Fatal("a later try took the store without the confirmations' subscription")
	}
	if n := strings.Count(logs.String(), "theft notices for the console are off"); n != 1 {
		t.Fatalf("%d lines that the notices are off, want 1: %s", n, logs.String())
	}
	if !strings.Contains(logs.String(), "refused the subscription to notice.confirm.*.*") {
		t.Fatalf("the line does not name the refused subscription: %s", logs.String())
	}

	// The right granted by a reload: the store comes up, no restart.
	l.grantConfirm()
	select {
	case <-keeper.Done():
	case <-time.After(5 * time.Second):
		t.Fatalf("the store did not come up: %s", logs.String())
	}
	if keeper.Store() == nil || !up.Load() || !strings.Contains(logs.String(), "theft notices for the console are on") {
		t.Fatalf("the store is not up: %s", logs.String())
	}
	// An owner's "Seen" is taken now.
	key, err := keeper.Add(ctx5(t), "ann.k", "session", "copied", "agent-x", time.Now())
	if err != nil {
		t.Fatalf("a notice kept after the reload: %v", err)
	}
	admin, _ := l.admin()
	if err := admin.Publish(notices.ConfirmSubject("ann~k", loginToken(newHost())), []byte(`{"v":1,"key":"`+key+`"}`)); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the owner's Seen taken", func() bool { return strings.Contains(logs.String(), "notice confirmed") })
}

// RT-6.35 step 6: a person's login does not fail on its notices consumer.
// With the bucket's rights missing while the manager takes the bucket as open,
// the login keeps its presence and stats consumers, the failure is logged once
// in its interval, and the notices consumer takes at most half the time left.
func TestAPersonsLoginGoesOnWithoutItsNoticesConsumer(t *testing.T) {
	l := newLabCfg(t, nil, 2800*time.Millisecond, nil)
	nc := l.jsold()
	mgr, err := consumers.New(nc, consumers.Config{Bus: "bus", Presence: "presence", Log: slogTo(l.logs)})
	if err != nil {
		t.Fatal(err)
	}
	if err := mgr.EnsureStreams(ctx5(t)); err != nil {
		t.Fatal(err)
	}
	js, err := nc.JetStream()
	if err != nil {
		t.Fatal(err)
	}
	for i, login := range []string{loginToken(newHost()), loginToken(newHost())} {
		ctx, cancel := context.WithTimeout(context.Background(), time.Second)
		began := time.Now()
		err := mgr.EnsurePerson(ctx, "person-ann~k", consumers.Identity{Anchor: "ann.k"}, login, []string{"home"}, 8)
		left := ctx.Err() == nil
		cancel()
		if err != nil {
			t.Fatalf("login %d: %v", i, err)
		}
		if !left {
			t.Fatalf("login %d: the notices consumer took all the time (%s)", i, time.Since(began))
		}
		pres, stats := consumers.PersonConsumerNames("person-ann~k", login)
		for _, want := range [][2]string{{consumers.PresenceStream, pres}, {consumers.StatsStream, stats}} {
			if _, err := js.ConsumerInfo(want[0], want[1]); err != nil {
				t.Fatalf("login %d: %s/%s: %v", i, want[0], want[1], err)
			}
		}
	}
	if n := strings.Count(l.logs.String(), "notices consumer not made"); n != 1 {
		t.Fatalf("%d lines for two failed notices consumers, want 1: %s", n, l.logs.String())
	}
}

// RT-6.34, RT-6.35 step 6: while the store is off, the owner's notice is
// published on PRESENCE as before (the agents' DM and terminal line), only the
// bucket write is skipped, counted and not logged per notice; it is tried
// again at the next occasion, so a notice after the store came up is kept.
func TestPresenceNoticesGoOutWhileTheStoreIsOff(t *testing.T) {
	logs := &syncBuffer{}
	n := &stubNoticer{}
	keeper := new(notices.Keeper)
	s := &Service{cfg: Config{}.WithDefaults(), log: slog.New(slog.NewJSONHandler(logs, nil))}
	s.SetWatcher(&stubWatch{host: theft.Moved, session: theft.Copied})
	s.SetNoticer(n)
	s.SetNoticeStore(keeper)
	now := time.Date(2026, 11, 29, 9, 0, 0, 0, time.UTC)
	w := s.watchTheft("UAHOST", "sess-1", "203.0.113.7:51234")
	s.publishNotices(context.Background(), w, "bob.example", "agent-abc", "UAHOST", "sess-1", now)
	if want := []string{"presence.notice.bob~example.moved.v1", "presence.notice.bob~example.copied.v1"}; strings.Join(n.subjects, " ") != strings.Join(want, " ") {
		t.Fatalf("published %v, want %v", n.subjects, want)
	}
	if keeper.Skipped() != 2 {
		t.Fatalf("%d skipped writes counted, want 2", keeper.Skipped())
	}
	if strings.Contains(logs.String(), "notice not kept") {
		t.Fatalf("a line per skipped notice: %s", logs.String())
	}
	if _, err := keeper.Add(context.Background(), "bob.example", "session", "copied", "", now); !errors.Is(err, notices.ErrOff) ||
		!errors.Is(err, notices.ErrNotKept) {
		t.Fatalf("Add while off: %v, want ErrOff, which is ErrNotKept", err)
	}
	// The PRESENCE notice is told once in its cooldown; the skipped write is
	// tried again at the next occasion.
	s.publishNotices(context.Background(), w, "bob.example", "agent-abc", "UAHOST", "sess-1", now.Add(time.Minute))
	if len(n.subjects) != 2 || keeper.Skipped() != 5 {
		t.Fatalf("a retry: %d notices published, %d writes skipped; want 2 and 5", len(n.subjects), keeper.Skipped())
	}
}
