package homes

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"log/slog"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"
	"unicode/utf8"

	"github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"

	"github.com/dembaca/choirbus/services/auth/internal/directory"
)

var at = time.Date(2026, 12, 9, 18, 0, 0, 0, time.UTC)

// #318, RT-6.50 step 8: the home record of each state, the bridge's subject
// and what the bridge carries.
func TestRecordOfEachState(t *testing.T) {
	now := at.Add(time.Hour)
	bound := map[string]string{"mattermost": "dev"}
	for _, c := range []struct {
		ch      directory.Channel
		want    Record
		carried bool
	}{
		{directory.Channel{Name: "dev", Bindings: bound, ChatIDs: map[string]string{"mattermost": "abcdefghijklmnopqrstuvwxyz"}},
			Record{V: 1, Channel: "dev", State: "active", Bindings: bound,
				ChatIDs: map[string]string{"mattermost": "abcdefghijklmnopqrstuvwxyz"}, IAT: now.Unix()}, true},
		{directory.Channel{Name: "dev", Bindings: bound, Halt: &directory.Halt{By: "sub-a", At: at, Why: "maintenance"}},
			Record{V: 1, Channel: "dev", State: "halted", By: "owner", Why: "maintenance", At: at.Unix(), Bindings: bound,
				ChatIDs: map[string]string{}, IAT: now.Unix()}, false},
		{directory.Channel{Name: "dev", Public: true, Bindings: bound, Halt: &directory.Halt{By: "x", Why: "old"},
			Retired: &directory.Retired{By: "sub-admin", Admin: true}},
			Record{V: 1, Channel: "dev", State: "retired", By: "admin", Public: true, Bindings: bound,
				ChatIDs: map[string]string{}, IAT: now.Unix()}, false},
		{directory.Channel{Name: "nats"},
			Record{V: 1, Channel: "nats", State: "active", Bindings: map[string]string{}, ChatIDs: map[string]string{},
				IAT: now.Unix()}, false},
	} {
		got := RecordOf(c.ch, now)
		a, _ := json.Marshal(got)
		b, _ := json.Marshal(c.want)
		if string(a) != string(b) {
			t.Errorf("record\n got %s\nwant %s", a, b)
		}
		if Carried(c.ch) != c.carried {
			t.Errorf("%s %s: carried %v", c.ch.Name, got.State, !c.carried)
		}
	}
	if s := (&Watcher{Presence: "presence"}).Subject("dev"); s != "presence.home.dev.v1" {
		t.Fatal(s)
	}
	// An unbound channel's record still names empty maps, never null.
	body, _ := json.Marshal(RecordOf(directory.Channel{Name: "x"}, now))
	var raw map[string]any
	if err := json.Unmarshal(body, &raw); err != nil || raw["bindings"] == nil || raw["chat_ids"] == nil {
		t.Fatalf("%s", body)
	}
}

type fakeSource struct {
	list    []directory.Channel
	updates chan directory.Channel
	watches int
	mu      sync.Mutex
}

func (f *fakeSource) WatchChannels(context.Context) (<-chan directory.Channel, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.watches++
	if f.watches > 1 {
		return nil, errors.New("watch refused")
	}
	return f.updates, nil
}

func (f *fakeSource) ListChannels(context.Context) ([]directory.Channel, error) { return f.list, nil }

func (f *fakeSource) watched() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.watches
}

type fakePub struct {
	mu  sync.Mutex
	got []string
	err error
}

func (p *fakePub) Publish(_ context.Context, subject string, body []byte) error {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.got = append(p.got, subject+" "+string(body))
	return p.err
}

func (p *fakePub) subjects() []string {
	p.mu.Lock()
	defer p.mu.Unlock()
	var out []string
	for _, g := range p.got {
		out = append(out, g[:slices.Index([]byte(g), ' ')])
	}
	return out
}

type fakeRooms struct {
	mu  sync.Mutex
	got []string
}

func (r *fakeRooms) EnsureBridgeHome(_ context.Context, home string) error {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.got = append(r.got, "+"+home)
	return nil
}

func (r *fakeRooms) DropBridgeHome(_ context.Context, home string) error {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.got = append(r.got, "-"+home)
	return nil
}

func (r *fakeRooms) list() []string {
	r.mu.Lock()
	defer r.mu.Unlock()
	return slices.Clone(r.got)
}

