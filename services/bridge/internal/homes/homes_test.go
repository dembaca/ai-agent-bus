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
	s := Directory()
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
	s := Directory()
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
	if got := s.List(); !reflect.DeepEqual(got, []string{"a"}) {
		t.Fatalf("after commit %v", got)
	}
}

func TestPinned(t *testing.T) {
	calls := 0
	var lookupErr error
	lookup := func(context.Context, string) (string, error) {
		calls++
		return "found-" + string(rune('0'+calls)), lookupErr
	}
	s := Pinned([]string{"a", "b"}, lookup)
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
	// a record for a: active, bound, with an id -> the record's id, no lookup
	s.Observe(rec("a", Active, true, mmID))
	if id, err := s.ChannelID(ctx, "a"); err != nil || id != mmID || calls != 2 {
		t.Fatalf("id %q err %v calls %d", id, err, calls)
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
	s := Directory()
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
	s := Directory()
	k := Sink{Set: s, Log: quiet()}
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
