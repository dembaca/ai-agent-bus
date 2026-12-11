package goal

import (
	"context"
	"encoding/json"
	"errors"
	"net"
	"strings"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"

	"github.com/dembaca/choirbus/services/bridge/internal/homes"
	"github.com/dembaca/choirbus/services/bridge/internal/presence"
	"github.com/dembaca/choirbus/services/bridge/internal/requests"
)

var now = time.Date(2026, 11, 28, 23, 0, 0, 0, time.UTC)

type fakePublisher struct {
	subject string
	body    []byte
	calls   int
	err     error
}

func (f *fakePublisher) Publish(_ context.Context, subject string, body []byte) error {
	f.calls++
	f.subject, f.body = subject, append([]byte(nil), body...)
	return f.err
}

type env struct {
	w    *Writer
	pub  *fakePublisher
	snap *presence.Snapshot
}

func newEnv(t *testing.T) *env {
	t.Helper()
	e := &env{pub: &fakePublisher{}, snap: presence.New()}
	claims := &presence.Claims{Clock: func() time.Time { return now }}
	claims.Begin()
	claims.Observed("home", "agent-a", 2, now.Add(-time.Hour))
	claims.Seed(now)
	claims.Commit()
	e.snap.Observed("agent-a", "o", "", presence.Online, now.Add(-5*time.Second))
	e.w = &Writer{Homes: homes.Fixed("home"), Claims: claims, Presence: e.snap, Publisher: e.pub}
	return e
}

func req(t *testing.T, payload any) requests.Request {
	t.Helper()
	raw, err := json.Marshal(payload)
	if err != nil {
		t.Fatal(err)
	}
	return requests.Request{V: 1, Request: "abcdefghijklmnop", Kind: "goal", Payload: raw}
}

func validGoals() []map[string]any {
	return []map[string]any{{
		"id": "plan-b", "title": "Plan B in the lab", "repo": "dembaca/ai-agent-bus", "state": "active",
		"start": "2026-11-20",
		"estimate": map[string]any{"percent": 64, "end": "2026-12-02", "by": "agent-a",
			"at": "2026-11-28T22:00:00Z"},
		"steps": []map[string]any{
			{"name": "gate 3", "state": "in-progress", "weight": 2, "who": "b31e42",
				"links": []string{"https://github.com/dembaca/ai-agent-bus/pull/329"}},
			{"name": "gate 5", "state": "open"},
			{"name": "the switch-on", "state": "waits-human"},
		},
	}, {
		"id": "security-review", "title": "The security review", "state": "proposed",
	}}
}

func payload(goals []map[string]any) map[string]any {
	return map[string]any{"v": 1, "home": "home", "goals": goals}
}

func TestAValidRecordIsStoredUnderTheHomesSubject(t *testing.T) {
	e := newEnv(t)
	reps, err := e.w.Piece(context.Background(), "agent-a", req(t, payload(validGoals())))
	if err != nil {
		t.Fatal(err)
	}
	if len(reps) != 1 || string(reps[0].Result) != `{"v":1,"published":true,"at":"`+now.Format(time.RFC3339)+`"}` {
		t.Fatalf("answer %v", reps)
	}
	if e.pub.subject != "goals.home.v1" || e.pub.calls != 1 {
		t.Fatalf("subject %q, %d calls", e.pub.subject, e.pub.calls)
	}
	var rec Record
	if err := json.Unmarshal(e.pub.body, &rec); err != nil {
		t.Fatal(err)
	}
	// The writer and the time are the bridge's, never the body's.
	if rec.By != "agent-a" || rec.At != now.Format(time.RFC3339) || rec.Home != "home" || len(rec.Goals) != 2 {
		t.Fatalf("record %+v", rec)
	}
	if rec.Goals[0].Estimate == nil || rec.Goals[0].Estimate.Percent != 64 || len(rec.Goals[0].Steps) != 3 {
		t.Fatalf("goals %+v", rec.Goals[0])
	}
}

func TestAPrefixOfItsOwn(t *testing.T) {
	e := newEnv(t)
	e.w.Prefix = "plans"
	if _, err := e.w.Piece(context.Background(), "agent-a", req(t, payload(validGoals()))); err != nil {
		t.Fatal(err)
	}
	if e.pub.subject != "plans.home.v1" {
		t.Fatalf("subject %q", e.pub.subject)
	}
}

