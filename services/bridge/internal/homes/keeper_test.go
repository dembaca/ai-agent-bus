// The keeper of the directory's homes in Mattermost: RT-6.50 steps 2 and 8 (#318).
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

	channels  map[string]ChannelFacts // name -> the channel that exists in Mattermost
	created   []string                // "name|display"
	purposes  []string                // the purpose of each create
	added     []string                // "channel|user", the adds that went through
	addErr    map[string]error        // user -> the add fails
	archived  []string
	archiveEr error
	createdID string

	lines   []string // "channel|text"
	lineErr error

	reported  []string // "home|id"
	reportErr error
	people    []string

	owners   map[string]string
	bound    map[string]string // uid -> the anchor its account is bound to (as oidc, auth data = uid)
	persons  map[string]PersonFacts
	accCaugh bool
	caughtQ  []bool // the first answers of Accounts.CaughtUp, then accCaugh

	notes    map[string]Note
	failMade bool // the next write of a note that sets Made fails
	ended    []string
	endErr   error
}

func newFakes() *fakes {
	return &fakes{
		channels: map[string]ChannelFacts{}, createdID: "newchan0123456789abcdefghi", owners: map[string]string{},
		bound: map[string]string{}, persons: map[string]PersonFacts{}, addErr: map[string]error{},
		accCaugh: true, notes: map[string]Note{}, people: []string{"a1", "a2", "a3"},
	}
}

// own gives an anchor a Mattermost account bound to it.
func (f *fakes) own(anchor, uid string) {
	f.owners[anchor] = uid
	f.bound[uid] = anchor
}

func (f *fakes) ev(format string, a ...any) {
	f.events = append(f.events, fmt.Sprintf(format, a...))
}

func (f *fakes) index(event string) int {
	for i, e := range f.events {
		if e == event {
			return i
		}
	}
	return -1
}

type fAdmin struct{ f *fakes }

