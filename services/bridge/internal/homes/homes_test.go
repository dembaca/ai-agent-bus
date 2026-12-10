package homes

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"reflect"
	"strings"
	"testing"
	"time"
)

const mmID = "abcdefghij0123456789abcdef" // 26 lower-case letters and digits

func quiet() *slog.Logger { return slog.New(slog.NewTextHandler(io.Discard, nil)) }

func rec(channel, state string, bound bool, id string) Record {
	r := Record{V: 1, Channel: channel, State: state, Bindings: map[string]string{}, ChatIDs: map[string]string{}}
	if bound {
		r.Bindings[Product] = channel
	}
	if id != "" {
		r.ChatIDs[Product] = id
	}
	return r
}

func TestSubject(t *testing.T) {
	if ch, ok := Subject("presence.home.web-app.v1"); !ok || ch != "web-app" {
		t.Fatalf("got %q %v", ch, ok)
	}
	for _, s := range []string{
		"other.home.web-app.v1", "presence.home.web-app.v2", "presence.home.web.app.v1",
		"presence.home.Web.v1", "presence.home.-web.v1", "presence.home.v1",
	} {
		if ch, ok := Subject(s); ok {
			t.Errorf("%q accepted as %q", s, ch)
		}
	}
}

func TestDecode(t *testing.T) {
	good := `{"v":1,"channel":"web-app","state":"active","bindings":{"mattermost":"web-app"},"chat_ids":{"mattermost":"` + mmID + `"},"by":"","why":"","at":0,"public":false,"iat":1765300000}`
	r, err := Decode([]byte(good), "web-app")
	if err != nil {
		t.Fatal(err)
	}
	if !r.Bound() || r.ChatID() != mmID || r.ChatName() != "web-app" || r.IAT != 1765300000 {
		t.Fatalf("record %+v", r)
	}
	bad := map[string]struct{ data, channel string }{
		"v 2":           {strings.Replace(good, `"v":1`, `"v":2`, 1), "web-app"},
		"other channel": {good, "other"},
		"state":         {strings.Replace(good, `"active"`, `"gone"`, 1), "web-app"},
		"short id":      {strings.Replace(good, mmID, "abc", 1), "web-app"},
		"upper id":      {strings.Replace(good, mmID, strings.ToUpper(mmID), 1), "web-app"},
		"not json":      {"nope", "web-app"},
	}
	for name, c := range bad {
		if _, err := Decode([]byte(c.data), c.channel); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
}

func TestDirectory(t *testing.T) {
	s := Directory(nil)
	if len(s.List()) != 0 || s.CaughtUp() || s.IsPinned() {
		t.Fatal("not empty at the start")
	}
	s.Begin()
	s.Observe(rec("a", Active, true, mmID))
	s.Observe(rec("noid", Active, true, ""))
	s.Observe(rec("halted", Halted, true, mmID))
	s.Observe(rec("retired", Retired, true, mmID))
	s.Observe(rec("unbound", Active, false, mmID))
	s.Commit()
	if got := s.List(); !reflect.DeepEqual(got, []string{"a"}) {
		t.Fatalf("List %v", got)
	}
	if !s.Has("a") || s.Has("noid") || s.Has("halted") || s.Has("retired") || s.Has("unbound") {
		t.Fatal("Has")
	}
	if !s.CaughtUp() {
		t.Fatal("not caught up")
	}
	id, err := s.ChannelID(context.Background(), "a")
	if err != nil || id != mmID {
		t.Fatalf("ChannelID %q %v", id, err)
	}
	for _, h := range []string{"noid", "halted", "retired", "unbound", "nobody"} {
		if _, err := s.ChannelID(context.Background(), h); err == nil {
			t.Errorf("ChannelID of %s: no error", h)
		}
	}
	if _, ok := s.Record("halted"); !ok {
		t.Error("Record of halted")
	}
	if len(s.Records()) != 5 {
		t.Errorf("Records %d", len(s.Records()))
	}
}

func TestReplayKeepsTheSetUntilCommit(t *testing.T) {
	s := Directory(nil)
	s.Begin()
	s.Observe(rec("a", Active, true, mmID))
	s.Observe(rec("b", Active, true, mmID))
	s.Commit()
	if got := s.List(); !reflect.DeepEqual(got, []string{"a", "b"}) {
		t.Fatalf("List %v", got)
	}
	s.Begin()
	s.Observe(rec("a", Active, true, mmID))
	if got := s.List(); !reflect.DeepEqual(got, []string{"a", "b"}) {
		t.Fatalf("during replay %v", got)
	}
	s.Commit()
	// merged, never dropped: a record aged out of the stream keeps its home
	if got := s.List(); !reflect.DeepEqual(got, []string{"a", "b"}) {
		t.Fatalf("after commit %v", got)
	}
	s.Begin()
	s.Observe(rec("b", Halted, true, mmID))
	s.Commit()
	if got := s.List(); !reflect.DeepEqual(got, []string{"a"}) {
		t.Fatalf("after a replay naming b halted %v", got)
	}
}

func TestPinned(t *testing.T) {
	calls := 0
	var lookupErr error
	answer := ""
	lookup := func(context.Context, string) (string, error) {
		calls++
		if answer != "" {
			return answer, lookupErr
		}
		return "found-" + string(rune('0'+calls)), lookupErr
	}
	s := Pinned([]string{"a", "b"}, lookup)
	if len(s.List()) != 0 {
		t.Fatalf("carried before the records were read: %v", s.List())
	}
	s.Begin()
	s.Commit()
	if !s.IsPinned() || !reflect.DeepEqual(s.List(), []string{"a", "b"}) {
		t.Fatalf("List %v", s.List())
	}
	ctx := context.Background()
	lookupErr = errors.New("boom")
	if _, err := s.ChannelID(ctx, "a"); err == nil || calls != 1 {
		t.Fatalf("err %v calls %d", err, calls)
	}
	lookupErr = nil
	id1, err := s.ChannelID(ctx, "a")
	if err != nil || calls != 2 {
		t.Fatalf("id %q err %v calls %d (error must not be cached)", id1, err, calls)
	}
	id2, _ := s.ChannelID(ctx, "a")
	if id2 != id1 || calls != 2 {
		t.Fatalf("not cached: %q %q calls %d", id1, id2, calls)
	}
	// a record for a: active, bound, with an id -> the record's id, checked once
	// against the channel of the binding's name
	s.Observe(rec("a", Active, true, mmID))
	if _, err := s.ChannelID(ctx, "a"); err == nil || calls != 3 {
		t.Fatalf("a mismatching id passed: err %v calls %d", err, calls)
	}
	answer = mmID
	if id, err := s.ChannelID(ctx, "a"); err != nil || id != mmID || calls != 4 {
		t.Fatalf("id %q err %v calls %d", id, err, calls)
	}
	if id, err := s.ChannelID(ctx, "a"); err != nil || id != mmID || calls != 4 {
		t.Fatalf("the check not kept: id %q err %v calls %d", id, err, calls)
	}
	// halted takes a away
	s.Observe(rec("a", Halted, true, mmID))
	if s.Has("a") || !reflect.DeepEqual(s.List(), []string{"b"}) {
		t.Fatalf("List %v", s.List())
	}
	// a home not pinned is not added
	s.Observe(rec("c", Active, true, mmID))
	if s.Has("c") || !reflect.DeepEqual(s.List(), []string{"b"}) {
		t.Fatalf("List %v", s.List())
	}
}

func TestFixedAndNil(t *testing.T) {
	s := Fixed("x")
	if !s.Has("x") {
		t.Fatal("Has")
	}
	if _, err := s.ChannelID(context.Background(), "x"); err == nil {
		t.Fatal("ChannelID without lookup: no error")
	}
	var n *Set
	if n.List() != nil || n.Has("x") || n.CaughtUp() || n.IsPinned() {
		t.Fatal("nil set carries something")
	}
	if _, err := n.ChannelID(context.Background(), "x"); err == nil {
		t.Fatal("nil ChannelID: no error")
	}
}

func signalled(c <-chan struct{}) bool {
	select {
	case <-c:
		return true
	case <-time.After(20 * time.Millisecond):
		return false
	}
}

func TestWatch(t *testing.T) {
	s := Directory(nil)
	w := s.Watch()
	s.Begin()
	s.Observe(rec("a", Active, true, mmID))
	if signalled(w) {
		t.Fatal("signalled by an Observe inside a replay")
	}
	s.Commit()
	if !signalled(w) {
		t.Fatal("not signalled by Commit")
	}
	s.Observe(rec("b", Active, true, mmID))
	if !signalled(w) {
		t.Fatal("not signalled by an Observe outside a replay")
	}
}

func TestSinkTake(t *testing.T) {
	s := Directory(nil)
	k := Sink{Set: s, Log: quiet()}
	s.Begin()
	s.Commit()
	good := `{"v":1,"channel":"a","state":"active","bindings":{"mattermost":"a"},"chat_ids":{"mattermost":"` + mmID + `"}}`
	k.Take("presence.home.a.v1", []byte(good), time.Now())
	if !s.Has("a") {
		t.Fatal("a not carried")
	}
	k.Take("presence.other.a.v1", []byte("junk"), time.Now())
	if !s.Has("a") {
		t.Fatal("a foreign subject changed the set")
	}
	k.Take("presence.home.a.v1", []byte("junk"), time.Now())
	if s.Has("a") {
		t.Fatal("a still carried on a record that does not decode")
	}
	if _, ok := s.Record("a"); ok {
		t.Fatal("record kept")
	}
}

func TestDecodeIsStrict(t *testing.T) {
	good := `{"v":1,"channel":"a","state":"halted","by":"owner","why":"w","at":5,"public":false,` +
		`"bindings":{"mattermost":"a"},"chat_ids":{},"iat":9}`
	if _, err := Decode([]byte(good), "a"); err != nil {
		t.Fatal(err)
	}
	for name, data := range map[string]string{
		"unknown key":   strings.Replace(good, `"iat":9`, `"iat":9,"extra":1`, 1),
		"key's case":    strings.Replace(good, `"state"`, `"State"`, 1),
		"by":            strings.Replace(good, `"owner"`, `"someone"`, 1),
		"long why":      strings.Replace(good, `"why":"w"`, `"why":"`+strings.Repeat("x", 201)+`"`, 1),
		"negative at":   strings.Replace(good, `"at":5`, `"at":-1`, 1),
		"wrong type":    strings.Replace(good, `"at":5`, `"at":"5"`, 1),
		"not an object": `[1]`,
	} {
		if _, err := Decode([]byte(data), "a"); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
	if _, err := Decode([]byte(strings.Replace(good, `"why":"w"`, `"why":"`+strings.Repeat("ä", 200)+`"`, 1)), "a"); err != nil {
		t.Errorf("200 characters refused: %v", err)
	}
}

func TestPinnedHomeStaysHaltedOnAnUnreadableRecord(t *testing.T) {
	s := Pinned([]string{"a"}, nil)
	k := Sink{Set: s, Log: quiet()}
	s.Begin()
	s.Observe(rec("a", Halted, true, ""))
	s.Commit()
	if s.Has("a") {
		t.Fatal("a halted pinned home carried")
	}
	k.Take("presence.home.a.v1", []byte(`{"v":2}`), time.Now())
	if s.Has("a") {
		t.Fatal("an unreadable record brought a halted pinned home back")
	}
	k.Take("presence.home.a.v1", []byte(`{"v":1,"channel":"a","state":"active","by":"","why":"","at":0,`+
		`"public":false,"bindings":{"mattermost":"a"},"chat_ids":{},"iat":1}`), time.Now())
	if !s.Has("a") {
		t.Fatal("a readable active record does not carry the pinned home again")
	}
}

func TestNothingCarriedBeforeTheRecordsAndNeverAReservedName(t *testing.T) {
	s := Pinned([]string{"a", "presence"}, nil)
	if s.Has("a") || len(s.List()) != 0 {
		t.Fatal("a pinned home carried before the records were read")
	}
	s.Begin()
	s.Commit()
	if !s.Has("a") || s.Has("presence") || !reflect.DeepEqual(s.List(), []string{"a"}) {
		t.Fatalf("List %v", s.List())
	}
	d := Directory(nil)
	d.Begin()
	d.Observe(rec("presence", Active, true, mmID))
	d.Commit()
	if d.Has("presence") {
		t.Fatal("a home named presence carried")
	}
}
