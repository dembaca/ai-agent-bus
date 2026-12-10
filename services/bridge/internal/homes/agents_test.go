package homes

// ADR-029: a home's agent settings in its record, as the login service writes
// them (testdata/home_record_agents.json, written by its own test).

import (
	"bytes"
	"context"
	"errors"
	"log/slog"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"
)

func fixture(t *testing.T) []byte {
	t.Helper()
	b, err := os.ReadFile(filepath.Join("testdata", "home_record_agents.json"))
	if err != nil {
		t.Fatal(err)
	}
	return bytes.TrimSpace(b)
}

func TestDecodeReadsTheLoginServicesAgents(t *testing.T) {
	r, err := Decode(fixture(t), "web-app")
	if err != nil || r.AgentsErr != nil {
		t.Fatal(err, r.AgentsErr)
	}
	a := r.Agents
	set := Setter{By: "carol", ByAnchor: "carol.x", At: 1796839200000}
	if a == nil || *a.AskMode != (AskMode{Mode: "coordinator", Setter: set}) ||
		*a.Mandate != (Mandate{Home: "ops", Until: "2026-12-31", Note: "ship it", Setter: set}) ||
		!slices.Equal(a.Debug.Categories, []string{"wake", "crown"}) || a.Debug.UntilMs != 1796842800000 || a.Debug.Setter != set {
		t.Fatalf("agents %+v", a)
	}
	if !r.Bound() || r.ChatID() != mmID {
		t.Fatalf("record %+v", r)
	}
}

// Settings that do not decode take only themselves away: the home is carried
// as before, without them, and the reason is kept for the log.
func TestBadAgentsLeaveTheHomeCarried(t *testing.T) {
	good := string(fixture(t))
	for name, bad := range map[string][2]string{
		"unknown key":       {`"mode":"coordinator"`, `"mode":"coordinator","extra":1`},
		"key in other case": {`"mode":"coordinator"`, `"Mode":"coordinator"`},
		"top key in case":   {`"ask_mode":{`, `"Ask_Mode":{`},
		"unknown mode":      {`"mode":"coordinator"`, `"mode":"both"`},
		"no anchor":         {`"by_anchor":"carol.x","at":1796839200000}`, `"by_anchor":"","at":1796839200000}`},
		"upper anchor":      {`"by_anchor":"carol.x"`, `"by_anchor":"Carol"`},
		"no setter":         {`"by":"carol",`, `"by":"",`},
		"no time":           {`"at":1796839200000}`, `"at":0}`},
		"home":              {`"home":"ops"`, `"home":"Ops Team"`},
		"until":             {`"until":"2026-12-31"`, `"until":"2026-02-30"`},
		"note":              {`"note":"ship it"`, `"note":"` + strings.Repeat("ü", 201) + `"`},
		"control in note":   {`"note":"ship it"`, `"note":"ship\u0007it"`},
		"categories order":  {`["wake","crown"]`, `["crown","wake"]`},
		"category twice":    {`["wake","crown"]`, `["wake","wake"]`},
		"category unknown":  {`["wake","crown"]`, `["wake","full"]`},
		"no category":       {`["wake","crown"]`, `[]`},
		"no end":            {`"until_ms":1796842800000`, `"until_ms":0`},
		"agents of a type":  {`"agents":{`, `"agents":[{`},
		"setting of a type": {`"ask_mode":{"mode":"coordinator","by":"carol","by_anchor":"carol.x","at":1796839200000}`, `"ask_mode":"coordinator"`},
	} {
		data := strings.Replace(good, bad[0], bad[1], 1)
		if data == good {
			t.Fatalf("%s: the fixture has no %s", name, bad[0])
		}
		if name == "agents of a type" {
			data = strings.Replace(data, `}}}`, `}}]}`, 1)
		}
		r, err := Decode([]byte(data), "web-app")
		if err != nil {
			t.Errorf("%s: the home is not read: %v", name, err)
			continue
		}
		if r.Agents != nil || r.AgentsErr == nil || !r.Bound() || r.ChatID() != mmID {
			t.Errorf("%s: agents %+v, err %v", name, r.Agents, r.AgentsErr)
		}
	}
	// null and {} are no settings, and no error
	for _, v := range []string{"null", "{}"} {
		i := strings.Index(good, `"agents":`)
		r, err := Decode([]byte(good[:i]+`"agents":`+v+`}`), "web-app")
		if err != nil || r.Agents != nil || r.AgentsErr != nil {
			t.Errorf("%s: %+v %v %v", v, r.Agents, r.AgentsErr, err)
		}
	}
}