func TestRefusals(t *testing.T) {
	type tc struct {
		name    string
		payload any
		agent   string
		change  func(e *env)
		text    string
	}
	edit := func(f func(g map[string]any)) []map[string]any {
		g := validGoals()
		f(g[0])
		return g
	}
	for _, c := range []tc{
		{name: "unknown top field", payload: map[string]any{"v": 1, "home": "home", "goals": validGoals(), "extra": 1}},
		{name: "the body names a writer", payload: map[string]any{"v": 1, "home": "home", "by": "agent-b", "goals": validGoals()}},
		{name: "home not served", payload: map[string]any{"v": 1, "home": "elsewhere", "goals": validGoals()}},
		{name: "no home", payload: map[string]any{"v": 1, "goals": validGoals()}},
		{name: "v is not 1", payload: map[string]any{"v": 2, "home": "home", "goals": validGoals()}},
		{name: "claims not read", payload: payload(validGoals()), change: func(e *env) {
			e.w.Claims = &presence.Claims{Clock: func() time.Time { return now }}
		}, text: "claims"},
		{name: "not the holder", payload: payload(validGoals()), agent: "agent-b", text: "crown holder"},
		{name: "no claims at all", payload: payload(validGoals()), change: func(e *env) { e.w.Claims = nil }, text: "claims"},
		{name: "the holder's presence stale", payload: payload(validGoals()), change: func(e *env) {
			e.snap.Observed("agent-a", "o", "", presence.Online, now.Add(-2*time.Minute))
		}, text: "crown holder"},
		{name: "no goals", payload: payload(nil), text: "at least one goal"},
		{name: "too many goals", payload: payload(make([]map[string]any, MaxGoals+1)), text: "at most"},
		{name: "a bad id", payload: payload(edit(func(g map[string]any) { g["id"] = "Plan B" })), text: "the id"},
		{name: "an id twice", payload: payload(edit(func(g map[string]any) { g["id"] = "security-review" })), text: "twice"},
		// #785: a paused goal says why, and only a paused one carries a why
		{name: "paused without why", payload: payload(edit(func(g map[string]any) { g["state"] = "paused" })), text: "why"},
		{name: "paused, why blank", payload: payload(edit(func(g map[string]any) { g["state"], g["why"] = "paused", "  " })), text: "why"},
		{name: "paused, why two lines", payload: payload(edit(func(g map[string]any) { g["state"], g["why"] = "paused", "a\nb" })), text: "why"},
		{name: "paused, why too long", payload: payload(edit(func(g map[string]any) { g["state"], g["why"] = "paused", strings.Repeat("x", 201) })), text: "why"},
		{name: "active with a why", payload: payload(edit(func(g map[string]any) { g["why"] = "stale" })), text: "only a paused goal"},
		{name: "an empty title", payload: payload(edit(func(g map[string]any) { g["title"] = "  " })), text: "empty"},
		{name: "a title with a newline", payload: payload(edit(func(g map[string]any) { g["title"] = "a\nb" })), text: "one printable line"},
		{name: "a bad repo", payload: payload(edit(func(g map[string]any) { g["repo"] = "no-slash" })), text: "repo"},
		{name: "an unknown goal state", payload: payload(edit(func(g map[string]any) { g["state"] = "started" })), text: "state"},
		{name: "a start that is no date", payload: payload(edit(func(g map[string]any) { g["start"] = "2026-13-45" })), text: "start"},
		{name: "a percent over 100", payload: payload(edit(func(g map[string]any) {
			g["estimate"] = map[string]any{"percent": 101}
		})), text: "percent"},
		{name: "an end that is no date", payload: payload(edit(func(g map[string]any) {
			g["estimate"] = map[string]any{"percent": 10, "end": "2026-02-30"}
		})), text: "estimated end"},
		{name: "an estimate time that is none", payload: payload(edit(func(g map[string]any) {
			g["estimate"] = map[string]any{"percent": 10, "at": "yesterday"}
		})), text: "estimate's at"},
		{name: "too many steps", payload: payload(edit(func(g map[string]any) {
			steps := make([]map[string]any, MaxSteps+1)
			for i := range steps {
				steps[i] = map[string]any{"name": "s", "state": "open"}
			}
			g["steps"] = steps
		})), text: "at most"},
		{name: "an unknown step state", payload: payload(edit(func(g map[string]any) {
			g["steps"] = []map[string]any{{"name": "s", "state": "waiting"}}
		})), text: "state"},
		{name: "a weight over 10", payload: payload(edit(func(g map[string]any) {
			g["steps"] = []map[string]any{{"name": "s", "state": "open", "weight": 11}}
		})), text: "weight"},
		{name: "a link that is no https URL", payload: payload(edit(func(g map[string]any) {
			g["steps"] = []map[string]any{{"name": "s", "state": "open", "links": []string{"http://x"}}}
		})), text: "link"},
		{name: "too many links", payload: payload(edit(func(g map[string]any) {
			links := make([]string, MaxLinks+1)
			for i := range links {
				links[i] = "https://x"
			}
			g["steps"] = []map[string]any{{"name": "s", "state": "open", "links": links}}
		})), text: "links"},
		{name: "an unknown nested field", payload: payload(edit(func(g map[string]any) {
			g["steps"] = []map[string]any{{"name": "s", "state": "open", "owner": "x"}}
		}))},
		{name: "no publisher", payload: payload(validGoals()), change: func(e *env) { e.w.Publisher = nil }, text: "no NATS"},
		{name: "the publish fails", payload: payload(validGoals()), change: func(e *env) {
			e.pub.err = errors.New("no right")
		}, text: "not published"},
		{name: "a record over 32 KiB", payload: func() any {
			goals := make([]map[string]any, 8)
			steps := make([]map[string]any, MaxSteps)
			for i := range steps {
				steps[i] = map[string]any{"name": strings.Repeat("ü", 200), "state": "open"}
			}
			for i := range goals {
				goals[i] = map[string]any{"id": "g" + string(rune('a'+i)), "title": "t", "state": "active", "steps": steps}
			}
			return payload(goals)
		}(), text: "over"},
		{name: "a link with a user name", payload: payload(edit(func(g map[string]any) {
			g["steps"] = []map[string]any{{"name": "s", "state": "open",
				"links": []string{"https://user@example.com/x"}}}
		})), text: "userinfo"},
		{name: "a link without a host", payload: payload(edit(func(g map[string]any) {
			g["steps"] = []map[string]any{{"name": "s", "state": "open", "links": []string{"https:///x"}}}
		})), text: "host"},
		// url.Parse reads a port alone as Host ":443"; Hostname is empty, so it has no host (#364).
		{name: "a link whose host is a port alone", payload: payload(edit(func(g map[string]any) {
			g["steps"] = []map[string]any{{"name": "s", "state": "open", "links": []string{"https://:443/x"}}}
		})), text: "host"},
		// url.Parse and printable both take a space in the path; a reader's link does not.
		{name: "a link with a space", payload: payload(edit(func(g map[string]any) {
			g["steps"] = []map[string]any{{"name": "s", "state": "open", "links": []string{"https://example.org/a b"}}}
		})), text: "no space"},
		{name: "a link with a no-break space", payload: payload(edit(func(g map[string]any) {
			g["steps"] = []map[string]any{{"name": "s", "state": "open", "links": []string{"https://example.org/a\u00a0b"}}}
		})), text: "no space"},
		{name: "a title with a bidi override", payload: payload(edit(func(g map[string]any) {
			g["title"] = "abc\u202Edef"
		})), text: "printable"},
		{name: "a step name with a C1 control", payload: payload(edit(func(g map[string]any) {
			g["steps"] = []map[string]any{{"name": "a\u009bb", "state": "open"}}
		})), text: "printable"},
	} {
		t.Run(c.name, func(t *testing.T) {
			e := newEnv(t)
			if c.change != nil {
				c.change(e)
			}
			agent := c.agent
			if agent == "" {
				agent = "agent-a"
			}
			_, err := e.w.Piece(context.Background(), agent, req(t, c.payload))
			if err == nil {
				t.Fatalf("accepted")
			}
			if c.text != "" && !strings.Contains(err.Error(), c.text) {
				t.Errorf("error %q does not name %q", err, c.text)
			}
			// A failed publish is the one case that reached the publisher.
			if e.pub.calls != 0 && c.text != "not published" {
				t.Errorf("stored anyway: %q", e.pub.subject)
			}
		})
	}
}

