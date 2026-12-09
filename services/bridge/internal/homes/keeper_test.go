package homes

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"log/slog"
	"reflect"
	"strings"
	"sync"
	"testing"
	"time"
)

type fakes struct {
	mu sync.Mutex

	events []string // every call in order, for order checks

	channels  map[string]string // name -> id that exists in Mattermost
	created   []string          // "name|display"
	added     []string          // "channel|user"
	archived  []string
	archiveEr error
	createdID string

	lines   []string // "channel|text"
	lineErr error

	reported  []string // "home|id"
	reportErr error
	people    []string

	owners   map[string]string
	accCaugh bool

	notes map[string]Note

	ended []string
}

func newFakes() *fakes {
	return &fakes{
		channels: map[string]string{}, createdID: "newchan0123456789abcdefghi", owners: map[string]string{},
		accCaugh: true, notes: map[string]Note{}, people: []string{"a1", "a2", "a3"},
	}
}

func (f *fakes) ev(format string, a ...any) {
	f.events = append(f.events, fmt.Sprintf(format, a...))
}

type fAdmin struct{ f *fakes }

func (a fAdmin) HomeChannel(_ context.Context, name string) (string, bool, error) {
	a.f.mu.Lock()
	defer a.f.mu.Unlock()
	id, ok := a.f.channels[name]
	return id, ok, nil
}
func (a fAdmin) CreatePrivateChannel(_ context.Context, name, display string) (string, error) {
	a.f.mu.Lock()
	defer a.f.mu.Unlock()
	a.f.created = append(a.f.created, name+"|"+display)
	a.f.ev("create")
	return a.f.createdID, nil
}
func (a fAdmin) AddMember(_ context.Context, ch, user string) error {
	a.f.mu.Lock()
	defer a.f.mu.Unlock()
	a.f.added = append(a.f.added, ch+"|"+user)
	a.f.ev("add %s", user)
	return nil
}
func (a fAdmin) ArchiveChannel(_ context.Context, ch string) error {
	a.f.mu.Lock()
	defer a.f.mu.Unlock()
	a.f.ev("archive")
	if a.f.archiveEr != nil {
		return a.f.archiveEr
	}
	a.f.archived = append(a.f.archived, ch)
	return nil
}

type fPoster struct{ f *fakes }

func (p fPoster) Create(_ context.Context, ch, text, _ string, _ map[string]any) (string, error) {
	p.f.mu.Lock()
	defer p.f.mu.Unlock()
	p.f.lines = append(p.f.lines, ch+"|"+text)
	return "", p.f.lineErr
}

type fLogin struct{ f *fakes }

func (l fLogin) ReportChatID(_ context.Context, home, id string) error {
	l.f.mu.Lock()
	defer l.f.mu.Unlock()
	l.f.reported = append(l.f.reported, home+"|"+id)
	l.f.ev("report")
	return l.f.reportErr
}
func (l fLogin) People(context.Context, string) ([]string, error) { return l.f.people, nil }

type fAccounts struct{ f *fakes }

func (a fAccounts) Owner(anchor string) string { return a.f.owners[anchor] }
func (a fAccounts) CaughtUp() bool             { return a.f.accCaugh }

type fNotes struct{ f *fakes }

func (n fNotes) HomeNote(_ context.Context, home string) (Note, bool, error) {
	n.f.mu.Lock()
	defer n.f.mu.Unlock()
	v, ok := n.f.notes[home]
	return v, ok, nil
}
func (n fNotes) SetHomeNote(_ context.Context, home string, v Note) error {
	n.f.mu.Lock()
	defer n.f.mu.Unlock()
	n.f.notes[home] = v
	n.f.ev("note")
	return nil
}

type fMandates struct{ f *fakes }

func (m fMandates) EndMandate(ch string) error {
	m.f.mu.Lock()
	defer m.f.mu.Unlock()
	m.f.ended = append(m.f.ended, ch)
	return nil
}

func (f *fakes) keeper(set *Set, logBuf *bytes.Buffer) *Keeper {
	var out = &bytes.Buffer{}
	if logBuf != nil {
		out = logBuf
	}
	return &Keeper{
		Set: set, Admin: fAdmin{f}, Bot: fPoster{f}, BotID: "botid", Dir: fLogin{f},
		Accounts: fAccounts{f}, Notes: fNotes{f}, Mandates: fMandates{f},
		Log: slog.New(slog.NewTextHandler(out, nil)), Every: time.Hour,
	}
}

