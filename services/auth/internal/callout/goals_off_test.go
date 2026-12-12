package callout

import (
	"context"
	"errors"
	"log/slog"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/dembaca/choirbus/services/auth/internal/consumers"
)

// RT-6.46, like the theft notices of RT-6.35 step 6: a NATS server whose
// login-service JetStream user lacks the four rights of the GOALS stream (a
// server not updated yet, a rollout in the wrong order) does not stop the
// login service. Agents log in without a goals consumer, the goal records are
// off with one throttled line, and once a reload grants the rights the stream
// is made without a restart and the next login gets its goals consumer.

// goalsLab is a lab whose manager runs as the JetStream user name, with the
// streams but GOALS made, and a GoalsStarter that tries every 100 ms. The
// login service has its default timeout, as in the lab: a goals consumer
// that gets no answer takes half the time left, not the client's.
func goalsLab(t *testing.T, user string) (*cl, *syncBuffer, <-chan struct{}) {
	t.Helper()
	c, logs, log := goalsMgr(t, user)
	ctx, cancel := context.WithCancel(context.Background())
	done, err := consumers.GoalsStarter{M: c.mgr, Log: log, Try: 300 * time.Millisecond, Wait: 100 * time.Millisecond}.Start(ctx)
	if err != nil {
		cancel()
		t.Fatalf("the start refused: %v", err)
	}
	t.Cleanup(func() { cancel(); <-done })
	c.svc.SetConsumers(c.mgr)
	return c, logs, done
}

// goalsMgr is goalsLab before the GoalsStarter: the manager, its log buffer
// and its logger.
func goalsMgr(t *testing.T, user string) (*cl, *syncBuffer, *slog.Logger) {
	t.Helper()
	l := newLabCfg(t, nil, 0, nil)
	c := &cl{lab: l}
	c.nc = l.jsUser(user)
	var err error
	if c.js, err = c.nc.JetStream(); err != nil {
		t.Fatal(err)
	}
	logs := &syncBuffer{}
	log := slog.New(slog.NewJSONHandler(logs, &slog.HandlerOptions{Level: slog.LevelDebug}))
	if c.mgr, err = consumers.New(c.nc, consumers.Config{Bus: "bus", Presence: "presence", Log: log}); err != nil {
		t.Fatal(err)
	}
	if err := c.mgr.EnsureCoreStreams(ctx5(t)); err != nil {
		t.Fatal(err)
	}
	return c, logs, log
}

func TestTheLoginServiceStartsWithoutTheGoalsRights(t *testing.T) {
	c, logs, done := goalsLab(t, "jsnogoals")
	_, admin := c.admin()
	if _, err := admin.StreamInfo(consumers.GoalsStream); err == nil {
		t.Fatal("a GOALS stream without its rights")
	}
	if c.mgr.GoalsOn() {
		t.Fatal("the goal records are on without the GOALS stream")
	}
	// An agent logs in, with its home, and gets every consumer but the goals one.
	host := newHost()
	a, err := c.login("alice", host, Hello{Home: "home"})
	if err != nil {
		t.Fatalf("an agent's login: %v", err)
	}
	if len(c.consumersOf(a)) == 0 {
		t.Fatal("the agent has no consumers")
	}
	// One line that the goal records are off, however often it tries.
	waitFor(t, "three more tries", func() bool { return strings.Count(logs.String(), "the goal records: tried again") >= 3 })
	if n := strings.Count(logs.String(), "the goal records are off"); n != 1 {
		t.Fatalf("%d lines that the goal records are off, want 1: %s", n, logs.String())
	}
	if !strings.Contains(logs.String(), "$JS.API.STREAM.CREATE.GOALS") {
		t.Fatalf("the line does not name the missing right: %s", logs.String())
	}
	// A sign-off while the goal records are off removes the agent's consumers.
	if err := c.mgr.Remove(ctx5(t), a.name); err != nil {
		t.Fatalf("a sign-off while the goal records are off: %v", err)
	}

	// The rights granted by a reload: the stream is made, no restart.
	c.grantGoals()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatalf("the GOALS stream did not come: %s", logs.String())
	}
	if _, err := admin.StreamInfo(consumers.GoalsStream); err != nil {
		t.Fatalf("no GOALS stream after the reload: %v", err)
	}
	if !c.mgr.GoalsOn() || !strings.Contains(logs.String(), "the goal records are on") {
		t.Fatalf("the goal records are not on: %s", logs.String())
	}
	// The next login gets its goals consumer.
	a2, err := c.login("alice", host, Hello{Home: "home"})
	if err != nil {
		t.Fatalf("a login after the reload: %v", err)
	}
	if c.info(consumers.GoalsStream, a2.name+"_goals") == nil {
		t.Fatal("no goals consumer after the reload")
	}
}

