package directory

import (
	"context"
	"errors"
	"slices"
	"testing"
	"time"
)

// RT-6.50 step 8: of the channels asked, the halted or retired ones the
// identity would read, in the order asked; a retirement wins over a halt, and a
// closed channel the identity is no member of is never named.
func TestClosedHomesNamesOnlyTheReadersClosedHomes(t *testing.T) {
	s, _ := open(t)
	at := time.Date(2026, 12, 9, 18, 0, 0, 0, time.UTC)
	for _, c := range []Channel{
		{Name: "halted", Members: []string{"sub-bob"}, Halt: &Halt{By: "sub-a", Admin: true, At: at, Why: "why"}},
		{Name: "open", Members: []string{"sub-bob"}},
		{Name: "both", Public: true, Halt: &Halt{By: "sub-a", Why: "old"}, Retired: &Retired{By: "sub-a", At: at}},
		{Name: "secret", Members: []string{"sub-a"}, Halt: &Halt{By: "sub-a", Why: "not bob's"}},
	} {
		if _, err := s.PutChannel(ctx(t), c, 0); err != nil {
			t.Fatal(err)
		}
	}
	got, err := s.ClosedHomes(ctx(t), "sub-bob", []string{"both", "open", "secret", "unknown", "Bad.Name", "halted"})
	if err != nil {
		t.Fatal(err)
	}
	want := []ClosedHome{
		{Channel: "both", Retired: true, At: at},
		{Channel: "halted", Admin: true, Why: "why", At: at},
	}
	if len(got) != len(want) {
		t.Fatalf("%+v", got)
	}
	for i := range want {
		if got[i].Channel != want[i].Channel || got[i].Retired != want[i].Retired || got[i].Admin != want[i].Admin ||
			got[i].Why != want[i].Why || !got[i].At.Equal(want[i].At) {
			t.Fatalf("%d: %+v, want %+v", i, got[i], want[i])
		}
	}
	if st, by, sec := got[0].Words(); st != "retired" || by != "owner" || sec != at.Unix() {
		t.Fatalf("words of the retired: %s %s %d", st, by, sec)
	}
	if st, by, _ := got[1].Words(); st != "halted" || by != "admin" {
		t.Fatalf("words of the halted: %s %s", st, by)
	}
	if _, _, sec := (ClosedHome{}).Words(); sec != 0 {
		t.Fatalf("no time is 0, not %d", sec)
	}
}

// #318: the bridge's chat id is written once, with a compare-and-set, only for
// a bound channel that is not retired and has none; the same id again is no
// change, another one is refused.
func TestSetChatIDWritesOnce(t *testing.T) {
	s, _ := open(t)
	const id, other = "abcdefghijklmnopqrstuvwxyz", "zyxwvutsrqponmlkjihgfedcba"
	for _, c := range []Channel{
		{Name: "bound", Bindings: map[string]string{"mattermost": "bound"}},
		{Name: "nats", Members: []string{"sub-a"}},
		{Name: "retired", Bindings: map[string]string{"mattermost": "retired"}, Retired: &Retired{By: "sub-a"}},
	} {
		if _, err := s.PutChannel(ctx(t), c, 0); err != nil {
			t.Fatal(err)
		}
	}
	for _, c := range []struct {
		name, product, id string
		want              error
	}{
		{"bound", "slack", id, ErrBadChatID},
		{"bound", "mattermost", "short", ErrBadChatID},
		{"missing", "mattermost", id, ErrNoChannel},
		{"nats", "mattermost", id, ErrNotBound},
		{"retired", "mattermost", id, ErrRetired},
		{"bound", "mattermost", id, nil},
		{"bound", "mattermost", id, nil}, // the same again
		{"bound", "mattermost", other, ErrChatIDSet},
	} {
		if err := s.SetChatID(ctx(t), c.name, c.product, c.id); !errors.Is(err, c.want) {
			t.Fatalf("%s %s %s: %v, want %v", c.name, c.product, c.id, err, c.want)
		}
	}
	got, _, _, err := s.Channel(ctx(t), "bound")
	if err != nil || got.ChatIDs["mattermost"] != id {
		t.Fatalf("%+v %v", got, err)
	}
}

// #318: a bound home's people as anchors, the owner apart; a member without an
// identity is left out, and an unbound channel answers none.
func TestMembersOfNamesAnchors(t *testing.T) {
	s, _ := open(t)
	for _, l := range [][2]string{{"sub-ann", "ann"}, {"sub-bob", "bob"}} {
		if _, err := s.Login(ctx(t), l[0], l[1], l[1]); err != nil {
			t.Fatal(err)
		}
	}
	for _, c := range []Channel{
		{Name: "dev", Owner: "sub-ann", Members: []string{"sub-ann", "sub-bob", "sub-unknown"}, Bindings: map[string]string{"mattermost": "dev"}},
		{Name: "nats", Owner: "sub-ann", Members: []string{"sub-ann"}},
	} {
		if _, err := s.PutChannel(ctx(t), c, 0); err != nil {
			t.Fatal(err)
		}
	}
	got, err := s.MembersOf(ctx(t), "dev", "mattermost")
	if err != nil || got.Owner != "ann" || !slices.Equal(got.Members, []string{"ann", "bob"}) {
		t.Fatalf("%+v %v", got, err)
	}
	if _, err := s.MembersOf(ctx(t), "nats", "mattermost"); !errors.Is(err, ErrNotBound) {
		t.Fatalf("unbound: %v", err)
	}
	if _, err := s.MembersOf(ctx(t), "none", "mattermost"); !errors.Is(err, ErrNoChannel) {
		t.Fatalf("missing: %v", err)
	}
}

// RT-6.50 step 8: the watch sends each channel record written after it began,
// none from before, and closes when its context ends.
func TestWatchChannelsSendsEachWrite(t *testing.T) {
	s, _ := open(t)
	if _, err := s.PutChannel(ctx(t), Channel{Name: "before"}, 0); err != nil {
		t.Fatal(err)
	}
	wctx, cancel := context.WithCancel(context.Background())
	updates, err := s.WatchChannels(wctx)
	if err != nil {
		t.Fatal(err)
	}
	rev, err := s.PutChannel(ctx(t), Channel{Name: "dev"}, 0)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := s.PutChannel(ctx(t), Channel{Name: "dev", Halt: &Halt{By: "sub-a"}}, rev); err != nil {
		t.Fatal(err)
	}
	for i, want := range []bool{false, true} {
		select {
		case c := <-updates:
			if c.Name != "dev" || (c.Halt != nil) != want {
				t.Fatalf("update %d: %+v", i, c)
			}
		case <-time.After(5 * time.Second):
			t.Fatalf("update %d did not come", i)
		}
	}
	cancel()
	select {
	case _, ok := <-updates:
		for ok {
			_, ok = <-updates
		}
	case <-time.After(5 * time.Second):
		t.Fatal("the watch did not end with its context")
	}
}