func caught(recs ...Record) *Set {
	s := Directory(nil)
	s.Begin()
	for _, r := range recs {
		s.Observe(r)
	}
	s.Commit()
	return s
}

func bound(home, state, id string) Record { return rec(home, state, true, id) }

func TestKeeperWaitsForTheSet(t *testing.T) {
	f := newFakes()
	s := Directory(nil)
	s.Begin()
	s.Observe(bound("a", Active, ""))
	k := f.keeper(s, nil)
	k.Once(context.Background())
	if len(f.created)+len(f.notes) != 0 {
		t.Fatal("acted before the set was caught up")
	}
}

func TestKeeperMakesTheChannelOfANewHome(t *testing.T) {
	f := newFakes()
	f.owners["a1"], f.owners["a2"] = "u1", "" // a2 has no account; a3 unknown
	r := bound("web-app", Active, "")
	r.Bindings[Product] = "web-chat"
	k := f.keeper(caught(r), nil)
	k.Once(context.Background())
	if !reflect.DeepEqual(f.created, []string{"web-chat|web-app"}) {
		t.Fatalf("created %v", f.created)
	}
	if f.notes["web-app"].Made != f.createdID {
		t.Fatalf("note %+v", f.notes["web-app"])
	}
	wantAdd := []string{f.createdID + "|botid", f.createdID + "|u1"}
	if !reflect.DeepEqual(f.added, wantAdd) {
		t.Fatalf("added %v", f.added)
	}
	if !reflect.DeepEqual(f.reported, []string{"web-app|" + f.createdID}) {
		t.Fatalf("reported %v", f.reported)
	}
	// order: the made channel is noted before the first join
	noteMade, firstAdd := -1, -1
	for i, e := range f.events {
		if e == "note" && f.notes["web-app"].Made != "" && noteMade < 0 && i > 0 && f.events[i-1] == "create" {
			noteMade = i
		}
		if strings.HasPrefix(e, "add") && firstAdd < 0 {
			firstAdd = i
		}
	}
	if noteMade < 0 || noteMade > firstAdd {
		t.Fatalf("note after create not before the joins: %v", f.events)
	}
	// the record still has no chat id: a second Once reuses the channel
	k.Once(context.Background())
	if len(f.created) != 1 {
		t.Fatalf("second channel created: %v", f.created)
	}
	if len(f.reported) != 2 || len(f.added) != 4 {
		t.Fatalf("second Once: reported %v added %v", f.reported, f.added)
	}
}

func TestKeeperWaitsForTheAccounts(t *testing.T) {
	f := newFakes()
	f.accCaugh = false
	k := f.keeper(caught(bound("a", Active, "")), nil)
	k.Once(context.Background())
	if len(f.created) != 0 || len(f.reported) != 0 {
		t.Fatal("created before the accounts were read")
	}
}

func TestKeeperNeverTakesOverAChannelItDidNotMake(t *testing.T) {
	f := newFakes()
	f.channels["a"] = "existing"
	var buf bytes.Buffer
	k := f.keeper(caught(bound("a", Active, "")), &buf)
	k.Once(context.Background())
	k.Once(context.Background())
	if len(f.created) != 0 || len(f.reported) != 0 || len(f.added) != 0 {
		t.Fatalf("acted: %v %v %v", f.created, f.reported, f.added)
	}
	if n := strings.Count(buf.String(), "did not make"); n != 1 {
		t.Fatalf("warning logged %d times: %s", n, buf.String())
	}
	if !strings.Contains(buf.String(), "level=WARN") {
		t.Fatal("not a warning")
	}
}

func TestKeeperWithoutAdminTokenWarns(t *testing.T) {
	f := newFakes()
	var buf bytes.Buffer
	k := f.keeper(caught(bound("a", Active, "")), &buf)
	k.Admin = nil
	k.Once(context.Background())
	if len(f.created) != 0 || !strings.Contains(buf.String(), "CB_BRIDGE_MM_ADMIN_TOKEN_FILE") {
		t.Fatalf("log %s", buf.String())
	}
}