// The watcher: the full pass when the watch is up, then each write, and a
// broken watch made again; each channel's record published and its bridge
// consumer made or dropped by its state; a failed publish keeps the consumer
// step.
func TestTheWatcherFollowsTheDirectory(t *testing.T) {
	bound := map[string]string{"mattermost": "x"}
	src := &fakeSource{list: []directory.Channel{{Name: "dev", Bindings: bound}, {Name: "nats"}},
		updates: make(chan directory.Channel)}
	pub, rooms := &fakePub{}, &fakeRooms{}
	w := &Watcher{Source: src, Pub: pub, Rooms: rooms, Presence: "presence", Log: slog.New(slog.DiscardHandler),
		Now: func() time.Time { return at }, Every: time.Hour, Retry: 10 * time.Millisecond}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { defer close(done); w.Run(ctx) }()
	src.updates <- directory.Channel{Name: "dev", Bindings: bound, Halt: &directory.Halt{By: "sub-a"}}
	src.updates <- directory.Channel{Name: "dev", Bindings: bound} // the lift
	close(src.updates)                                             // the watch breaks: made again (refused here)
	// Both: the four room steps, and the watch made again after Retry. The
	// fourth step can come before the second watch, so waiting for the steps
	// alone ended the test too early (the release suite's run on #758).
	deadline := time.Now().Add(5 * time.Second)
	for (len(rooms.list()) < 4 || src.watched() < 2) && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}
	cancel()
	<-done
	if got, want := rooms.list(), []string{"+dev", "-nats", "-dev", "+dev"}; !slices.Equal(got, want) {
		t.Fatalf("rooms %v, want %v", got, want)
	}
	if got, want := pub.subjects(), []string{"presence.home.dev.v1", "presence.home.nats.v1", "presence.home.dev.v1",
		"presence.home.dev.v1"}; !slices.Equal(got, want) {
		t.Fatalf("published %v, want %v", got, want)
	}
	src.mu.Lock()
	defer src.mu.Unlock()
	if src.watches < 2 {
		t.Fatalf("the broken watch was not made again (%d)", src.watches)
	}

	// A publish that fails is a warning; the consumer is still kept.
	pub2, rooms2 := &fakePub{err: errors.New("no right")}, &fakeRooms{}
	(&Watcher{Source: src, Pub: pub2, Rooms: rooms2, Presence: "presence", Log: slog.New(slog.DiscardHandler)}).
		Apply(context.Background(), directory.Channel{Name: "dev", Bindings: bound})
	if !slices.Equal(rooms2.list(), []string{"+dev"}) {
		t.Fatalf("%v", rooms2.list())
	}
}

type fakeDir struct {
	members directory.HomeMembers
	err     error
	set     []string
}

func (d *fakeDir) MembersOf(_ context.Context, name, product string) (directory.HomeMembers, error) {
	if d.err != nil {
		return directory.HomeMembers{}, d.err
	}
	return d.members, nil
}

func (d *fakeDir) SetChatID(_ context.Context, name, product, id string) error {
	if d.err != nil {
		return d.err
	}
	d.set = append(d.set, name+" "+product+" "+id)
	return nil
}