func TestTheSinkLogsBadAgentsAndCarriesTheHome(t *testing.T) {
	var buf bytes.Buffer
	s := Directory(nil)
	s.Begin()
	k := Sink{Set: s, Log: slog.New(slog.NewTextHandler(&buf, nil))}
	k.Take("presence.home.web-app.v1",
		[]byte(strings.Replace(string(fixture(t)), `"mode":"coordinator"`, `"mode":"both"`, 1)), time.Now())
	s.Commit()
	if !s.Has("web-app") || !strings.Contains(buf.String(), "agent settings do not decode") {
		t.Fatalf("carried %v, log %s", s.Has("web-app"), buf.String())
	}
}

func withAgents(r Record) Record {
	r.Agents = &Agents{AskMode: &AskMode{Mode: "direct", Setter: Setter{By: "carol", ByAnchor: "carol", At: 1}}}
	return r
}

// AgentsOf finds the carried home by its checked Mattermost channel: none for a
// halted, retired or unbound home, none for an unknown channel, and "not yet"
// while a home's channel cannot be checked.
func TestAgentsOf(t *testing.T) {
	const other = "zyxwvutsrq0123456789abcdef"
	lookups := map[string]string{"web-app": mmID, "ops": other}
	var down bool
	s := Directory(func(_ context.Context, name string) (string, error) {
		if down {
			return "", errors.New("mm down")
		}
		return lookups[name], nil
	})
	s.Begin()
	s.Observe(withAgents(rec("web-app", Active, true, mmID)))
	s.Observe(withAgents(rec("ops", Halted, true, other)))
	s.Observe(rec("plain", Active, true, "plain0123456789abcdefghijk"))
	s.Commit()
	ctx := context.Background()
	if home, a, err := s.AgentsOf(ctx, mmID); err != nil || home != "web-app" || a == nil || a.AskMode.Mode != "direct" {
		t.Fatalf("%q %+v %v", home, a, err)
	}
	for _, id := range []string{other, "plain0123456789abcdefghijk", "none0123456789abcdefghijkl"} {
		if home, a, err := s.AgentsOf(ctx, id); err != nil || home != "" || a != nil {
			t.Errorf("%s: %q %+v %v", id, home, a, err)
		}
	}
	// a directory id that is not the team's channel of that name signs nothing
	lookups["web-app"] = other
	s.Observe(withAgents(rec("web-app", Active, true, mmID))) // a new record checks again
	s.mu.Lock()
	delete(s.verified, "web-app")
	s.mu.Unlock()
	if home, a, err := s.AgentsOf(ctx, mmID); home != "" || a != nil || err == nil {
		t.Fatalf("a mistyped id: %q %+v %v", home, a, err)
	}
	lookups["web-app"] = mmID
	s.mu.Lock()
	delete(s.verified, "web-app")
	s.mu.Unlock()
	// a home elsewhere whose check fails leaves another home's answer alone
	s.Observe(withAgents(rec("broken", Active, true, "broken0123456789abcdefghij")))
	if home, a, err := s.AgentsOf(ctx, mmID); err != nil || home != "web-app" || a == nil {
		t.Fatalf("beside a broken home: %q %+v %v", home, a, err)
	}
	if home, a, err := s.AgentsOf(ctx, "plain0123456789abcdefghijk"); err != nil || home != "" || a != nil {
		t.Fatalf("a home without settings beside a broken one: %q %+v %v", home, a, err)
	}
	s.mu.Lock()
	delete(s.verified, "web-app") // the check is kept once it held: drop it to see a failing one
	s.mu.Unlock()
	down = true
	if _, a, err := s.AgentsOf(ctx, mmID); a != nil || err == nil {
		t.Fatalf("down: %+v %v", a, err)
	}
	var nilSet *Set
	if home, a, err := nilSet.AgentsOf(ctx, mmID); home != "" || a != nil || err != nil {
		t.Fatal("a nil set has settings")
	}
}