func TestKeeperRetriesAFailedReport(t *testing.T) {
	f := newFakes()
	f.reportErr = errors.New("login down")
	var buf bytes.Buffer
	k := f.keeper(caught(bound("a", Active, "")), &buf)
	k.Once(context.Background())
	if len(f.reported) != 1 || !strings.Contains(buf.String(), "login down") {
		t.Fatalf("reported %v log %s", f.reported, buf.String())
	}
	f.reportErr = nil
	k.Once(context.Background())
	if len(f.reported) != 2 || len(f.created) != 1 {
		t.Fatalf("reported %v created %v", f.reported, f.created)
	}
}

func TestKeeperNotesAnExistingHomeWithoutALine(t *testing.T) {
	f := newFakes()
	k := f.keeper(caught(bound("a", Active, mmID)), nil)
	k.Once(context.Background())
	if len(f.lines)+len(f.created)+len(f.ended) != 0 {
		t.Fatalf("lines %v created %v ended %v", f.lines, f.created, f.ended)
	}
	if f.notes["a"].State != Active {
		t.Fatalf("note %+v", f.notes["a"])
	}
}

func halted(home, by, why string, at int64) Record {
	r := bound(home, Halted, mmID)
	r.By, r.Why, r.At = by, why, at
	return r
}

func TestKeeperHaltLiftAndRehalt(t *testing.T) {
	f := newFakes()
	s := caught(bound("a", Active, mmID))
	k := f.keeper(s, nil)
	ctx := context.Background()
	k.Once(ctx)

	s.Observe(halted("a", "owner", "maintenance", 100))
	k.Once(ctx)
	if len(f.lines) != 1 || !strings.Contains(f.lines[0], "halted by its owner: maintenance") ||
		!strings.HasPrefix(f.lines[0], mmID+"|") {
		t.Fatalf("lines %v", f.lines)
	}
	if !reflect.DeepEqual(f.ended, []string{mmID}) {
		t.Fatalf("ended %v", f.ended)
	}
	if n := f.notes["a"]; n.State != Halted || n.At != 100 {
		t.Fatalf("note %+v", n)
	}
	k.Once(ctx)
	if len(f.lines) != 1 || len(f.ended) != 1 {
		t.Fatalf("second Once repeated: %v %v", f.lines, f.ended)
	}

	s.Observe(halted("a", "admin", "", 200))
	k.Once(ctx)
	if len(f.lines) != 2 || !strings.Contains(f.lines[1], "an administrator") {
		t.Fatalf("lines %v", f.lines)
	}

	ended := len(f.ended)
	s.Observe(bound("a", Active, mmID))
	k.Once(ctx)
	if len(f.lines) != 3 || !strings.Contains(f.lines[2], "lifted") {
		t.Fatalf("lines %v", f.lines)
	}
	if len(f.ended) != ended {
		t.Fatal("a lift ended a mandate")
	}
}

func retired(home string, at int64) Record {
	r := bound(home, Retired, mmID)
	r.By, r.At = "owner", at
	return r
}

func TestKeeperRetires(t *testing.T) {
	f := newFakes()
	s := caught(bound("a", Active, mmID))
	k := f.keeper(s, nil)
	ctx := context.Background()
	k.Once(ctx)
	s.Observe(retired("a", 5))
	k.Once(ctx)
	if !reflect.DeepEqual(f.ended, []string{mmID}) || len(f.lines) != 1 || !strings.Contains(f.lines[0], "retired") {
		t.Fatalf("ended %v lines %v", f.ended, f.lines)
	}
	if !reflect.DeepEqual(f.archived, []string{mmID}) || !f.notes["a"].Archived {
		t.Fatalf("archived %v note %+v", f.archived, f.notes["a"])
	}
	k.Once(ctx)
	if len(f.archived) != 1 {
		t.Fatalf("archived twice: %v", f.archived)
	}
}

func TestKeeperRetriesAFailedArchive(t *testing.T) {
	f := newFakes()
	f.archiveEr = errors.New("mm down")
	s := caught(retired("a", 5))
	k := f.keeper(s, nil)
	ctx := context.Background()
	k.Once(ctx)
	if len(f.archived) != 0 || f.notes["a"].Archived || len(f.lines) != 1 {
		t.Fatalf("archived %v note %+v lines %v", f.archived, f.notes["a"], f.lines)
	}
	f.archiveEr = nil
	k.Once(ctx)
	if len(f.archived) != 1 || !f.notes["a"].Archived || len(f.lines) != 1 {
		t.Fatalf("archived %v note %+v lines %v", f.archived, f.notes["a"], f.lines)
	}
}