// #318: the bridge's two requests, answered on its reply subject; a refusal by
// a fixed word, never the directory's own text.
func TestTheBridgesRequestsAreAnswered(t *testing.T) {
	srv, err := server.NewServer(&server.Options{Host: "127.0.0.1", Port: -1, NoLog: true, NoSigs: true})
	if err != nil {
		t.Fatal(err)
	}
	go srv.Start()
	if !srv.ReadyForConnections(5 * time.Second) {
		t.Fatal("nats-server not ready")
	}
	t.Cleanup(srv.Shutdown)
	nc, err := nats.Connect(srv.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	dir := &fakeDir{members: directory.HomeMembers{Owner: "ann", Members: []string{"ann", "bob"}}}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go func() { _ = (&Server{Dir: dir, Log: slog.New(slog.DiscardHandler)}).Serve(ctx, nc) }()
	asker, err := nats.Connect(srv.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(asker.Close)
	ask := func(subject, body string, out any) {
		t.Helper()
		var m *nats.Msg
		var err error
		for range 50 { // until the server's subscriptions are up
			if m, err = asker.Request(subject, []byte(body), 200*time.Millisecond); err == nil {
				break
			}
		}
		if err != nil {
			t.Fatalf("%s: %v", subject, err)
		}
		if err := json.Unmarshal(m.Data, out); err != nil {
			t.Fatalf("%s: %s", subject, m.Data)
		}
	}
	var mem Members
	ask("bridge.members.mattermost.dev", "{}", &mem)
	if mem.V != 1 || mem.Channel != "dev" || mem.Owner != "ann" || !slices.Equal(mem.Members, []string{"ann", "bob"}) {
		t.Fatalf("members %+v", mem)
	}
	var a Answer
	ask("bridge.chatid.mattermost.dev", `{"v":1,"id":"abcdefghijklmnopqrstuvwxyz"}`, &a)
	if !a.OK || a.Error != "" || !slices.Equal(dir.set, []string{"dev mattermost abcdefghijklmnopqrstuvwxyz"}) {
		t.Fatalf("chat id %+v %v", a, dir.set)
	}
	a = Answer{}
	ask("bridge.chatid.mattermost.dev", `{"v":2,"id":"x"}`, &a)
	if a.OK || a.Error != "not a v1 chat id request" {
		t.Fatalf("v2: %+v", a)
	}
	a = Answer{}
	ask("bridge.chatid.mattermost.dev", `{"v":1,"id":"`+string(make([]byte, 300))+`"}`, &a)
	if a.Error != "request too large" {
		t.Fatalf("large: %+v", a)
	}
	dir.err = errors.New("kv: some internal text")
	a = Answer{}
	ask("bridge.members.mattermost.dev", "{}", &a)
	if a.Error != "unavailable" {
		t.Fatalf("internal: %+v", a)
	}
	dir.err = directory.ErrChatIDSet
	a = Answer{}
	ask("bridge.chatid.mattermost.dev", `{"v":1,"id":"zyxwvutsrqponmlkjihgfedcba"}`, &a)
	if a.Error != "already set" {
		t.Fatalf("set: %+v", a)
	}
}

// The reason is cut to the 200 characters a host's strict reader takes, and the
// record never exceeds PRESENCE's 4096 bytes: the reason goes first, and a
// record still too large is not published.
func TestTheHomeRecordFitsItsReaders(t *testing.T) {
	long := strings.Repeat("ü", 300)
	r := RecordOf(directory.Channel{Name: "dev", Halt: &directory.Halt{By: "sub-a", Why: long}}, at)
	if utf8.RuneCountInString(r.Why) != directory.MaxWhy {
		t.Fatalf("why of %d characters", utf8.RuneCountInString(r.Why))
	}
	body, err := encodeRecord(Record{V: 1, Channel: "dev", Why: strings.Repeat("x", 5000), Bindings: map[string]string{}})
	if err != nil || len(body) > MaxRecord || strings.Contains(string(body), "xxx") {
		t.Fatalf("%d bytes, %v", len(body), err)
	}
	if _, err := encodeRecord(Record{V: 1, Channel: "dev", Bindings: map[string]string{"mattermost": strings.Repeat("b", 5000)}}); !errors.Is(err, errTooLarge) {
		t.Fatalf("an oversized record: %v", err)
	}
}

// ADR-029: the settings are in the record with who set them, in the units the
// bridge reads (Unix milliseconds), and a record with all three at their
// maximum fits PRESENCE's 4096 bytes whole.
func TestRecordCarriesTheAgentSettings(t *testing.T) {
	if r := RecordOf(directory.Channel{Name: "dev"}, at); r.Agents != nil {
		t.Fatalf("agents without any: %+v", r.Agents)
	}
	if b, _ := json.Marshal(RecordOf(directory.Channel{Name: "dev", Agents: &directory.Agents{}}, at)); strings.Contains(string(b), "agents") {
		t.Fatalf("an empty set is written: %s", b)
	}
	set := directory.Setter{By: "carol", ByAnchor: "carol-anchor", At: at}
	until := at.Add(time.Hour)
	c := directory.Channel{Name: "dev", Agents: &directory.Agents{AskMode: "coordinator", AskModeBy: &set,
		Mandate: &directory.Mandate{Home: "ops", Until: "2026-12-31", Note: "n", Setter: set},
		Debug:   &directory.Debug{Categories: []string{"wake", "crown"}, Until: until, Setter: set}}}
	a := RecordOf(c, at).Agents
	if a == nil || a.AskMode.Mode != "coordinator" || a.AskMode.By != "carol" || a.AskMode.ByAnchor != "carol-anchor" || a.AskMode.At != at.UnixMilli() ||
		a.Mandate.Home != "ops" || a.Mandate.Until != "2026-12-31" || a.Mandate.Note != "n" || a.Mandate.At != at.UnixMilli() ||
		a.Debug.UntilMs != until.UnixMilli() || a.Debug.At != at.UnixMilli() || a.Debug.By != "carol" || len(a.Debug.Categories) != 2 {
		t.Fatalf("agents %+v", a)
	}
}

func TestARecordWithAllAgentSettingsAtTheirMaximumFits(t *testing.T) {
	name, user := strings.Repeat("h", 64), strings.Repeat("u", 64)
	for _, note := range []string{strings.Repeat("<", directory.MaxNote), strings.Repeat("\U0001F451", directory.MaxNote)} {
		set := directory.Setter{By: user, ByAnchor: user, At: at}
		c := directory.Channel{Name: name, Public: true,
			Bindings: map[string]string{"mattermost": name}, ChatIDs: map[string]string{"mattermost": "abcdefghijklmnopqrstuvwxyz"},
			Halt: &directory.Halt{By: "sub-a", At: at, Why: strings.Repeat("<", directory.MaxWhy)},
			Agents: &directory.Agents{AskMode: "coordinator", AskModeBy: &set,
				Mandate: &directory.Mandate{Home: name, Until: "2026-12-31", Note: note, Setter: set},
				Debug:   &directory.Debug{Categories: directory.DebugCategories, Until: at.Add(24 * time.Hour), Setter: set}}}
		body, err := encodeRecord(RecordOf(c, at))
		if err != nil || len(body) > MaxRecord {
			t.Fatalf("%d bytes, %v", len(body), err)
		}
		wantNote, _ := json.Marshal(note)
		// the reason (also at its maximum) may go first; the note stays
		if !strings.Contains(string(body), `"note":`+string(wantNote)) {
			t.Fatalf("the note was dropped at %d bytes", len(body))
		}
	}
}

// When even that is too large the note goes after the reason, and the rest of
// the settings stay.
func TestTheNoteGoesAfterTheReason(t *testing.T) {
	set := directory.Setter{By: "carol", ByAnchor: "carol", At: at}
	r := RecordOf(directory.Channel{Name: "dev", Bindings: map[string]string{"mattermost": strings.Repeat("b", 3700)},
		Agents: &directory.Agents{Mandate: &directory.Mandate{Home: "ops", Note: strings.Repeat("n", 200), Setter: set}}}, at)
	body, err := encodeRecord(r)
	if err != nil || len(body) > MaxRecord || strings.Contains(string(body), "nnn") || !strings.Contains(string(body), `"home":"ops"`) {
		t.Fatalf("%d bytes, %v", len(body), err)
	}
	if r.Agents.Mandate.Note == "" {
		t.Fatal("the caller's record was changed")
	}
}

// updateHomeRecord rewrites the bridge's fixture of a home record with agent
// settings from this test, the one way it changes.
var updateHomeRecord = flag.Bool("update-home-record", false,
	"rewrite services/bridge/internal/homes/testdata/home_record_agents.json")

// ADR-029: the bridge reads the record exactly as this service writes it; its
// test (services/bridge/internal/homes) decodes the same file.
func TestTheHomeRecordWithAgentsIsTheBridgesFixture(t *testing.T) {
	set := directory.Setter{By: "carol", ByAnchor: "carol.x", At: at}
	c := directory.Channel{Name: "web-app", Bindings: map[string]string{"mattermost": "web-app"},
		ChatIDs: map[string]string{"mattermost": "abcdefghij0123456789abcdef"},
		Agents: &directory.Agents{AskMode: "coordinator", AskModeBy: &set,
			Mandate: &directory.Mandate{Home: "ops", Until: "2026-12-31", Note: "ship it", Setter: set},
			Debug:   &directory.Debug{Categories: []string{"wake", "crown"}, Until: at.Add(time.Hour), Setter: set}}}
	body, err := encodeRecord(RecordOf(c, at))
	if err != nil {
		t.Fatal(err)
	}
	path := filepath.Join("..", "..", "..", "bridge", "internal", "homes", "testdata", "home_record_agents.json")
	if *updateHomeRecord {
		if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, append(body, '\n'), 0o644); err != nil {
			t.Fatal(err)
		}
		return
	}
	want, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("%v (go test ./internal/homes -run TestTheHomeRecordWithAgentsIsTheBridgesFixture -update-home-record)", err)
	}
	if got := strings.TrimSpace(string(want)); got != string(body) {
		t.Fatalf("the bridge's fixture differs:\n this service %s\n the fixture  %s", body, got)
	}
}
