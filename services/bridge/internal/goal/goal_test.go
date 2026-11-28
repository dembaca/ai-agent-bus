package goal

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/dembaca/ai-agent-bus/services/bridge/internal/presence"
	"github.com/dembaca/ai-agent-bus/services/bridge/internal/requests"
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
	e.w = &Writer{Homes: []string{"home"}, Claims: claims, Presence: e.snap, Publisher: e.pub}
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
	if len(reps) != 1 || string(reps[0].Result) != `{"v":1,"stored":true}` {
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
		}, text: "not stored"},
		{name: "a record over 32 KiB", payload: payload(edit(func(g map[string]any) {
			g["title"] = strings.Repeat("t", 200)
			steps := make([]map[string]any, MaxSteps)
			for i := range steps {
				steps[i] = map[string]any{"name": strings.Repeat("ü", 200), "state": "open",
					"links": []string{"https://" + strings.Repeat("x", 290)}}
			}
			g["steps"] = steps
		})), text: "over"},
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
			if e.pub.calls != 0 && c.text != "not stored" {
				t.Errorf("stored anyway: %q", e.pub.subject)
			}
		})
	}
}

// The body of a request is the payload alone: a record sent back unchanged is
// refused, since the bridge writes by and at itself.
func TestAStoredRecordIsNoPayload(t *testing.T) {
	e := newEnv(t)
	stored := Record{V: 1, Home: "home", By: "agent-a", At: now.Format(time.RFC3339), Goals: nil}
	if _, err := e.w.Piece(context.Background(), "agent-a", req(t, stored)); err == nil {
		t.Fatal("a stored record was accepted as a payload")
	}
}