// RT-6.46: with the GOALS stream's rights but none on its consumers, an
// agent's login is issued all the same, with its other consumers; the goals
// consumer that cannot be made is logged once in its interval and tried at the
// next login.
func TestALoginGoesOnWithoutItsGoalsConsumer(t *testing.T) {
	c, logs, done := goalsLab(t, "jsnogoalcons")
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("the GOALS stream was not made with its stream rights")
	}
	for i, host := range []string{"first", "second"} {
		a, err := c.login("alice", newHost(), Hello{Home: "home"})
		if err != nil {
			t.Fatalf("the %s login: %v\n%s", host, err, c.logs.String())
		}
		if len(c.consumersOf(a)) == 0 {
			t.Fatalf("login %d: the agent has no consumers", i)
		}
	}
	if n := strings.Count(logs.String(), "goals consumer not made"); n != 1 {
		t.Fatalf("%d lines for two goals consumers not made, want 1: %s", n, logs.String())
	}
}

func waitDone(t *testing.T, done <-chan struct{}) {
	t.Helper()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("the GOALS stream was not made")
	}
}

// storeGoal publishes a goal record on subject as the bridge would and waits
// until GOALS holds it.
func storeGoal(t *testing.T, admin *nats.Conn, js nats.JetStreamContext, subject string) {
	t.Helper()
	before := uint64(0)
	if si, err := js.StreamInfo(consumers.GoalsStream); err == nil {
		before = si.State.LastSeq
	}
	if err := admin.Publish(subject, []byte(`{"v":1,"home":"home","by":"x","at":"2026-11-29T00:00:00Z","goals":[]}`)); err != nil {
		t.Fatal(err)
	}
	_ = admin.Flush()
	waitFor(t, "the record in GOALS", func() bool {
		si, err := js.StreamInfo(consumers.GoalsStream)
		return err == nil && si.State.LastSeq > before
	})
}

// RT-6.46 step 4, Fable's security review of #364: a goals consumer the login
// service can no longer remove or update (its rights on the GOALS consumers
// withdrawn by a reload) keeps its old filter. A login that does not make or
// check it for the agent's current home, here one with another home and one
// without a home, issues a credential that may not read deliver.<agent>.goals:
// a literal subscription is refused and a wildcard one gets nothing there, so
// home A's record does not reach an agent no longer in home A. The other
// deliver subjects stay readable.
func TestAStaleGoalsConsumerIsNotReadAfterTheRightsAreLost(t *testing.T) {
	c, _, done := goalsLab(t, "jsgoalslost")
	waitDone(t, done)
	c.chat.Channels["alice"] = []string{"home", "secret"}
	admin, ajs := c.admin()
	host := newHost()
	a, err := c.login("alice", host, Hello{Home: "home"})
	if err != nil {
		t.Fatalf("the first login: %v", err)
	}
	goals := consumers.DeliverPrefix + "." + a.name + ".goals"
	if ci, err := ajs.ConsumerInfo(consumers.GoalsStream, a.name+"_goals"); err != nil || ci.Config.FilterSubject != "goals.home.v1" {
		t.Fatalf("no goals consumer for home: %v %+v", err, ci)
	}
	a.nc.Close()
	c.withdrawGoalConsumers()
	for _, hello := range []Hello{{Home: "secret"}, {Guests: []string{"secret"}}} {
		storeGoal(t, admin, ajs, "goals.home.v1")
		b, err := c.login("alice", host, hello)
		if err != nil {
			t.Fatalf("home %q: the login: %v", hello.Home, err)
		}
		ci, err := ajs.ConsumerInfo(consumers.GoalsStream, a.name+"_goals")
		if err != nil || ci.Config.FilterSubject != "goals.home.v1" {
			t.Fatalf("home %q: the stale consumer is not there as it was: %v %+v", hello.Home, err, ci)
		}
		lit, err := b.nc.SubscribeSync(goals)
		if err != nil {
			t.Fatal(err)
		}
		if !b.denied(t) {
			t.Errorf("home %q: the subscription on %s was allowed", hello.Home, goals)
		}
		if m, err := lit.NextMsg(700 * time.Millisecond); err == nil {
			t.Errorf("home %q: read home's goal record: %s", hello.Home, m.Data)
		}
		wild, err := b.nc.SubscribeSync(consumers.DeliverPrefix + "." + b.name + ".>")
		if err != nil {
			t.Fatal(err)
		}
		if b.denied(t) {
			t.Errorf("home %q: the agent's other deliver subjects were refused", hello.Home)
		}
		for {
			m, err := wild.NextMsg(700 * time.Millisecond)
			if err != nil {
				break
			}
			if m.Subject == goals {
				t.Errorf("home %q: read home's goal record through a wildcard: %s", hello.Home, m.Data)
			}
		}
		b.nc.Close()
	}
}

