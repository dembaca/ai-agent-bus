package mirror

// RT-6.42 step 14 (#285, RISK-12): every console answer is noted in the ask's
// Mattermost thread by the bridge's bot, naming the person its subject's
// anchor is bound to, never the body's name.

import (
	"bytes"
	"context"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"maps"
	"os"
	"strings"
	"testing"
	"time"
)

type fakeOwners struct {
	behind bool
	ids    map[string]string // anchor -> Mattermost user id
}

func (f fakeOwners) Owner(anchor string) string {
	if f.behind {
		return ""
	}
	return f.ids[anchor]
}
func (f fakeOwners) CaughtUp() bool { return !f.behind }

type fakeUsernames struct {
	names map[string]string
	err   error
}

func (f fakeUsernames) Username(_ context.Context, uid string) (string, error) {
	return f.names[uid], f.err
}

// fakeAnswers is the bucket's ans. and fold. keys; a mirror made anew on it
// is a restart.
type fakeAnswers struct {
	m         map[string]Answer
	folds     map[string]map[string]Fold
	failFolds int   // the next writes of the folds refused for their size
	foldErr   error // every write of the folds fails with it when set
}

func (f *fakeAnswers) Answer(_ context.Context, home string, ask uint64, token string) (Answer, bool, error) {
	a, ok := f.m[fmt.Sprint(home, ask, token)]
	return a, ok, nil
}
func (f *fakeAnswers) SetAnswer(_ context.Context, home string, ask uint64, token string, a Answer) error {
	f.m[fmt.Sprint(home, ask, token)] = a
	return nil
}
func (f *fakeAnswers) Folds(_ context.Context, home string) (map[string]Fold, error) {
	return maps.Clone(f.folds[home]), nil
}
func (f *fakeAnswers) SetFolds(_ context.Context, home string, folds map[string]Fold) error {
	if f.failFolds > 0 {
		f.failFolds--
		return fmt.Errorf("%w: nats: maximum payload exceeded", ErrFoldsTooBig)
	}
	if f.foldErr != nil {
		return f.foldErr
	}
	f.folds[home] = maps.Clone(folds)
	return nil
}

// fakeNotes answers PropPosted from the sink's posts.
type fakeNotes struct{ sink *fakeSink }

func (f fakeNotes) PropPosted(_ context.Context, _, key, value string, _ int64) (bool, error) {
	for _, p := range f.sink.posts {
		if p.props[key] == value {
			return true, nil
		}
	}
	return false, nil
}

var answeredAt = time.Date(2026, 12, 5, 14, 3, 7, 0, time.FixedZone("CET", 3600))

const answerCard = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

func answerBody(ask int, choice string) []byte {
	return []byte(fmt.Sprintf(`{"v":1,"kind":"answer","ask":%d,"choice":%q,"card":%q,"name":"Mallory"}`,
		ask, choice, answerCard))
}

// answerMirror has the ask n1:home:7 mirrored as the Mattermost post "askpost",
// and the anchor alice.k bound to the account alice; its clock stands still
// until a test moves it.
func answerMirror(t *testing.T) (*Mirror, *fakeSink, *fakeStore, *fakeAnswers) {
	m, sink, st := newMirror(t)
	answers := &fakeAnswers{m: map[string]Answer{}, folds: map[string]map[string]Fold{}}
	m.Owners = fakeOwners{ids: map[string]string{"alice.k": "uid-alice"}}
	m.Usernames = fakeUsernames{names: map[string]string{"uid-alice": "alice"}}
	m.Answers = answers
	m.Notes = fakeNotes{sink}
	now := answeredAt
	m.clock = func() time.Time { return now }
	st.posts[7] = Post{ID: "askpost"}
	return m, sink, st, answers
}

func consoleAnswer(t *testing.T, m *Mirror, token string, seq uint64, body []byte) {
	t.Helper()
	if err := m.ConsoleAnswer(context.Background(), channel, token, seq, answeredAt, body); err != nil {
		t.Fatal(err)
	}
}

func TestAConsoleAnswerIsNotedInTheAsksThreadUnderTheAnchorsAccount(t *testing.T) {
	m, sink, st, _ := answerMirror(t)
	consoleAnswer(t, m, "alice~k", 9, answerBody(7, "go"))
	if len(sink.posts) != 1 || sink.posts[0].root != "askpost" {
		t.Fatalf("the note: %+v", sink.posts)
	}
	// a live mention: the person is told an answer went out in their name
	want := "answered in the console by @alice: go at 2026-12-05 13:03:07 UTC"
	if got := sink.posts[0].text; got != want {
		t.Fatalf("note %q, want %q", got, want)
	}
	if fmt.Sprint(sink.posts[0].props) != "map[a2a.nats_id:n1:home:9]" {
		t.Fatalf("props: %+v", sink.posts[0].props)
	}
	if strings.Contains(fmt.Sprint(sink.posts), "Mallory") || strings.Contains(fmt.Sprint(sink.posts), answerCard) {
		t.Fatalf("the body reached Mattermost: %+v", sink.posts)
	}
	if st.pos != 9 {
		t.Fatalf("position %d", st.pos)
	}
	// an ask that is itself a reply: the note joins that thread's root
	st.posts[8] = Post{ID: "askreply", RootID: "threadroot"}
	consoleAnswer(t, m, "alice~k", 10, answerBody(8, "B"))
	if len(sink.posts) != 2 || sink.posts[1].root != "threadroot" || !strings.Contains(sink.posts[1].text, ": B at ") {
		t.Fatalf("the note in a thread: %+v", sink.posts)
	}
	// a username of no form a mention takes stays defused
	m.Usernames = fakeUsernames{names: map[string]string{"uid-alice": "Al ice"}}
	consoleAnswer(t, m, "alice~k", 11, answerBody(7, "no"))
	if len(sink.posts) != 3 || !strings.Contains(sink.posts[2].text, "by @​Al ice: no") {
		t.Fatalf("an odd username: %+v", sink.posts)
	}
}