// The body of a request is the payload alone: a record sent back unchanged is
// refused, since the bridge writes by and at itself.
// A paused goal with its reason is stored as sent (#785).
func TestAPausedGoalIsStoredWithItsWhy(t *testing.T) {
	e := newEnv(t)
	g := validGoals()
	g[0]["state"], g[0]["why"] = "paused", "waits for the release of 0.116.0"
	if _, err := e.w.Piece(context.Background(), "agent-a", req(t, payload(g))); err != nil {
		t.Fatal(err)
	}
	var rec Record
	if err := json.Unmarshal(e.pub.body, &rec); err != nil {
		t.Fatal(err)
	}
	if rec.Goals[0].State != "paused" || rec.Goals[0].Why != "waits for the release of 0.116.0" || rec.Goals[1].Why != "" {
		t.Fatalf("goals %+v", rec.Goals)
	}
	if strings.Count(string(e.pub.body), `"why"`) != 1 {
		t.Fatalf("a why on a goal that is not paused: %s", e.pub.body)
	}
}

func TestAStoredRecordIsNoPayload(t *testing.T) {
	e := newEnv(t)
	stored := Record{V: 1, Home: "home", By: "agent-a", At: now.Format(time.RFC3339), Goals: nil}
	if _, err := e.w.Piece(context.Background(), "agent-a", req(t, stored)); err == nil {
		t.Fatal("a stored record was accepted as a payload")
	}
}