func (a fAdmin) HomeChannel(_ context.Context, name string) (ChannelFacts, bool, error) {
	a.f.mu.Lock()
	defer a.f.mu.Unlock()
	c, ok := a.f.channels[name]
	return c, ok, nil
}
func (a fAdmin) CreatePrivateChannel(_ context.Context, name, display, purpose string) (string, error) {
	a.f.mu.Lock()
	defer a.f.mu.Unlock()
	a.f.created = append(a.f.created, name+"|"+display)
	a.f.purposes = append(a.f.purposes, purpose)
	a.f.channels[name] = ChannelFacts{ID: a.f.createdID, Purpose: purpose}
	a.f.ev("create")
	return a.f.createdID, nil
}
func (a fAdmin) AddMember(_ context.Context, ch, user string) error {
	a.f.mu.Lock()
	defer a.f.mu.Unlock()
	a.f.ev("add %s", user)
	if err := a.f.addErr[user]; err != nil {
		return err
	}
	a.f.added = append(a.f.added, ch+"|"+user)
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
func (a fAdmin) Person(_ context.Context, uid string) (PersonFacts, error) {
	a.f.mu.Lock()
	defer a.f.mu.Unlock()
	if p, ok := a.f.persons[uid]; ok {
		return p, nil
	}
	return PersonFacts{AuthService: "oidc", AuthData: uid, InTeam: true}, nil
}

type fPoster struct{ f *fakes }

func (p fPoster) Create(_ context.Context, ch, text, _ string, _ map[string]any) (string, error) {
	p.f.mu.Lock()
	defer p.f.mu.Unlock()
	p.f.lines = append(p.f.lines, ch+"|"+text)
	p.f.ev("line")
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
func (a fAccounts) Bound(uid, authService, authData string) string {
	if authService == "oidc" && authData == uid {
		return a.f.bound[uid]
	}
	return ""
}
func (a fAccounts) CaughtUp() bool {
	if len(a.f.caughtQ) > 0 {
		v := a.f.caughtQ[0]
		a.f.caughtQ = a.f.caughtQ[1:]
		return v
	}
	return a.f.accCaugh
}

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
	if n.f.failMade && v.Made != "" && n.f.notes[home].Made == "" {
		n.f.failMade = false
		n.f.ev("note-failed")
		return errors.New("kv down")
	}
	n.f.notes[home] = v
	if v.Intent != "" && v.Made == "" {
		n.f.ev("note-intent")
	} else {
		n.f.ev("note")
	}
	return nil
}

type fMandates struct{ f *fakes }

func (m fMandates) EndMandate(ch string) error {
	m.f.mu.Lock()
	defer m.f.mu.Unlock()
	m.f.ev("end")
	if m.f.endErr != nil {
		return m.f.endErr
	}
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
	f.own("a1", "u1") // a2 has no account; a3 unknown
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
	f.channels["a"] = ChannelFacts{ID: "existing", Purpose: "somebody's own"}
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
	if len(f.lines) != 1 || !strings.Contains(f.lines[0], "halted by its owner: `maintenance`") ||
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
	f.channels["a"] = ChannelFacts{ID: mmID}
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
	f.channels["a"] = ChannelFacts{ID: mmID}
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

func at(t0 time.Time, d time.Duration) func() time.Time { return func() time.Time { return t0.Add(d) } }

func TestKeeperDroppedBindingOfAForeignHomeEndsItsMandate(t *testing.T) {
	f := newFakes()
	s := caught(bound("a", Active, mmID))
	k := f.keeper(s, nil)
	ctx := context.Background()
	k.Once(ctx)
	if f.notes["a"].Channel != mmID {
		t.Fatalf("the note did not remember the channel: %+v", f.notes["a"])
	}
	s.Observe(rec("a", Active, false, "")) // bindings {} and chat_ids {}
	k.Once(ctx)
	if !reflect.DeepEqual(f.ended, []string{mmID}) || len(f.lines) != 0 {
		t.Fatalf("ended %v lines %v", f.ended, f.lines)
	}
	if f.notes["a"].State != unbound {
		t.Fatalf("note %+v", f.notes["a"])
	}
}

func pinnedSet(lookup func(context.Context, string) (string, error), recs ...Record) *Set {
	set := Pinned([]string{"pinned"}, lookup)
	set.Begin()
	for _, r := range recs {
		set.Observe(r)
	}
	set.Commit()
	return set
}

func TestKeeperPinnedHaltWaitsForAFailedLookup(t *testing.T) {
	f := newFakes()
	const found = "foundbyname0123456789abcde"
	failing := true // the channel found by name is kept once found, so it fails from the start
	set := pinnedSet(func(context.Context, string) (string, error) {
		if failing {
			return "", errors.New("mm unreachable")
		}
		return found, nil
	}, bound("pinned", Active, ""))
	var buf bytes.Buffer
	k := f.keeper(set, &buf)
	ctx := context.Background()
	k.Once(ctx)
	if _, ok := f.notes["pinned"]; ok {
		t.Fatalf("noted while its channel is unknown: %+v", f.notes["pinned"])
	}
	set.Observe(Record{V: 1, Channel: "pinned", State: Halted, By: "owner", At: 7,
		Bindings: map[string]string{Product: "pinned"}, ChatIDs: map[string]string{}})
	k.Once(ctx)
	if len(f.lines) != 0 || len(f.ended) != 0 || f.notes["pinned"].State != "" {
		t.Fatalf("lines %v ended %v note %+v", f.lines, f.ended, f.notes["pinned"])
	}
	if !strings.Contains(buf.String(), "mm unreachable") {
		t.Fatalf("no warning: %s", buf.String())
	}
	failing = false
	k.Once(ctx)
	if len(f.lines) != 1 || !strings.HasPrefix(f.lines[0], found+"|") || !reflect.DeepEqual(f.ended, []string{found}) {
		t.Fatalf("lines %v ended %v", f.lines, f.ended)
	}
	if f.notes["pinned"].State != Halted {
		t.Fatalf("note %+v", f.notes["pinned"])
	}
}

func TestKeeperNotesTheIntentBeforeTheCreateAndAdoptsAfterAFailedNote(t *testing.T) {
	f := newFakes()
	f.failMade = true
	var buf bytes.Buffer
	k := f.keeper(caught(bound("a", Active, "")), &buf)
	ctx := context.Background()
	k.Once(ctx)
	ni, cr := f.index("note-intent"), f.index("create")
	if ni < 0 || cr < 0 || ni > cr {
		t.Fatalf("the intent is not noted before the create: %v", f.events)
	}
	intent := f.notes["a"].Intent
	if intent == "" || f.notes["a"].Made != "" {
		t.Fatalf("note %+v", f.notes["a"])
	}
	if len(f.purposes) != 1 || !strings.Contains(f.purposes[0], intent) {
		t.Fatalf("purposes %v, intent %q", f.purposes, intent)
	}
	if len(f.reported) != 0 {
		t.Fatalf("reported before the note: %v", f.reported)
	}
	k.Once(ctx)
	if len(f.created) != 1 {
		t.Fatalf("a second channel: %v", f.created)
	}
	if strings.Contains(buf.String(), "did not make") {
		t.Fatalf("a clash: %s", buf.String())
	}
	if !reflect.DeepEqual(f.reported, []string{"a|" + f.createdID}) || f.notes["a"].Made != f.createdID {
		t.Fatalf("reported %v note %+v", f.reported, f.notes["a"])
	}
}

func TestKeeperAChannelWithoutTheIntentIsAClash(t *testing.T) {
	for name, facts := range map[string]ChannelFacts{
		"another purpose": {ID: "other", Purpose: "made by hand"},
		"archived":        {ID: "other", Purpose: "The choirbus home a (bridge-mine)", DeleteAt: 9},
	} {
		t.Run(name, func(t *testing.T) {
			f := newFakes()
			f.notes["a"] = Note{Intent: "bridge-mine"}
			f.channels["a"] = facts
			var buf bytes.Buffer
			k := f.keeper(caught(bound("a", Active, "")), &buf)
			k.Once(context.Background())
			if len(f.created) != 0 || len(f.reported) != 0 || !strings.Contains(buf.String(), "did not make") {
				t.Fatalf("created %v reported %v log %s", f.created, f.reported, buf.String())
			}
		})
	}
}

func TestKeeperJoinSkipsAPersonWhoseAddFails(t *testing.T) {
	f := newFakes()
	f.own("a1", "u1")
	f.own("a2", "u2")
	f.own("a3", "u3")
	f.addErr["u2"] = errors.New("forbidden")
	var buf bytes.Buffer
	k := f.keeper(caught(bound("a", Active, "")), &buf)
	k.Once(context.Background())
	want := []string{f.createdID + "|botid", f.createdID + "|u1", f.createdID + "|u3"}
	if !reflect.DeepEqual(f.added, want) {
		t.Fatalf("added %v", f.added)
	}
	if !reflect.DeepEqual(f.reported, []string{"a|" + f.createdID}) {
		t.Fatalf("reported %v", f.reported)
	}
	if !strings.Contains(buf.String(), "not added") {
		t.Fatalf("log %s", buf.String())
	}
}

func TestKeeperJoinSkipsAPersonWhoMayNotBeAdded(t *testing.T) {
	f := newFakes()
	f.people = []string{"a1", "a2", "a3", "a4", "a5"}
	for i, a := range f.people {
		f.own(a, fmt.Sprintf("u%d", i+1))
	}
	f.persons["u2"] = PersonFacts{AuthService: "oidc", AuthData: "u2", InTeam: true, Deleted: true}
	f.persons["u3"] = PersonFacts{AuthService: "oidc", AuthData: "u3", InTeam: true, Bot: true}
	f.persons["u4"] = PersonFacts{AuthService: "oidc", AuthData: "u4"} // not in the team
	f.bound["u5"] = "somebody-else"                                    // its proof gives another anchor
	k := f.keeper(caught(bound("a", Active, "")), nil)
	k.Once(context.Background())
	want := []string{f.createdID + "|botid", f.createdID + "|u1"}
	if !reflect.DeepEqual(f.added, want) {
		t.Fatalf("added %v", f.added)
	}
	if !reflect.DeepEqual(f.reported, []string{"a|" + f.createdID}) {
		t.Fatalf("reported %v", f.reported)
	}
}

func TestKeeperAddsLaterPeopleOnlyEveryPeopleEvery(t *testing.T) {
	f := newFakes()
	f.people = []string{"a1"}
	f.own("a1", "u1")
	f.own("a2", "u2")
	t0 := time.Date(2026, 12, 1, 10, 0, 0, 0, time.UTC)
	s := caught(bound("a", Active, ""))
	k := f.keeper(s, nil)
	k.Now = at(t0, 0)
	ctx := context.Background()
	k.Once(ctx)
	if len(f.reported) != 1 || len(f.added) != 2 {
		t.Fatalf("reported %v added %v", f.reported, f.added)
	}
	s.Observe(bound("a", Active, f.createdID)) // the login service wrote the id
	f.people = []string{"a1", "a2"}
	k.Now = at(t0, PeopleEvery-time.Minute)
	k.Once(ctx)
	if len(f.added) != 2 {
		t.Fatalf("added before PeopleEvery: %v", f.added)
	}
	k.Now = at(t0, PeopleEvery)
	k.Once(ctx)
	if len(f.added) != 5 || f.added[4] != f.createdID+"|u2" {
		t.Fatalf("added %v", f.added)
	}
	k.Once(ctx)
	if len(f.added) != 5 {
		t.Fatalf("added again at once: %v", f.added)
	}
}

// #318 (the manage page's walk): a person whose account becomes bound after
// the home's people were added (their first agent logs in) is added at once
// once the accounts tell so (PeopleAgain, from AccountsChanged), not only after
// PeopleEvery.
func TestKeeperAddsAPersonAtOnceWhenTheirAccountIsBound(t *testing.T) {
	f := newFakes()
	f.people = []string{"a1", "a2"}
	f.own("a1", "u1") // a2 has no account record yet
	t0 := time.Date(2026, 12, 1, 10, 0, 0, 0, time.UTC)
	s := caught(bound("a", Active, ""))
	k := f.keeper(s, nil)
	k.Now = at(t0, 0)
	ctx := context.Background()
	k.Once(ctx)
	s.Observe(bound("a", Active, f.createdID))
	if want := []string{f.createdID + "|botid", f.createdID + "|u1"}; !reflect.DeepEqual(f.added, want) {
		t.Fatalf("added %v", f.added)
	}
	f.own("a2", "u2") // a2's first agent logged in: its record and proof came
	k.Now = at(t0, time.Minute)
	k.Once(ctx)
	if len(f.added) != 2 {
		t.Fatalf("added before the accounts told: %v", f.added)
	}
	k.PeopleAgain()
	k.Once(ctx)
	if n := len(f.added); n != 5 || f.added[n-1] != f.createdID+"|u2" {
		t.Fatalf("added %v", f.added)
	}
	k.Once(ctx)
	if len(f.added) != 5 {
		t.Fatalf("added again without a cause: %v", f.added)
	}
}

// Run takes AccountsChanged as a cause to add the people again.
func TestKeeperRunAddsPeopleWhenTheAccountsChange(t *testing.T) {
	f := newFakes()
	f.people = []string{"a1"}
	f.own("a1", "u1")
	s := caught(bound("a", Active, ""))
	k := f.keeper(s, nil)
	changed := make(chan struct{}, 1)
	k.AccountsChanged = changed
	k.Every = time.Hour
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { defer close(done); k.Run(ctx) }()
	waitFor := func(what string, cond func() bool) {
		t.Helper()
		for i := 0; i < 200; i++ {
			f.mu.Lock()
			ok := cond()
			f.mu.Unlock()
			if ok {
				return
			}
			time.Sleep(10 * time.Millisecond)
		}
		t.Fatalf("no %s", what)
	}
	// the channel made and its people added: the bot and u1
	waitFor("channel made", func() bool { return len(f.reported) == 1 && len(f.added) == 2 })
	time.Sleep(50 * time.Millisecond)
	f.mu.Lock()
	n := len(f.added)
	f.mu.Unlock()
	if n != 2 {
		t.Fatalf("added again without a cause: %d", n)
	}
	changed <- struct{}{} // the people are added again at once, within the hour of Every
	waitFor("people added again", func() bool { return len(f.added) == 4 })
	cancel()
	<-done
}

func TestKeeperHaltReasonIsDefused(t *testing.T) {
	f := newFakes()
	k := f.keeper(caught(halted("a", "owner", "first\nsecond\t`code` @channel a\u258db", 1)), nil)
	k.Once(context.Background())
	if len(f.lines) != 1 {
		t.Fatalf("lines %v", f.lines)
	}
	want := "`first second 'code' @\u200bchannel a\u258fb`"
	if !strings.Contains(f.lines[0], want) {
		t.Fatalf("line %q lacks %q", f.lines[0], want)
	}
	if strings.Contains(f.lines[0], "@channel") || strings.ContainsAny(f.lines[0], "\n\u258d") {
		t.Fatalf("not defused: %q", f.lines[0])
	}
}

func TestKeeperAnAdminsHaltInTheSameSecondPostsANewLine(t *testing.T) {
	f := newFakes()
	s := caught(halted("a", "owner", "x", 100))
	k := f.keeper(s, nil)
	ctx := context.Background()
	k.Once(ctx)
	s.Observe(halted("a", "admin", "x", 100))
	k.Once(ctx)
	if len(f.lines) != 2 || !strings.Contains(f.lines[0], "its owner") || !strings.Contains(f.lines[1], "an administrator") {
		t.Fatalf("lines %v", f.lines)
	}
	if f.notes["a"].By != "admin" {
		t.Fatalf("note %+v", f.notes["a"])
	}
}

func TestKeeperEndsTheMandateBeforeTheLine(t *testing.T) {
	f := newFakes()
	k := f.keeper(caught(halted("a", "owner", "x", 1)), nil)
	k.Once(context.Background())
	e, l := f.index("end"), f.index("line")
	if e < 0 || l < 0 || e > l {
		t.Fatalf("events %v", f.events)
	}
}

func TestKeeperAFailedMandateEndPostsNoLineAndIsRetried(t *testing.T) {
	f := newFakes()
	f.endErr = errors.New("kv down")
	k := f.keeper(caught(halted("a", "owner", "x", 1)), nil)
	ctx := context.Background()
	k.Once(ctx)
	if len(f.lines) != 0 || f.notes["a"].State == Halted {
		t.Fatalf("lines %v note %+v", f.lines, f.notes["a"])
	}
	f.endErr = nil
	k.Once(ctx)
	k.Once(ctx)
	if len(f.lines) != 1 || !reflect.DeepEqual(f.ended, []string{mmID}) || f.notes["a"].State != Halted {
		t.Fatalf("lines %v ended %v note %+v", f.lines, f.ended, f.notes["a"])
	}
}

func TestKeeperRetirementWithoutTheAdminTokenSaysNothingOfArchiving(t *testing.T) {
	f := newFakes()
	k := f.keeper(caught(retired("a", 5)), nil)
	k.Admin = nil
	k.Once(context.Background())
	if len(f.lines) != 1 || !strings.Contains(f.lines[0], "retired") || strings.Contains(f.lines[0], "archived") {
		t.Fatalf("lines %v", f.lines)
	}
	if len(f.archived) != 0 || f.notes["a"].Archived {
		t.Fatalf("archived %v note %+v", f.archived, f.notes["a"])
	}
}

func retiredBoundTo(home, name string) Record {
	r := retired(home, 5)
	r.Bindings[Product] = name
	return r
}

func TestKeeperCountsAnArchivedChannelAsArchived(t *testing.T) {
	f := newFakes()
	f.channels["chat-a"] = ChannelFacts{ID: mmID, DeleteAt: 12345}
	k := f.keeper(caught(retiredBoundTo("a", "chat-a")), nil)
	k.Once(context.Background())
	if len(f.archived) != 0 || f.index("archive") >= 0 || !f.notes["a"].Archived {
		t.Fatalf("archived %v note %+v events %v", f.archived, f.notes["a"], f.events)
	}
}

func TestKeeperNeverArchivesAChannelThatIsNotTheHomes(t *testing.T) {
	f := newFakes()
	f.channels["chat-a"] = ChannelFacts{ID: "zzzzzzzzzz0123456789zzzzzz"}
	var buf bytes.Buffer
	k := f.keeper(caught(retiredBoundTo("a", "chat-a")), &buf)
	k.Once(context.Background())
	if len(f.archived) != 0 || f.index("archive") >= 0 || f.notes["a"].Archived {
		t.Fatalf("archived %v note %+v", f.archived, f.notes["a"])
	}
	if !strings.Contains(buf.String(), "level=WARN") || !strings.Contains(buf.String(), "not archived") {
		t.Fatalf("log %s", buf.String())
	}
}

func TestKeeperReportsNothingWhenTheAccountsGoAwayMidPass(t *testing.T) {
	f := newFakes()
	f.caughtQ = []bool{true, false} // before the join, after it
	k := f.keeper(caught(bound("a", Active, "")), nil)
	ctx := context.Background()
	k.Once(ctx)
	if len(f.created) != 1 || len(f.reported) != 0 {
		t.Fatalf("created %v reported %v", f.created, f.reported)
	}
	k.Once(ctx)
	if len(f.created) != 1 || len(f.reported) != 1 {
		t.Fatalf("created %v reported %v", f.created, f.reported)
	}
}

func TestKeeperLogsTheSameTroubleAgainOnceItWasCleared(t *testing.T) {
	f := newFakes()
	f.reportErr = errors.New("login down")
	var buf bytes.Buffer
	k := f.keeper(caught(bound("a", Active, "")), &buf)
	ctx := context.Background()
	k.Once(ctx)
	k.Once(ctx)
	if n := strings.Count(buf.String(), "login down"); n != 1 {
		t.Fatalf("logged %d times: %s", n, buf.String())
	}
	f.reportErr = nil
	k.Once(ctx) // a pass that succeeds clears the warning
	f.reportErr = errors.New("login down")
	k.Once(ctx)
	if n := strings.Count(buf.String(), "login down"); n != 2 {
		t.Fatalf("logged %d times: %s", n, buf.String())
	}
}

func TestKeeperChecksTheDirectorysIDBeforeActingOnIt(t *testing.T) {
	f := newFakes()
	const mistyped = "mistyped01234567890abcdefg"
	set := Directory(func(context.Context, string) (string, error) { return "therealone0123456789abcdef", nil })
	set.Begin()
	set.Observe(bound("web-app", Halted, mistyped))
	set.Commit()
	var buf bytes.Buffer
	k := f.keeper(set, &buf)
	k.Once(context.Background())
	if len(f.lines)+len(f.ended)+len(f.added) != 0 {
		t.Fatalf("acted on an id that is not the team's channel: lines %v ended %v added %v", f.lines, f.ended, f.added)
	}
	if !strings.Contains(buf.String(), "is not the team's channel") {
		t.Fatalf("no warning: %s", buf.String())
	}
}

func TestKeeperLeavesAReservedNameAlone(t *testing.T) {
	f := newFakes()
	k := f.keeper(caught(bound("presence", Active, "")), nil)
	k.Once(context.Background())
	if len(f.created)+len(f.reported)+len(f.notes) != 0 {
		t.Fatalf("looked after a home named presence: created %v reported %v", f.created, f.reported)
	}
}
