package callout

import (
	"context"
	"log/slog"
	"strings"
	"testing"
	"time"

	"github.com/dembaca/ai-agent-bus/services/auth/internal/consumers"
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
	ctx, cancel := context.WithCancel(context.Background())
	done, err := consumers.GoalsStarter{M: c.mgr, Log: log, Try: 300 * time.Millisecond, Wait: 100 * time.Millisecond}.Start(ctx)
	if err != nil {
		cancel()
		t.Fatalf("the start refused: %v", err)
	}
	t.Cleanup(func() { cancel(); <-done })
	l.svc.SetConsumers(c.mgr)
	return c, logs, done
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