func TestOnlyAChangedConsoleAnswerMakesANewNote(t *testing.T) {
	m, sink, _, _ := answerMirror(t)
	consoleAnswer(t, m, "alice~k", 9, answerBody(7, "go"))
	consoleAnswer(t, m, "alice~k", 10, answerBody(7, "go")) // the console's resend
	if len(sink.posts) != 1 {
		t.Fatalf("the same answer twice: %d notes", len(sink.posts))
	}
	consoleAnswer(t, m, "alice~k", 11, answerBody(7, "no"))
	if len(sink.posts) != 2 || !strings.Contains(sink.posts[1].text, ": no at ") {
		t.Fatalf("go then no: %+v", sink.posts)
	}
	// another person's same answer is theirs
	m.Owners = fakeOwners{ids: map[string]string{"alice.k": "uid-alice", "bob": "uid-bob"}}
	m.Usernames = fakeUsernames{names: map[string]string{"uid-alice": "alice", "uid-bob": "bob"}}
	consoleAnswer(t, m, "bob", 12, answerBody(7, "no"))
	if len(sink.posts) != 3 || !strings.Contains(sink.posts[2].text, "by @bob: no") {
		t.Fatalf("another person: %+v", sink.posts)
	}
}

// "console go, chat 👎, console go": the second console go changes the
// person's last answer, so it is noted too (#598's rule: only repeats drop).
// Without the 👎 it would be a repeat; a 👍 taken back counts as none.
func TestAChatReactionBetweenTwoConsoleAnswersCounts(t *testing.T) {
	m, sink, _, answers := answerMirror(t)
	ctx := context.Background()
	consoleAnswer(t, m, "alice~k", 9, answerBody(7, "go"))
	if err := m.ChatAnswer(ctx, "alice~k", 7, "askpost", ChoiceOf("-1"), true); err != nil {
		t.Fatal(err)
	}
	consoleAnswer(t, m, "alice~k", 11, answerBody(7, "go"))
	if len(sink.posts) != 2 {
		t.Fatalf("go, 👎, go: %d notes, want one per console answer", len(sink.posts))
	}
	// a 👍 in the chat, then the console's go: the same answer again
	if err := m.ChatAnswer(ctx, "alice~k", 7, "askpost", ChoiceOf("+1"), true); err != nil {
		t.Fatal(err)
	}
	consoleAnswer(t, m, "alice~k", 12, answerBody(7, "go"))
	if len(sink.posts) != 2 {
		t.Fatalf("👍 then the console's go: %d notes", len(sink.posts))
	}
	// 👍, taken back, then the console's go: a change
	if err := m.ChatAnswer(ctx, "alice~k", 7, "askpost", ChoiceOf("+1"), false); err != nil {
		t.Fatal(err)
	}
	consoleAnswer(t, m, "alice~k", 13, answerBody(7, "go"))
	if len(sink.posts) != 3 {
		t.Fatalf("👍 removed, then the console's go: %d notes", len(sink.posts))
	}
	// taking back a reaction that is not the last answer changes nothing
	if err := m.ChatAnswer(ctx, "alice~k", 7, "askpost", "no", false); err != nil ||
		answers.m[fmt.Sprint("home", uint64(7), "alice~k")].Choice != "go" {
		t.Fatalf("another reaction taken back: %v %+v", err, answers.m)
	}
	for emoji, want := range map[string]string{"one": "A", "four": "D", "white_check_mark": "go", "x": "no", "eyes": ""} {
		if got := ChoiceOf(emoji); got != want {
			t.Errorf("ChoiceOf(%s) = %q, want %q", emoji, got, want)
		}
	}
	// an unbound person's reaction is no answer of anyone
	if err := m.ChatAnswer(ctx, "-", 7, "askpost", "no", true); err != nil || len(answers.m) != 1 {
		t.Fatalf("an unbound person's reaction was kept: %v %+v", err, answers.m)
	}
}

func TestAConsoleAnswerAfterAStreamResetIsNew(t *testing.T) {
	m, sink, _, answers := answerMirror(t)
	answers.m[fmt.Sprint("home", uint64(7), "alice~k")] = Answer{Post: "oldpost", Choice: "go"}
	consoleAnswer(t, m, "alice~k", 9, answerBody(7, "go"))
	if len(sink.posts) != 1 || sink.posts[0].root != "askpost" {
		t.Fatalf("an answer kept for another post under the number: %+v", sink.posts)
	}
}