// The estimate names its author: the bridge writes by and at, never the body
// (RT-6.46 step 5), so a record cannot credit an estimate to another agent.
func TestTheEstimateIsAttributedToTheSender(t *testing.T) {
	e := newEnv(t)
	goals := validGoals()
	goals[0]["estimate"] = map[string]any{"percent": 50, "by": "agent-b", "at": "2020-01-01T00:00:00Z"}
	if _, err := e.w.Piece(context.Background(), "agent-a", req(t, payload(goals))); err != nil {
		t.Fatal(err)
	}
	var rec Record
	if err := json.Unmarshal(e.pub.body, &rec); err != nil {
		t.Fatal(err)
	}
	if est := rec.Goals[0].Estimate; est == nil || est.By != "agent-a" || est.At != now.Format(time.RFC3339) {
		t.Fatalf("estimate %+v", est)
	}
}

// A title is counted in runes, as a reader counts it, and a weight left out is
// 1: 0 is the zero value of an omitted field, 1 to 10 the stated ones.
func TestRunesAndWeights(t *testing.T) {
	e := newEnv(t)
	goals := validGoals()
	goals[0]["title"] = strings.Repeat("ü", 200)
	goals[0]["steps"] = []map[string]any{{"name": "s", "state": "open", "weight": 1},
		{"name": "t", "state": "open"}}
	if _, err := e.w.Piece(context.Background(), "agent-a", req(t, payload(goals))); err != nil {
		t.Fatalf("200 runes refused: %v", err)
	}
	goals[0]["title"] = strings.Repeat("ü", 201)
	if _, err := e.w.Piece(context.Background(), "agent-a", req(t, payload(goals))); err == nil {
		t.Fatal("201 runes accepted")
	}
}