// RT-6.46 step 4: with every right, the login that made the goals consumer for
// its home may read it, and reads the home's record.
func TestAVerifiedGoalsConsumerIsRead(t *testing.T) {
	c, _, done := goalsLab(t, "jsgoalslost")
	waitDone(t, done)
	admin, ajs := c.admin()
	storeGoal(t, admin, ajs, "goals.home.v1")
	a, err := c.login("alice", newHost(), Hello{Home: "home"})
	if err != nil {
		t.Fatal(err)
	}
	sub, err := a.nc.SubscribeSync(consumers.DeliverPrefix + "." + a.name + ".goals")
	if err != nil {
		t.Fatal(err)
	}
	if a.denied(t) {
		t.Fatal("the verified goals subject was refused")
	}
	if _, err := sub.NextMsg(2 * time.Second); err != nil {
		t.Fatalf("no goal record: %v", err)
	}
}

// unsafeGoals creates GOALS as an operator might have, with acks on.
func unsafeGoals(t *testing.T, admin *nats.Conn) {
	t.Helper()
	cfg := strings.Replace(consumers.GoalsStreamJSON("goals", 0), `"no_ack":true`, `"no_ack":false`, 1)
	m, err := admin.Request("$JS.API.STREAM.CREATE."+consumers.GoalsStream, []byte(cfg), 2*time.Second)
	if err != nil || strings.Contains(string(m.Data), `"error"`) {
		t.Fatalf("an unsafe GOALS was not made: %v %s", err, m.Data)
	}
}

// RT-6.46 step 1: an unsafe GOALS found at the first try stops the start.
func TestAnUnsafeGoalsStreamAtTheStartStopsIt(t *testing.T) {
	c, _, log := goalsMgr(t, "jsmin")
	admin, _ := c.admin()
	unsafeGoals(t, admin)
	_, err := consumers.GoalsStarter{M: c.mgr, Log: log, Try: 300 * time.Millisecond, Wait: 100 * time.Millisecond}.Start(context.Background())
	if !errors.Is(err, consumers.ErrUnsafeStream) {
		t.Fatalf("the start went on with an unsafe GOALS: %v", err)
	}
	if c.mgr.GoalsOn() {
		t.Fatal("the goal records are on with an unsafe GOALS")
	}
}

// RT-6.46 step 1: an unsafe GOALS found by a later try (the first got no
// answer) keeps the goal records off, with an error line of its own that asks
// an operator and does not say "trying again".
func TestAnUnsafeGoalsStreamFoundLaterKeepsTheRecordsOff(t *testing.T) {
	c, logs, done := goalsLab(t, "jsnogoals")
	admin, _ := c.admin()
	unsafeGoals(t, admin)
	c.grantGoals()
	waitFor(t, "the unsafe line", func() bool { return strings.Contains(logs.String(), "an operator must mend or remove") })
	for _, line := range strings.Split(logs.String(), "\n") {
		if strings.Contains(line, "an operator must mend or remove") &&
			(!strings.Contains(line, `"level":"ERROR"`) || strings.Contains(line, "trying again")) {
			t.Errorf("the unsafe line: %s", line)
		}
	}
	if c.mgr.GoalsOn() {
		t.Fatal("the goal records are on with an unsafe GOALS")
	}
	select {
	case <-done:
		t.Fatal("the starter stopped trying")
	default:
	}
	// A login goes on without a goals consumer, and may not read the subject.
	a, err := c.login("alice", newHost(), Hello{Home: "home"})
	if err != nil {
		t.Fatalf("a login with the goal records off: %v", err)
	}
	if _, err := a.nc.SubscribeSync(consumers.DeliverPrefix + "." + a.name + ".goals"); err != nil {
		t.Fatal(err)
	}
	if !a.denied(t) {
		t.Error("the goals subject was allowed with the goal records off")
	}
}

// RT-6.46 step 4: a goals consumer of the agent's name that is another agent's
// still refuses the login, through the soft step (goalsSoft) as every other.
func TestAnotherAgentsGoalsConsumerRefusesTheLogin(t *testing.T) {
	c, _, done := goalsLab(t, "jsmin")
	waitDone(t, done)
	_, ajs := c.admin()
	host := newHost()
	pub, _ := host.PublicKey()
	agent := DefaultNamePrefix + name("alice", pub, "")
	if _, err := ajs.AddConsumer(consumers.GoalsStream, &nats.ConsumerConfig{Durable: agent + "_goals",
		DeliverSubject: "deliver.intruder.goals", FilterSubject: "goals.home.v1", AckPolicy: nats.AckNonePolicy,
		Metadata: map[string]string{"agent": "intruder", "owner": "mallory"}}); err != nil {
		t.Fatal(err)
	}
	if _, err := c.login("alice", host, Hello{Home: "home"}); err == nil {
		t.Fatal("logged in beside another agent's goals consumer")
	}
	if want := "consumer " + agent + "_goals belongs to another agent"; !strings.Contains(c.logs.String(), want) {
		t.Fatalf("not refused for the goals consumer: %s", c.logs.String())
	}
}