func TestAConsoleAnswerToAnUnknownAskIsARootNote(t *testing.T) {
	m, sink, st, _ := answerMirror(t)
	consoleAnswer(t, m, "alice~k", 9, answerBody(99, "go"))
	want := "n1:home:99 answered in the console by @alice: go at 2026-12-05 13:03:07 UTC"
	if len(sink.posts) != 1 || sink.posts[0].root != "" || sink.posts[0].text != want {
		t.Fatalf("unknown ask: %+v", sink.posts)
	}
	// a reaction's entry names a post, but no ask
	st.posts[5] = Post{ID: "somepost", Reaction: true}
	consoleAnswer(t, m, "alice~k", 10, answerBody(5, "A"))
	if len(sink.posts) != 2 || sink.posts[1].root != "" || !strings.HasPrefix(sink.posts[1].text, "n1:home:5 ") {
		t.Fatalf("a reaction's entry: %+v", sink.posts)
	}
	// a thread whose root Mattermost refuses (deleted): top-level, naming the ask
	sink.badRoot = "askpost"
	consoleAnswer(t, m, "alice~k", 11, answerBody(7, "no"))
	if len(sink.posts) != 3 || sink.posts[2].root != "" || !strings.HasPrefix(sink.posts[2].text, "n1:home:7 ") {
		t.Fatalf("a refused root: %+v", sink.posts)
	}
}

func TestAnUnboundAnchorIsShownItself(t *testing.T) {
	m, sink, _, _ := answerMirror(t)
	consoleAnswer(t, m, "carol~x", 9, answerBody(7, "go"))
	// bound, but the account is gone
	m.Owners = fakeOwners{ids: map[string]string{"dave": "uid-gone"}}
	consoleAnswer(t, m, "dave", 10, answerBody(7, "go"))
	if len(sink.posts) != 2 || !strings.Contains(sink.posts[0].text, "by `carol.x`: go") ||
		!strings.Contains(sink.posts[1].text, "by `dave`: go") {
		t.Fatalf("unbound: %+v", sink.posts)
	}
}

// vectorCase is one case of tests/vectors/console-answer.json, the cases the
// MCP server's decoder (#598) is tested with too: `body` (UTF-8 text) or
// `body_hex` (raw bytes), `accepted` (the MCP server's verdict), `rule` (ok,
// or the rule that refuses it) and `why`.
type vectorCase struct {
	Body     *string `json:"body"`
	BodyHex  string  `json:"body_hex"`
	Accepted bool    `json:"accepted"`
	Rule     string  `json:"rule"`
	Why      string  `json:"why"`
}