// The real connection (RT-6.46 step 2): a publish with a granted subject is
// stored and returns without hanging, and one the server refuses is an error —
// the fake publisher hid both. The flush must not depend on the request
// worker's context, which has no deadline.
func TestNATSOnARealServer(t *testing.T) {
	srv, err := natsserver.NewServer(&natsserver.Options{Host: "127.0.0.1", Port: -1, NoLog: true, NoSigs: true,
		Users: []*natsserver.User{
			{Username: "bridge", Password: "x", Permissions: &natsserver.Permissions{
				Publish:   &natsserver.SubjectPermission{Allow: []string{"goals.home.v1"}},
				Subscribe: &natsserver.SubjectPermission{Allow: []string{"goals.>"}}}},
			{Username: "denied", Password: "x", Permissions: &natsserver.Permissions{
				Publish:   &natsserver.SubjectPermission{Deny: []string{"goals.>"}},
				Subscribe: &natsserver.SubjectPermission{Allow: []string{"goals.>"}}}},
		}})
	if err != nil {
		t.Fatal(err)
	}
	go srv.Start()
	if !srv.ReadyForConnections(5 * time.Second) {
		t.Fatal("nats-server not ready")
	}
	t.Cleanup(srv.Shutdown)

	granted, err := nats.Connect(srv.ClientURL(), nats.UserInfo("bridge", "x"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(granted.Close)
	got := make(chan string, 1)
	if _, err := granted.Subscribe("goals.home.v1", func(m *nats.Msg) { got <- string(m.Data) }); err != nil {
		t.Fatal(err)
	}
	if err := granted.Flush(); err != nil {
		t.Fatal(err)
	}
	if err := (NATS{NC: granted}).Publish(context.Background(), "goals.home.v1", []byte(`{"v":1}`)); err != nil {
		t.Fatalf("a granted publish: %v", err)
	}
	select {
	case body := <-got:
		if body != `{"v":1}` {
			t.Fatalf("body %q", body)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("the record never arrived")
	}

	refused, err := nats.Connect(srv.ClientURL(), nats.UserInfo("denied", "x"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(refused.Close)
	err = (NATS{NC: refused}).Publish(context.Background(), "goals.home.v1", []byte(`{"v":1}`))
	if err == nil || !strings.Contains(err.Error(), "goals.home.v1") {
		t.Fatalf("a refused publish: %v", err)
	}
	if err := (NATS{}).Publish(context.Background(), "goals.home.v1", nil); err == nil {
		t.Fatal("no connection accepted")
	}
}

// A refusal is the publish's own, never an earlier one (RT-6.46 step 2): nats.go
// keeps LastError until the next error, so once the right is granted (a config
// reload, no reconnect) the next publish is stored and answered as stored.
func TestARefusalDoesNotOutliveTheGrant(t *testing.T) {
	opts := func(allow string) *natsserver.Options {
		return &natsserver.Options{Host: "127.0.0.1", Port: -1, NoLog: true, NoSigs: true,
			Users: []*natsserver.User{{Username: "bridge", Password: "x", Permissions: &natsserver.Permissions{
				Publish:   &natsserver.SubjectPermission{Allow: []string{allow}},
				Subscribe: &natsserver.SubjectPermission{Allow: []string{"goals.>", "_INBOX.>"}}}}}}
	}
	srv, err := natsserver.NewServer(opts("goals.other.v1"))
	if err != nil {
		t.Fatal(err)
	}
	go srv.Start()
	if !srv.ReadyForConnections(5 * time.Second) {
		t.Fatal("nats-server not ready")
	}
	t.Cleanup(srv.Shutdown)
	nc, err := nats.Connect(srv.ClientURL(), nats.UserInfo("bridge", "x"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	got := make(chan struct{}, 4)
	if _, err := nc.Subscribe("goals.home.v1", func(*nats.Msg) { got <- struct{}{} }); err != nil {
		t.Fatal(err)
	}
	if err := nc.Flush(); err != nil {
		t.Fatal(err)
	}
	pub := NATS{NC: nc}
	if err := pub.Publish(context.Background(), "goals.home.v1", []byte(`{"v":1}`)); err == nil {
		t.Fatal("a publish without the right answered as stored")
	}
	grant := opts("goals.home.v1")
	grant.Port = srv.Addr().(*net.TCPAddr).Port
	if err := srv.ReloadOptions(grant); err != nil {
		t.Fatal(err)
	}
	for i := range 2 {
		if err := pub.Publish(context.Background(), "goals.home.v1", []byte(`{"v":1}`)); err != nil {
			t.Fatalf("publish %d after the grant: %v", i+1, err)
		}
		select {
		case <-got:
		case <-time.After(2 * time.Second):
			t.Fatalf("publish %d after the grant never arrived", i+1)
		}
	}
}

// RT-6.38 step 12, RT-6.46 (#597): right after the holder released to a taker
// whose take is pending, the taker's record is accepted, the claim order's
// first refused.
func TestTheTakersRecordIsAcceptedRightAfterTheRelease(t *testing.T) {
	e := newEnv(t)
	e.w.Claims.Presence = e.snap
	e.w.Claims.Observed("home", "agent-c", 3, now.Add(-30*time.Minute))
	e.w.Claims.ObservedClaim("home", "agent-b", 4, now.Add(-30*time.Second), presence.Claim{Take: true})
	e.snap.Observed("agent-b", "o", "", presence.Online, now)
	e.snap.Observed("agent-c", "o", "", presence.Online, now)
	e.w.Claims.ObservedClaim("home", "agent-a", 5, now, presence.Claim{To: "agent-b"})
	if _, err := e.w.Piece(context.Background(), "agent-c", req(t, payload(validGoals()))); err == nil ||
		!strings.Contains(err.Error(), "crown holder") {
		t.Fatalf("the claim order's first: %v", err)
	}
	if _, err := e.w.Piece(context.Background(), "agent-b", req(t, payload(validGoals()))); err != nil {
		t.Fatal(err)
	}
	if e.pub.calls != 1 {
		t.Fatalf("%d calls", e.pub.calls)
	}
}

// #597: before the memberships were read a record is refused as not read yet,
// never as "not the crown holder".
func TestARecordBeforeTheMembershipsWereReadIsRetried(t *testing.T) {
	e := newEnv(t)
	read := false
	e.w.MembersRead = func() bool { return read }
	_, err := e.w.Piece(context.Background(), "agent-a", req(t, payload(validGoals())))
	if err == nil || !strings.Contains(err.Error(), "not read yet; try again") || e.pub.calls != 0 {
		t.Fatalf("before the memberships: %v, %d calls", err, e.pub.calls)
	}
	read = true
	if _, err := e.w.Piece(context.Background(), "agent-a", req(t, payload(validGoals()))); err != nil {
		t.Fatal(err)
	}
}
