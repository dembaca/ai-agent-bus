package directory

import (
	"encoding/json"
	"strings"
	"testing"
	"time"
)

// ADR-029: a record without agents decodes as before, one with them keeps
// each setting with its setter, and the helpers hold the rules.
func TestChannelAgentsDecode(t *testing.T) {
	var old Channel
	if err := json.Unmarshal([]byte(`{"name":"dev","owner":"sub-a","public":false}`), &old); err != nil || old.Agents != nil {
		t.Fatalf("old record: %+v %v", old, err)
	}
	if b, _ := json.Marshal(old); strings.Contains(string(b), "agents") {
		t.Fatalf("an empty Agents is written: %s", b)
	}
	at := time.Date(2026, 12, 10, 9, 0, 0, 0, time.UTC)
	set := Setter{By: "carol", ByAnchor: "carol", At: at}
	in := Channel{Name: "dev", Owner: "sub-a", Agents: &Agents{
		AskMode: "coordinator", AskModeBy: &set,
		Mandate: &Mandate{Home: "ops", Until: "2026-12-31", Note: "own it", Setter: set},
		Debug:   &Debug{Categories: []string{"wake", "crown"}, Until: at.Add(time.Hour), Setter: set},
	}}
	b, err := json.Marshal(in)
	if err != nil {
		t.Fatal(err)
	}
	var out Channel
	if err := json.Unmarshal(b, &out); err != nil {
		t.Fatal(err)
	}
	a := out.Agents
	if a == nil || a.AskMode != "coordinator" || a.AskModeBy.By != "carol" || a.Mandate.Home != "ops" || a.Mandate.ByAnchor != "carol" ||
		!a.Mandate.At.Equal(at) || len(a.Debug.Categories) != 2 || !a.Debug.Until.Equal(at.Add(time.Hour)) {
		t.Fatalf("decoded %s: %+v", b, a)
	}
	for _, k := range []string{`"by":"carol"`, `"by_anchor":"carol"`, `"ask_mode_by"`} {
		if !strings.Contains(string(b), k) {
			t.Fatalf("%s lacks %s", b, k)
		}
	}
}

func TestAgentsRules(t *testing.T) {
	if !(*Agents)(nil).Empty() || !(&Agents{}).Empty() || (&Agents{AskMode: "direct"}).Empty() {
		t.Fatal("Empty")
	}
	if !ValidAskMode("direct") || !ValidAskMode("coordinator") || ValidAskMode("") || ValidAskMode("none") {
		t.Fatal("ask modes")
	}
	if !ValidNote("") || !ValidNote(strings.Repeat("ü", MaxNote)) || ValidNote(strings.Repeat("ü", MaxNote+1)) || ValidNote("a\nb") || ValidNote("a\x00") {
		t.Fatal("note")
	}
	for s, want := range map[string]bool{"": true, "2026-12-31": true, "2026-02-30": false, "2026-1-5": false, "31.12.2026": false, "2026-12-31x": false} {
		if ValidUntilDay(s) != want {
			t.Fatalf("until %q", s)
		}
	}
	got, ok := CanonicalCategories([]string{"crown", "wake", "sig"})
	if !ok || strings.Join(got, ",") != "wake,sig,crown" {
		t.Fatalf("canonical %v %v", got, ok)
	}
	for _, bad := range [][]string{nil, {}, {"full"}, {"wake", "wake"}, {"wake", "nope"}} {
		if _, ok := CanonicalCategories(bad); ok {
			t.Fatalf("%v accepted", bad)
		}
	}
}