// The bridge notes every body the MCP server takes, and one it refuses only
// for its name (never shown: a note too many is safe, one too few is
// RISK-12's gap); every other refusal makes no note.
func TestTheBridgeTakesEveryAnswerTheMCPServerTakes(t *testing.T) {
	raw, err := os.ReadFile("../../../../tests/vectors/console-answer.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases []vectorCase
	if err := json.Unmarshal(raw, &cases); err != nil || len(cases) < 40 {
		t.Fatalf("the vectors: %v, %d cases", err, len(cases))
	}
	rules := map[string]bool{}
	for _, c := range cases {
		data := []byte(nil)
		if c.Body != nil {
			data = []byte(*c.Body)
		} else if data, err = hex.DecodeString(c.BodyHex); err != nil {
			t.Fatalf("%s: %v", c.Why, err)
		}
		rules[c.Rule] = true
		want := c.Accepted || c.Rule == "name"
		a, reason := DecodeAnswer(data)
		if (reason == "") != want {
			t.Errorf("%s (%s): the bridge's reason %q, want accepted=%v", c.Why, c.Rule, reason, want)
		}
		m, sink, st, _ := answerMirror(t)
		st.posts[a.Ask] = Post{ID: "askpost"}
		consoleAnswer(t, m, "alice~k", 9000, data)
		if (len(sink.posts) == 1) != want || st.pos != 9000 {
			t.Errorf("%s: %d notes, position %d", c.Why, len(sink.posts), st.pos)
		}
	}
	for _, rule := range []string{"ok", "size", "utf8", "json", "object", "duplicate", "version", "keys",
		"kind", "ask", "choice", "card", "name"} {
		if !rules[rule] {
			t.Errorf("no case for the rule %s", rule)
		}
	}
	// no anchor: "-" or a token no login service makes
	for _, token := range []string{"-", "", "Alice", "a*b", "a.b"} {
		m, sink, _, _ := answerMirror(t)
		consoleAnswer(t, m, token, 9, answerBody(7, "go"))
		if len(sink.posts) != 0 {
			t.Errorf("token %q: %+v", token, sink.posts)
		}
	}
}

func TestARedeliveredConsoleAnswerMakesNoSecondNote(t *testing.T) {
	m, sink, st, answers := answerMirror(t)
	consoleAnswer(t, m, "alice~k", 9, answerBody(7, "go"))
	// the same sequence again (an ack lost): no second note, even with the
	// answer kept forgotten
	clear(answers.m)
	consoleAnswer(t, m, "alice~k", 9, answerBody(7, "go"))
	if len(sink.posts) != 1 {
		t.Fatalf("a redelivery: %d notes", len(sink.posts))
	}
	// a crash after the note, before the key and the position: the pending
	// mark finds the note in Mattermost, no second one
	key := fmt.Sprint("home", uint64(7), "alice~k")
	answers.m[key] = Answer{Post: "askpost", Choice: "no", Pending: 10}
	sink.posts = append(sink.posts, sink.posts[0])
	sink.posts[1].props = map[string]any{"a2a.nats_id": "n1:home:10"}
	consoleAnswer(t, m, "alice~k", 10, answerBody(7, "no"))
	if len(sink.posts) != 2 || answers.m[key] != (Answer{Post: "askpost", Choice: "no", Noted: true}) || st.pos != 10 {
		t.Fatalf("after a crash past the note: %+v %+v %d", sink.posts, answers.m[key], st.pos)
	}
	// a crash before the note: posted now
	answers.m[key] = Answer{Post: "askpost", Choice: "go", Pending: 11}
	consoleAnswer(t, m, "alice~k", 11, answerBody(7, "go"))
	if len(sink.posts) != 3 || sink.posts[2].props["a2a.nats_id"] != "n1:home:11" {
		t.Fatalf("after a crash before the note: %+v", sink.posts)
	}
	// without the account records wired: no note, logged, the position moves
	m2, sink2, st2 := newMirror(t)
	if err := m2.ConsoleAnswer(context.Background(), channel, "alice~k", 4, answeredAt, answerBody(7, "go")); err != nil ||
		len(sink2.posts) != 0 || st2.pos != 4 {
		t.Fatalf("not wired: %v %+v %d", err, sink2.posts, st2.pos)
	}
}

// A lookup that keeps failing holds the home for AnswerLookupWait at most:
// then the note names the anchor.
func TestALookupThatKeepsFailingEndsInANoteNamingTheAnchor(t *testing.T) {
	for name, set := range map[string]func(*Mirror){
		"the account records not read": func(m *Mirror) { m.Owners = fakeOwners{behind: true} },
		"the username read fails": func(m *Mirror) {
			m.Usernames = fakeUsernames{err: errors.New("mattermost: 503")}
		},
	} {
		m, sink, st, _ := answerMirror(t)
		set(m)
		now := answeredAt
		m.clock = func() time.Time { return now }
		for _, after := range []time.Duration{0, time.Second, 30 * time.Second, 59 * time.Second} {
			now = answeredAt.Add(after)
			err := m.ConsoleAnswer(context.Background(), channel, "alice~k", 9, answeredAt, answerBody(7, "go"))
			if err == nil || len(sink.posts) != 0 || st.pos != 0 {
				t.Fatalf("%s after %s: %v, %d notes, position %d", name, after, err, len(sink.posts), st.pos)
			}
		}
		now = answeredAt.Add(AnswerLookupWait)
		consoleAnswer(t, m, "alice~k", 9, answerBody(7, "go"))
		if len(sink.posts) != 1 || !strings.Contains(sink.posts[0].text, "by `alice.k`: go") || st.pos != 9 {
			t.Fatalf("%s after the wait: %+v, position %d", name, sink.posts, st.pos)
		}
		// the next answer's wait starts anew
		if err := m.ConsoleAnswer(context.Background(), channel, "alice~k", 10, answeredAt, answerBody(7, "no")); err == nil {
			t.Fatalf("%s: the next answer did not wait", name)
		}
	}
}

// A person's notes are bounded: AnswerNotesPerMinute a minute, top-level ones
// included; the rest are kept and listed in root notes once the minute is
// over, without waiting for the person's next answer.
func TestAPersonsNotesAreBoundedPerMinute(t *testing.T) {
	m, sink, _, answers := answerMirror(t)
	now := answeredAt
	m.clock = func() time.Time { return now }
	seq := uint64(100)
	answer := func(m *Mirror, token string, ask int, choice string) {
		seq++
		consoleAnswer(t, m, token, seq, answerBody(ask, choice))
	}
	// a captured console: five answers as alice on decoy asks, then the target
	for i := range AnswerNotesPerMinute {
		answer(m, "alice~k", 1000+i, "go")
	}
	answer(m, "alice~k", 7, "go")
	if len(sink.posts) != AnswerNotesPerMinute {
		t.Fatalf("%d notes in a minute, want %d", len(sink.posts), AnswerNotesPerMinute)
	}
	if !strings.Contains(sink.posts[AnswerNotesPerMinute-1].text, "listed, each ask by name, when the minute is over") {
		t.Fatalf("the minute's last note: %q", sink.posts[AnswerNotesPerMinute-1].text)
	}
	// another person has their own
	answer(m, "bob", 7, "go")
	if len(sink.posts) != AnswerNotesPerMinute+1 {
		t.Fatalf("another person's note: %d", len(sink.posts))
	}
	// within the minute nothing is listed yet
	now = answeredAt.Add(59 * time.Second)
	if err := m.FlushFolded(context.Background(), channel); err != nil || len(sink.posts) != AnswerNotesPerMinute+1 {
		t.Fatalf("listed early: %v %d", err, len(sink.posts))
	}
	// the minute is over: a root note names the target with its choice
	now = answeredAt.Add(time.Minute)
	if err := m.FlushFolded(context.Background(), channel); err != nil {
		t.Fatal(err)
	}
	list := sink.posts[len(sink.posts)-1]
	want := "more console answers by @alice within a minute than 5 notes, the rest counted: n1:home:7 go"
	if len(sink.posts) != AnswerNotesPerMinute+2 || list.text != want || list.root != "" ||
		list.props["a2a.nats_id"] != "n1:home:106" /* the target's answer */ {
		t.Fatalf("the list: %d posts, %+v", len(sink.posts), list)
	}
	if err := m.FlushFolded(context.Background(), channel); err != nil || len(sink.posts) != AnswerNotesPerMinute+2 {
		t.Fatalf("listed twice: %v %d", err, len(sink.posts))
	}
	// the target's answer was kept: its repeat makes no note
	answer(m, "alice~k", 7, "go")
	if len(sink.posts) != AnswerNotesPerMinute+2 || len(answers.folds["home"]) != 0 {
		t.Fatalf("after the list: %d posts, folds %+v", len(sink.posts), answers.folds)
	}
}

// The counted answers survive a restart (fold.<home> in the bucket), and the
// list names every ask, foldList a note.
func TestTheCountedAnswersSurviveARestart(t *testing.T) {
	m, sink, st, answers := answerMirror(t)
	seq := uint64(100)
	for i := range AnswerNotesPerMinute + foldList + 3 {
		seq++
		consoleAnswer(t, m, "alice~k", seq, answerBody(2000+i, "no"))
	}
	if len(sink.posts) != AnswerNotesPerMinute {
		t.Fatalf("%d notes", len(sink.posts))
	}
	// a new mirror on the same bucket, a minute later
	m2 := &Mirror{Home: "home", Prefix: "a2a.", Log: m.Log, Sink: sink, Store: st, Links: LinksNone{},
		Owners: m.Owners, Usernames: m.Usernames, Answers: answers, Notes: m.Notes}
	m2.clock = func() time.Time { return answeredAt.Add(time.Minute) }
	if err := m2.FlushFolded(context.Background(), channel); err != nil {
		t.Fatal(err)
	}
	first, second := sink.posts[len(sink.posts)-2].text, sink.posts[len(sink.posts)-1].text
	if len(sink.posts) != AnswerNotesPerMinute+2 || !strings.Contains(first, "counted (note 1 of 2): n1:home:2005 no, ") ||
		!strings.HasSuffix(first, "n1:home:2014 no") ||
		!strings.HasSuffix(second, "counted (note 2 of 2): n1:home:2015 no, n1:home:2016 no, n1:home:2017 no") {
		t.Fatalf("the list after a restart: %d posts, %q, %q", len(sink.posts), first, second)
	}
	// a list Mattermost cannot take now waits for the next call
	m3 := &Mirror{Home: "home", Prefix: "a2a.", Log: m.Log, Sink: sink, Store: st, Links: LinksNone{},
		Owners: m.Owners, Usernames: m.Usernames, Answers: answers}
	answers.folds["home"] = map[string]Fold{"bob": {Due: 1, Seq: 5, Asks: []FoldedAsk{{Ask: 7, Choice: "go"}}}}
	sink.err = errors.New("mattermost down")
	if err := m3.FlushFolded(context.Background(), channel); err == nil || len(answers.folds["home"]) != 1 {
		t.Fatalf("a failed list: %v %+v", err, answers.folds)
	}
	sink.err = nil
	if err := m3.FlushFolded(context.Background(), channel); err != nil || len(answers.folds["home"]) != 0 ||
		!strings.HasSuffix(sink.posts[len(sink.posts)-1].text, "counted: n1:home:7 go") {
		t.Fatalf("the retried list: %v %+v", err, sink.posts[len(sink.posts)-1])
	}
}

// The person is mentioned live once per ask: their first note on it tells
// them; later notes on it are defused.
func TestTheLiveMentionIsTheFirstNotePerAsk(t *testing.T) {
	m, sink, _, _ := answerMirror(t)
	ctx := context.Background()
	consoleAnswer(t, m, "alice~k", 9, answerBody(7, "go"))
	consoleAnswer(t, m, "alice~k", 10, answerBody(7, "no"))
	if err := m.ChatAnswer(ctx, "alice~k", 7, "askpost", "go", true); err != nil { // keeps the mark
		t.Fatal(err)
	}
	consoleAnswer(t, m, "alice~k", 11, answerBody(7, "no"))
	consoleAnswer(t, m, "alice~k", 12, answerBody(99, "go"))
	texts := []string{}
	for _, p := range sink.posts {
		texts = append(texts, p.text)
	}
	if len(texts) != 4 || !strings.Contains(texts[0], "by @alice: go") || !strings.Contains(texts[1], "by @\u200balice: no") ||
		!strings.Contains(texts[2], "by @\u200balice: no") || !strings.Contains(texts[3], "by @alice: go") {
		t.Fatalf("the mentions: %q", texts)
	}
}

// A first note whose post failed keeps its live mention on the retry: the
// pending mark alone does not count as told.
func TestARetriedFirstNoteKeepsItsLiveMention(t *testing.T) {
	m, sink, _, answers := answerMirror(t)
	sink.err = errors.New("mattermost down")
	if err := m.ConsoleAnswer(context.Background(), channel, "alice~k", 9, answeredAt, answerBody(7, "go")); err == nil {
		t.Fatal("a failed note was no error")
	}
	sink.err = nil
	consoleAnswer(t, m, "alice~k", 9, answerBody(7, "go"))
	key := fmt.Sprint("home", uint64(7), "alice~k")
	if len(sink.posts) != 1 || !strings.Contains(sink.posts[0].text, "by @alice: go") || !answers.m[key].Noted {
		t.Fatalf("the retried note: %+v %+v", sink.posts, answers.m[key])
	}
}

// logTo sends the mirror's log to a buffer the test reads.
func logTo(m *Mirror) *bytes.Buffer {
	var buf bytes.Buffer
	m.Log = slog.New(slog.NewTextHandler(&buf, nil))
	return &buf
}

// shareFull is a list of the longest ask ids that fills a person's share.
func shareFull(token string, due int64) Fold {
	f := Fold{Due: due, Seq: 50}
	for i := 0; foldBytes(map[string]Fold{token: f}) < foldShare-50; i++ {
		f.Asks = append(f.Asks, FoldedAsk{Ask: 100000000000000000 + uint64(due)*10000 + uint64(i), Choice: "go"})
	}
	return f
}

// The home's fold key stays within foldMaxBytes and no answer drops another
// person's list: with the home's room for asks full, a new answer is counted
// in its own person's list, logged by its ask; a write refused for its size
// counts the answer once more, then gives up without holding the home.
func TestTheFoldKeyIsBoundedAndNoListIsDropped(t *testing.T) {
	m, sink, st, answers := answerMirror(t)
	logs := logTo(m)
	full := map[string]Fold{}
	for i := range 8 {
		token := fmt.Sprintf("p%d", i)
		full[token] = shareFull(token, int64(i+1))
	}
	if foldBytes(full) <= foldMaxBytes-foldShare || foldBytes(full) > foldMaxBytes {
		t.Fatalf("the preloaded lists: %d bytes", foldBytes(full))
	}
	answers.folds["home"] = maps.Clone(full)
	seq := uint64(100)
	for range AnswerNotesPerMinute + 1 {
		seq++
		consoleAnswer(t, m, "alice~k", seq, answerBody(7+int(seq), "go"))
	}
	stored := answers.folds["home"]
	if foldBytes(stored) > foldMaxBytes || stored["alice~k"].More != 1 || len(stored["alice~k"].Asks) != 0 ||
		stored["alice~k"].Seq != seq {
		t.Fatalf("the fold key: %d bytes, alice %+v", foldBytes(stored), stored["alice~k"])
	}
	for token, f := range full {
		if len(stored[token].Asks) != len(f.Asks) {
			t.Fatalf("%s's list changed: %d asks of %d", token, len(stored[token].Asks), len(f.Asks))
		}
	}
	if !strings.Contains(logs.String(), "the home's lists are full") ||
		!strings.Contains(logs.String(), fmt.Sprintf("ask=n1:home:%d", 7+seq)) {
		t.Fatalf("the log: %s", logs)
	}
	if len(sink.posts) != AnswerNotesPerMinute {
		t.Fatalf("%d notes", len(sink.posts))
	}
	// a write refused for its size: the answer is counted, no list dropped
	answers.folds["home"] = map[string]Fold{"old": {Due: 1}, "older": {Due: 0}}
	m.folds, m.foldsRead = nil, false
	answers.failFolds = 1
	seq++
	consoleAnswer(t, m, "alice~k", seq, answerBody(500, "no"))
	f := answers.folds["home"]
	if len(f) != 3 || f["alice~k"].Seq != seq || f["alice~k"].More != 1 || len(f["alice~k"].Asks) != 0 {
		t.Fatalf("after one refusal: %+v", f)
	}
	// refused twice: unlisted, logged, and the home moves on
	answers.failFolds = 2
	seq++
	consoleAnswer(t, m, "alice~k", seq, answerBody(501, "no"))
	if st.pos != seq || len(answers.folds["home"]) != 3 {
		t.Fatalf("the position %d, want %d; folds %+v", st.pos, seq, answers.folds["home"])
	}
	// a write that fails for another reason drops nothing: the reader tries
	// the answer again
	answers.foldErr = errors.New("nats: timeout")
	seq++
	if err := m.ConsoleAnswer(context.Background(), channel, "alice~k", seq, answeredAt, answerBody(502, "no")); err == nil {
		t.Fatal("a failed write was no error")
	}
	if f := answers.folds["home"]; len(f) != 3 || f["old"].Due != 1 {
		t.Fatalf("after a failed write: %+v", f)
	}
	answers.foldErr = nil
	consoleAnswer(t, m, "alice~k", seq, answerBody(502, "no"))
	if f := answers.folds["home"]; len(f) != 3 || f["alice~k"].Seq != seq || f["old"].Due != 1 {
		t.Fatalf("the retried write: %+v", f)
	}
}

// flakySink lets ok more notes through, then fails each until ok is raised.
type flakySink struct {
	*fakeSink
	ok int
}

func (f *flakySink) Create(ctx context.Context, cid, text, root string, props map[string]any) (string, error) {
	if f.ok == 0 {
		return "", errors.New("mattermost down")
	}
	f.ok--
	return f.fakeSink.Create(ctx, cid, text, root, props)
}

// A captured console's burst names no ask nowhere: five notes, fifteen decoys
// and then the target, and after the minute every one of the sixteen counted
// asks is named with its choice, ten a note; a failed second note is tried
// again and the first is not posted twice.
func TestEveryCountedAskIsNamedTenANote(t *testing.T) {
	m, sink, _, answers := answerMirror(t)
	seq := uint64(100)
	answer := func(ask int, choice string) {
		seq++
		consoleAnswer(t, m, "alice~k", seq, answerBody(ask, choice))
	}
	for i := range AnswerNotesPerMinute {
		answer(1000+i, "go")
	}
	for i := range 15 {
		answer(2000+i, "no")
	}
	answer(7, "go")
	if len(sink.posts) != AnswerNotesPerMinute {
		t.Fatalf("%d notes", len(sink.posts))
	}
	flaky := &flakySink{fakeSink: sink, ok: 1}
	m.Sink = flaky
	m.clock = func() time.Time { return answeredAt.Add(time.Minute) }
	if err := m.FlushFolded(context.Background(), channel); err == nil {
		t.Fatal("a failed second note was no error")
	}
	if len(sink.posts) != AnswerNotesPerMinute+1 || answers.folds["home"]["alice~k"].Listed != foldList {
		t.Fatalf("after the failed second note: %d posts, %+v", len(sink.posts), answers.folds["home"])
	}
	flaky.ok = 10
	if err := m.FlushFolded(context.Background(), channel); err != nil {
		t.Fatal(err)
	}
	if err := m.FlushFolded(context.Background(), channel); err != nil {
		t.Fatal(err)
	}
	lists := sink.posts[AnswerNotesPerMinute:]
	if len(lists) != 2 || len(answers.folds["home"]) != 0 {
		t.Fatalf("%d lists, folds %+v", len(lists), answers.folds["home"])
	}
	all := lists[0].text + "\n" + lists[1].text
	for i := range 15 {
		if strings.Count(all, fmt.Sprintf("n1:home:%d no", 2000+i)) != 1 {
			t.Fatalf("ask %d not named once: %q", 2000+i, all)
		}
	}
	if !strings.Contains(lists[0].text, "(note 1 of 2)") || strings.Count(lists[0].text, "n1:home:") != foldList ||
		!strings.HasSuffix(lists[1].text, "(note 2 of 2): n1:home:2010 no, n1:home:2011 no, n1:home:2012 no, "+
			"n1:home:2013 no, n1:home:2014 no, n1:home:7 go") {
		t.Fatalf("the lists: %q", all)
	}
	if strings.Contains(all, "see each") || strings.Contains(all, "not named") {
		t.Fatalf("a list sends the reader elsewhere: %q", all)
	}
}

// A person's list at their share names every ask it holds; an ask beyond it
// is counted, logged by its id, and the last note says so.
func TestAFullListCountsTheAskBeyondIt(t *testing.T) {
	m, sink, _, answers := answerMirror(t)
	logs := logTo(m)
	full := shareFull("alice~k", answeredAt.Add(time.Minute).UnixMilli())
	answers.folds["home"] = map[string]Fold{"alice~k": full}
	seq := uint64(100)
	for i := range AnswerNotesPerMinute + 1 {
		seq++
		consoleAnswer(t, m, "alice~k", seq, answerBody(900000000000000000+i, "no"))
	}
	f := answers.folds["home"]["alice~k"]
	if len(f.Asks) != len(full.Asks) || f.More != 1 || f.Seq != seq {
		t.Fatalf("the full list: %d asks of %d, more %d, seq %d", len(f.Asks), len(full.Asks), f.More, f.Seq)
	}
	if !strings.Contains(logs.String(), "the person's share of the lists is full") ||
		!strings.Contains(logs.String(), fmt.Sprintf("ask=n1:home:%d", 900000000000000000+AnswerNotesPerMinute)) {
		t.Fatalf("the log: %s", logs)
	}
	m.clock = func() time.Time { return answeredAt.Add(time.Minute) }
	if err := m.FlushFolded(context.Background(), channel); err != nil {
		t.Fatal(err)
	}
	lists := sink.posts[AnswerNotesPerMinute:]
	want := (len(full.Asks) + foldList - 1) / foldList
	if len(lists) != want || !strings.HasSuffix(lists[len(lists)-1].text,
		", and 1 more answers, not named: more than the bridge keeps, its error log names each ask") {
		t.Fatalf("%d lists, want %d, the last %q", len(lists), want, lists[len(lists)-1].text)
	}
}

// One person's flood never takes another's list: a captured console folds a
// forged approval into Bob's list behind five decoys, then floods as Alice
// with made-up asks. Bob's list stays and names the target; Alice's stays
// within her share, the rest counted in her own More and logged by ask.
func TestOnePersonsFloodLeavesAnothersListNamed(t *testing.T) {
	m, sink, _, answers := answerMirror(t)
	logs := logTo(m)
	m.Owners = fakeOwners{ids: map[string]string{"alice.k": "uid-alice", "bob.k": "uid-bob"}}
	m.Usernames = fakeUsernames{names: map[string]string{"uid-alice": "alice", "uid-bob": "bob"}}
	seq := uint64(100)
	answer := func(token string, ask int) {
		seq++
		consoleAnswer(t, m, token, seq, answerBody(ask, "go"))
	}
	for i := range AnswerNotesPerMinute {
		answer("bob~k", 1000+i)
	}
	answer("bob~k", 7) // the forged approval, folded
	const flood = 1500
	for i := range flood {
		answer("alice~k", 900000000000000000+i)
	}
	folds := answers.folds["home"]
	bob, alice := folds["bob~k"], folds["alice~k"]
	if len(bob.Asks) != 1 || bob.Asks[0].Ask != 7 || bob.More != 0 {
		t.Fatalf("Bob's list: %+v", bob)
	}
	if foldBytes(map[string]Fold{"alice~k": alice}) > foldShare || alice.More == 0 ||
		len(alice.Asks)+alice.More != flood-AnswerNotesPerMinute || foldBytes(folds) > foldMaxBytes {
		t.Fatalf("Alice's list: %d asks, more %d, %d bytes", len(alice.Asks), alice.More, foldBytes(folds))
	}
	if !strings.Contains(logs.String(), fmt.Sprintf("ask=n1:home:%d", 900000000000000000+flood-1)) ||
		strings.Contains(logs.String(), "dropped") {
		t.Fatalf("the log does not name Alice's overflow, or dropped a list")
	}
	m.clock = func() time.Time { return answeredAt.Add(time.Minute) }
	if err := m.FlushFolded(context.Background(), channel); err != nil {
		t.Fatal(err)
	}
	bobs, last := "", ""
	for _, p := range sink.posts[2*AnswerNotesPerMinute:] {
		if strings.Contains(p.text, "by @bob ") {
			bobs += p.text
		} else {
			last = p.text
		}
	}
	if !strings.HasSuffix(bobs, "the rest counted: n1:home:7 go") {
		t.Fatalf("Bob's list: %q", bobs)
	}
	if !strings.Contains(last, fmt.Sprintf(", and %d more answers, not named", alice.More)) {
		t.Fatalf("Alice's last note: %q", last)
	}
}

// A note of a list Mattermost refuses for good is dropped with its asks'
// ids in the log.
func TestARefusedListNoteLogsItsAsks(t *testing.T) {
	m, sink, _, answers := answerMirror(t)
	logs := logTo(m)
	answers.folds["home"] = map[string]Fold{"bob": {Due: 1, Seq: 5, Asks: []FoldedAsk{{Ask: 7, Choice: "go"}}}}
	sink.err = &Refused{Status: 413, Err: errors.New("too large")}
	if err := m.FlushFolded(context.Background(), channel); err != nil || len(answers.folds["home"]) != 0 {
		t.Fatalf("a refused list: %v %+v", err, answers.folds["home"])
	}
	if !strings.Contains(logs.String(), `asks="n1:home:7 go"`) {
		t.Fatalf("the log: %s", logs)
	}
}

// A note Mattermost refuses for good leaves its answer pending; the person's
// next answer, the same choice included, is no repeat and gets its note.
func TestAnAnswerAfterARefusedNoteIsNoted(t *testing.T) {
	m, sink, _, answers := answerMirror(t)
	sink.err = &Refused{Status: 413, Err: errors.New("too large")}
	err := m.ConsoleAnswer(context.Background(), channel, "alice~k", 9, answeredAt, answerBody(7, "go"))
	var refusedErr *Refused
	if !errors.As(err, &refusedErr) {
		t.Fatalf("a refused note: %v", err)
	}
	key := fmt.Sprint("home", uint64(7), "alice~k")
	if a := answers.m[key]; a.Pending != 9 || a.Choice != "go" || a.Noted {
		t.Fatalf("the refused answer's key: %+v", a)
	}
	// the reader moved past it; the same answer again is a new one
	sink.err = nil
	consoleAnswer(t, m, "alice~k", 10, answerBody(7, "go"))
	if len(sink.posts) != 1 || !strings.Contains(sink.posts[0].text, "by @alice: go") {
		t.Fatalf("after the refused note: %+v", sink.posts)
	}
	if a := answers.m[key]; a.Pending != 0 || !a.Noted {
		t.Fatalf("the key after the note: %+v", a)
	}
	// and a repeat of that one is a repeat again
	consoleAnswer(t, m, "alice~k", 11, answerBody(7, "go"))
	if len(sink.posts) != 1 {
		t.Fatalf("a repeat noted: %d", len(sink.posts))
	}
}

// #654: the note names the chosen answer's own text, the wire choice after it in
// brackets; go and no stand for the first and second of two answers, A to D for
// three or four in order. Unknown answers keep the wire choice as before.
func TestChoiceTextMapsTheWireChoiceToTheAsksAnswer(t *testing.T) {
	for _, c := range []struct {
		choice  string
		answers []string
		want    string
	}{
		{"go", []string{"ok", "later"}, "ok"},
		{"no", []string{"ok", "later"}, "later"},
		{"A", []string{"x", "y", "z"}, "x"},
		{"C", []string{"x", "y", "z"}, "z"},
		{"D", []string{"x", "y", "z"}, ""},       // no fourth answer
		{"D", []string{"w", "x", "y", "z"}, "z"}, // four
		{"A", []string{"ok", "later"}, ""},       // two answers take go and no only
		{"go", []string{"x", "y", "z"}, ""},      // three take A to C only
		{"go", nil, ""},                          // an ask mirrored before #654
		{"a", []string{"x", "y", "z"}, ""},
		{"AB", []string{"x", "y", "z"}, ""},
	} {
		if got := ChoiceText(c.choice, c.answers); got != c.want {
			t.Errorf("ChoiceText(%q, %q) = %q, want %q", c.choice, c.answers, got, c.want)
		}
	}
}

func TestTheNoteNamesTheChosenAnswersTextFromTheAsksCopy(t *testing.T) {
	m, sink, st, _ := answerMirror(t)
	st.posts[7] = Post{ID: "askpost", Answers: []string{"ok", "later @\u200ball"}} // as askAnswers keeps it
	consoleAnswer(t, m, "alice~k", 9, answerBody(7, "go"))
	want := "answered in the console by @alice: \"ok\" (go) at 2026-12-05 13:03:07 UTC"
	if len(sink.posts) != 1 || sink.posts[0].text != want {
		t.Fatalf("note %+v, want %q", sink.posts, want)
	}
	// an answer's text is the agent's: a mention in it stays plain
	consoleAnswer(t, m, "alice~k", 10, answerBody(7, "no"))
	if len(sink.posts) != 2 || !strings.Contains(sink.posts[1].text, ": \"later @​all\" (no) at ") {
		t.Fatalf("the second note: %+v", sink.posts)
	}
}