func TestKeeperUnboundEndsTheMandateWithoutALine(t *testing.T) {
	f := newFakes()
	s := caught(bound("a", Active, mmID))
	k := f.keeper(s, nil)
	ctx := context.Background()
	k.Once(ctx)
	r := rec("a", Active, false, mmID) // bindings {}
	s.Observe(r)
	k.Once(ctx)
	if !reflect.DeepEqual(f.ended, []string{mmID}) || len(f.lines) != 0 {
		t.Fatalf("ended %v lines %v", f.ended, f.lines)
	}
}

func TestKeeperWithoutMandatesDoesNotPanic(t *testing.T) {
	f := newFakes()
	k := f.keeper(caught(halted("a", "owner", "x", 1), retired("b", 1)), nil)
	k.Mandates = nil
	k.Once(context.Background())
	if len(f.lines) != 2 {
		t.Fatalf("lines %v", f.lines)
	}
}

func TestKeeperAFailingLineStopsNothing(t *testing.T) {
	f := newFakes()
	f.lineErr = errors.New("post refused")
	var buf bytes.Buffer
	k := f.keeper(caught(halted("a", "owner", "x", 1)), &buf)
	k.Once(context.Background())
	if !reflect.DeepEqual(f.ended, []string{mmID}) || f.notes["a"].State != Halted {
		t.Fatalf("ended %v note %+v", f.ended, f.notes["a"])
	}
	if !strings.Contains(buf.String(), "post refused") {
		t.Fatalf("log %s", buf.String())
	}
}

func TestKeeperRun(t *testing.T) {
	f := newFakes()
	s := caught()
	k := f.keeper(s, nil) // Every is an hour
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { defer close(done); k.Run(ctx) }()
	s.Observe(bound("a", Active, mmID))
	deadline := time.Now().Add(5 * time.Second)
	for {
		f.mu.Lock()
		st := f.notes["a"].State
		f.mu.Unlock()
		if st == Active {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("no reaction to a change of the set")
		}
		time.Sleep(10 * time.Millisecond)
	}
	cancel()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("Run did not end")
	}
}

func TestKeeperLeavesANATSOnlyHomeAlone(t *testing.T) {
	f := newFakes()
	k := f.keeper(caught(rec("nats-only", Active, false, ""), rec("nats-halted", Halted, false, "")), nil)
	k.Once(context.Background())
	if len(f.notes)+len(f.created)+len(f.lines)+len(f.ended) != 0 {
		t.Fatalf("acted on a home never bound: notes %v created %v lines %v ended %v",
			f.notes, f.created, f.lines, f.ended)
	}
}

func TestKeeperInPinnedModeMakesNoChannel(t *testing.T) {
	f := newFakes()
	set := Pinned([]string{"pinned"}, func(context.Context, string) (string, error) {
		return "foundbyname0123456789abcde", nil
	})
	set.Begin()
	set.Observe(bound("pinned", Active, ""))
	set.Observe(bound("other", Active, ""))
	set.Commit()
	k := f.keeper(set, nil)
	k.Once(context.Background())
	if len(f.created) != 0 || len(f.reported) != 0 {
		t.Fatalf("pinned mode made %v, reported %v", f.created, f.reported)
	}
	if _, ok := f.notes["other"]; ok {
		t.Fatal("pinned mode looked after a home it does not pin")
	}
	// a pinned home's halt: its line goes to the channel found by name
	set.Observe(Record{V: 1, Channel: "pinned", State: Halted, By: "admin", At: 7,
		Bindings: map[string]string{Product: "pinned"}, ChatIDs: map[string]string{}})
	k.Once(context.Background())
	if len(f.lines) != 1 || !strings.HasPrefix(f.lines[0], "foundbyname0123456789abcde|") ||
		!reflect.DeepEqual(f.ended, []string{"foundbyname0123456789abcde"}) {
		t.Fatalf("lines %v ended %v", f.lines, f.ended)
	}
}
