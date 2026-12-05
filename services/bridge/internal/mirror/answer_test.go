package mirror

// RT-6.42 step 14 (#285, RISK-12): every console answer is noted in the ask's
// Mattermost thread by the bridge's bot, naming the person its subject's
// anchor is bound to, never the body's name.

import (
	"context"
	"errors"
	"fmt"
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

type fakeAnswers map[string]Answer

func (f fakeAnswers) Answer(_ context.Context, home string, ask uint64, token string) (Answer, bool, error) {
	a, ok := f[fmt.Sprint(home, ask, token)]
	return a, ok, nil
}
func (f fakeAnswers) SetAnswer(_ context.Context, home string, ask uint64, token string, a Answer) error {
	f[fmt.Sprint(home, ask, token)] = a
	return nil
}

var answeredAt = time.Date(2026, 12, 5, 14, 3, 7, 0, time.FixedZone("CET", 3600))

const answerCard = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

func answerBody(ask int, choice string) []byte {
	return []byte(fmt.Sprintf(`{"v":1,"kind":"answer","ask":%d,"choice":%q,"card":%q,"name":"Mallory"}`,
		ask, choice, answerCard))
}

// answerMirror has the ask n1:home:7 mirrored as the Mattermost post "askpost",
// and the anchor alice.k bound to the account alice.
func answerMirror(t *testing.T) (*Mirror, *fakeSink, *fakeStore, fakeAnswers) {
	m, sink, st := newMirror(t)
	answers := fakeAnswers{}
	m.Owners = fakeOwners{ids: map[string]string{"alice.k": "uid-alice"}}
	m.Usernames = fakeUsernames{names: map[string]string{"uid-alice": "alice"}}
	m.Answers = answers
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
	want := "answered in the console by @​alice: go at 2026-12-05 13:03:07 UTC"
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
	if len(sink.posts) != 3 || !strings.Contains(sink.posts[2].text, "@​bob") {
		t.Fatalf("another person: %+v", sink.posts)
	}
}

// "console go, chat 👎, console go": the second console go changes the
// person's last answer, so it is noted too (#598's rule: only repeats drop).
// Without the 👎 it would be a repeat.
func TestAChatReactionBetweenTwoConsoleAnswersCounts(t *testing.T) {
	m, sink, _, _ := answerMirror(t)
	ctx := context.Background()
	consoleAnswer(t, m, "alice~k", 9, answerBody(7, "go"))
	if err := m.ChatAnswer(ctx, "alice~k", 7, "askpost", ChoiceOf("-1")); err != nil {
		t.Fatal(err)
	}
	consoleAnswer(t, m, "alice~k", 11, answerBody(7, "go"))
	if len(sink.posts) != 2 {
		t.Fatalf("go, 👎, go: %d notes, want one per console answer", len(sink.posts))
	}
	// a 👍 in the chat, then the console's go: the same answer again
	if err := m.ChatAnswer(ctx, "alice~k", 7, "askpost", ChoiceOf("+1")); err != nil {
		t.Fatal(err)
	}
	consoleAnswer(t, m, "alice~k", 12, answerBody(7, "go"))
	if len(sink.posts) != 2 {
		t.Fatalf("👍 then the console's go: %d notes", len(sink.posts))
	}
	// a keycap is the console's letter; an unbound person's or another emoji is no answer
	for emoji, want := range map[string]string{"one": "A", "four": "D", "white_check_mark": "go", "x": "no", "eyes": ""} {
		if got := ChoiceOf(emoji); got != want {
			t.Errorf("ChoiceOf(%s) = %q, want %q", emoji, got, want)
		}
	}
	answers := m.Answers.(fakeAnswers)
	if err := m.ChatAnswer(ctx, "-", 7, "askpost", "no"); err != nil || len(answers) != 1 {
		t.Fatalf("an unbound person's reaction was kept: %v %+v", err, answers)
	}
}

func TestAConsoleAnswerAfterAStreamResetIsNew(t *testing.T) {
	m, sink, _, answers := answerMirror(t)
	answers[fmt.Sprint("home", uint64(7), "alice~k")] = Answer{Post: "oldpost", Choice: "go"}
	consoleAnswer(t, m, "alice~k", 9, answerBody(7, "go"))
	if len(sink.posts) != 1 || sink.posts[0].root != "askpost" {
		t.Fatalf("an answer kept for another post under the number: %+v", sink.posts)
	}
}

func TestAConsoleAnswerToAnUnknownAskIsARootNote(t *testing.T) {
	m, sink, st, _ := answerMirror(t)
	consoleAnswer(t, m, "alice~k", 9, answerBody(99, "go"))
	want := "n1:home:99 answered in the console by @​alice: go at 2026-12-05 13:03:07 UTC"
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

func TestAConsoleAnswerThatIsNotFormatV1MakesNoNote(t *testing.T) {
	good := string(answerBody(7, "go"))
	for name, body := range map[string]string{
		"an author key":       strings.Replace(good, `{"v":1,`, `{"v":1,"author":"bob",`, 1),
		"no name":             strings.Replace(good, `,"name":"Mallory"`, ``, 1),
		"a duplicate key":     strings.Replace(good, `"choice":"go",`, `"choice":"go","choice":"no",`, 1),
		"another choice":      string(answerBody(7, "E")),
		"no ask":              string(answerBody(0, "go")),
		"an ask in text":      strings.Replace(good, `"ask":7`, `"ask":"7"`, 1),
		"a float ask":         strings.Replace(good, `"ask":7`, `"ask":7.0`, 1),
		"another kind":        strings.Replace(good, `"answer"`, `"reaction"`, 1),
		"version 2":           strings.Replace(good, `"v":1`, `"v":2`, 1),
		"an upper card":       strings.Replace(good, answerCard, strings.ToUpper(answerCard), 1),
		"a short card":        strings.Replace(good, answerCard, answerCard[:63], 1),
		"a name of two lines": strings.Replace(good, `"Mallory"`, `"Mal\nlory"`, 1),
		"a direction mark":    strings.Replace(good, `"Mallory"`, `"Mal‮lory"`, 1),
		"a long name":         strings.Replace(good, `"Mallory"`, `"`+strings.Repeat("m", 65)+`"`, 1),
		"after the object":    good + `{}`,
		"not an object":       `[1]`,
		"too big":             strings.Replace(good, `"Mallory"`, `"`+strings.Repeat("m", 60)+`"`+strings.Repeat(" ", 1000), 1),
	} {
		m, sink, st, _ := answerMirror(t)
		consoleAnswer(t, m, "alice~k", 9, []byte(body))
		if len(sink.posts) != 0 || st.pos != 9 {
			t.Errorf("%s: notes %+v, position %d", name, sink.posts, st.pos)
		}
	}
	// the bound: 1024 bytes pass
	m, sink, _, _ := answerMirror(t)
	pad := MaxAnswer - len(good)
	consoleAnswer(t, m, "alice~k", 9, []byte(strings.Replace(good, `"v":1,`, `"v":1,`+strings.Repeat(" ", pad), 1)))
	if len(sink.posts) != 1 {
		t.Fatalf("a body of %d bytes made no note", MaxAnswer)
	}
	// no anchor: "-" or a token no login service makes
	for _, token := range []string{"-", "", "Alice", "a*b"} {
		m, sink, _, _ := answerMirror(t)
		consoleAnswer(t, m, token, 9, answerBody(7, "go"))
		if len(sink.posts) != 0 {
			t.Errorf("token %q: %+v", token, sink.posts)
		}
	}
}

func TestARedeliveredConsoleAnswerAndOneBeforeTheRecordsAreRead(t *testing.T) {
	m, sink, st, answers := answerMirror(t)
	consoleAnswer(t, m, "alice~k", 9, answerBody(7, "go"))
	// the same sequence again (an ack lost): no second note, even with the
	// answer kept forgotten
	clear(answers)
	consoleAnswer(t, m, "alice~k", 9, answerBody(7, "go"))
	if len(sink.posts) != 1 {
		t.Fatalf("a redelivery: %d notes", len(sink.posts))
	}
	// the account records not read yet: an error the reader tries again, no
	// note, the position stays
	m.Owners = fakeOwners{behind: true}
	err := m.ConsoleAnswer(context.Background(), channel, "alice~k", 10, answeredAt, answerBody(7, "no"))
	if err == nil || len(sink.posts) != 1 || st.pos != 9 {
		t.Fatalf("before the records: %v, %d notes, position %d", err, len(sink.posts), st.pos)
	}
	// a failed username read likewise
	m.Owners = fakeOwners{ids: map[string]string{"alice.k": "uid-alice"}}
	m.Usernames = fakeUsernames{err: errors.New("mattermost down")}
	if err := m.ConsoleAnswer(context.Background(), channel, "alice~k", 10, answeredAt, answerBody(7, "no")); err == nil ||
		len(sink.posts) != 1 {
		t.Fatalf("a failed read: %v, %d notes", err, len(sink.posts))
	}
	// without the account records wired: no note, logged, the position moves
	m2, sink2, st2 := newMirror(t)
	if err := m2.ConsoleAnswer(context.Background(), channel, "alice~k", 4, answeredAt, answerBody(7, "go")); err != nil ||
		len(sink2.posts) != 0 || st2.pos != 4 {
		t.Fatalf("not wired: %v %+v %d", err, sink2.posts, st2.pos)
	}
}
