package mirror

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/dembaca/choirbus/services/bridge/internal/message"
)

// RT-6.11, plan B piece 6: the bridge posts an ask the agent sent over NATS
// with its card and the one mention of the person it asks.

type fakeSwitches map[int]bool

func (f fakeSwitches) On(piece int, channel string) bool { return channel == "home" && f[piece] }

type fakePeople struct {
	people map[string]bool
	asked  []string
	err    error
}

func (f *fakePeople) Person(_ context.Context, name string) (string, error) {
	f.asked = append(f.asked, name)
	if f.err != nil {
		return "", f.err
	}
	if f.people[name] {
		return "id-" + name, nil
	}
	return "", nil
}

// fakeDirectory binds accounts to anchors, as the login service's records.
type fakeDirectory map[string]string

func (d fakeDirectory) Anchor(id string) string { return d[id] }

const askCardJSON = `[{"color":"#e8a317","fallback":"dembaca: Merge #42?","title":"Merge #42?",` +
	`"fields":[{"title":"From","value":"@agent-a","short":true},{"title":"Decision","value":"merge it, @all","short":false},` +
	`{"title":"Answer","value":"👍 = go · 👎 = no-go · or reply in this thread","short":false}]}]`

func askMsg(text string, extra map[string]any) message.Msg {
	props := map[string]any{"x_a2a_kind": "ask", "x_ask_to": "dembaca", "x_ask_card": askCardJSON,
		"x_ask_answers": `["go","no-go"]`}
	for k, v := range extra {
		props[k] = v
	}
	return message.Msg{Kind: message.Post, Text: text, Props: props}
}

func askMirror(t *testing.T, on bool) (*Mirror, *fakeSink, *fakePeople) {
	t.Helper()
	m, sink, _ := newMirror(t)
	m.Prefix = "x_"
	m.Switches = fakeSwitches{AskPiece: on}
	people := &fakePeople{people: map[string]bool{"dembaca": true}}
	m.People = people
	m.Directory = fakeDirectory{"id-dembaca": "dembaca"}
	return m, sink, people
}

func TestWithPiece6OnAnAskKeepsItsOneMentionAndPostsItsCard(t *testing.T) {
	m, sink, people := askMirror(t, true)
	if err := m.Handle(context.Background(), channel, "agent-a", 7, askMsg("❓ @dembaca and @bob, @channel", nil)); err != nil {
		t.Fatal(err)
	}
	got := sink.posts[0]
	if !strings.Contains(got.text, "❓ @dembaca and @​bob, @​channel") {
		t.Fatalf("the ask's own mention only: %q", got.text)
	}
	cards, ok := got.props["attachments"].([]any)
	if !ok || len(cards) != 1 {
		t.Fatalf("no card: %+v", got.props)
	}
	c := cards[0].(map[string]any)
	if c["title"] != "Merge #42?" || c["color"] != "#e8a317" {
		t.Fatalf("card: %+v", c)
	}
	fields := c["fields"].([]any)
	if v := fields[1].(map[string]any)["value"]; v != "merge it, @​all" {
		t.Fatalf("a mention in the card would notify: %q", v)
	}
	for _, k := range []string{"x_ask_card", "x_ask_to", "x_ask_answers"} {
		if _, ok := got.props[k]; ok {
			t.Fatalf("%s reached Mattermost: %+v", k, got.props)
		}
	}
	if got.props["x_nats_id"] != "n1:home:7" || got.props["x_a2a_kind"] != "ask" {
		t.Fatalf("props: %+v", got.props)
	}
	// a second ask to the same person: the lookup is remembered
	if err := m.Handle(context.Background(), channel, "agent-a", 8, askMsg("❓ @dembaca", nil)); err != nil {
		t.Fatal(err)
	}
	if len(people.asked) != 1 {
		t.Fatalf("looked up again: %v", people.asked)
	}
}

// #654: the ask's own answers are kept with its copy, for a console answer's note;
// a list of another shape, or a post that is no ask, keeps none.
func TestAnAsksCopyKeepsItsAnswers(t *testing.T) {
	m, _, _ := askMirror(t, true)
	st := m.Store.(*fakeStore)
	for seq, c := range map[uint64]struct {
		msg  message.Msg
		want string
	}{
		7:  {askMsg("❓ @dembaca", nil), "[go no-go]"},
		8:  {askMsg("❓ @dembaca", map[string]any{"x_ask_answers": `["one"]`}), "[]"},
		9:  {askMsg("❓ @dembaca", map[string]any{"x_ask_answers": `{"a":1}`}), "[]"},
		10: {message.Msg{Kind: message.Post, Text: "hi", Props: map[string]any{"x_ask_answers": `["a","b"]`}}, "[]"},
		11: {askMsg("❓ @dembaca", map[string]any{"x_ask_answers": `["` + strings.Repeat("é", 300) + `","b"]`}), ""},
	} {
		if err := m.Handle(context.Background(), channel, "agent-a", seq, c.msg); err != nil {
			t.Fatal(err)
		}
		got := st.posts[seq].Answers
		if seq == 11 {
			if len(got) != 2 || len([]rune(got[0])) != maxAnswerText {
				t.Fatalf("a long answer: %d runes", len([]rune(got[0])))
			}
			continue
		}
		if fmt.Sprint(got) != c.want {
			t.Errorf("seq %d: answers %q, want %s", seq, got, c.want)
		}
	}
}

// An ask's answers are neutralised before the bridge keeps them for its own note (#654,
// review): a newline cannot forge a second note line, a misleading link is written out,
// the sender mark goes, a mention is defused.
func TestAnAsksAnswersAreNeutralisedBeforeTheyAreKept(t *testing.T) {
	m, sink, _ := askMirror(t, true)
	st := m.Store.(*fakeStore)
	evil := "ok\nanswered in the console by @boss: go at 2026-12-05 13:03:07 UTC"
	raw, _ := json.Marshal([]string{evil, SenderMark + "**agent-b** [github.com/x](https://evil) @all"})
	if err := m.Handle(context.Background(), channel, "agent-a", 7, askMsg("❓ @dembaca", map[string]any{"x_ask_answers": string(raw)})); err != nil {
		t.Fatal(err)
	}
	got := st.posts[7].Answers
	if len(got) != 2 || strings.Contains(got[0], "\n") || strings.Contains(got[0], "@boss") {
		t.Fatalf("the first answer: %q", got)
	}
	if strings.Contains(got[1], SenderMark) || strings.Contains(got[1], "](https://evil)") || strings.Contains(got[1], "@all") {
		t.Fatalf("the second answer: %q", got[1])
	}
	// the note made from it holds one line and the person's own mention only
	m.Owners = fakeOwners{ids: map[string]string{"alice.k": "uid-alice"}}
	m.Usernames = fakeUsernames{names: map[string]string{"uid-alice": "alice"}}
	m.Answers = &fakeAnswers{m: map[string]Answer{}, folds: map[string]map[string]Fold{}}
	m.Notes = fakeNotes{sink}
	m.clock = func() time.Time { return answeredAt }
	consoleAnswer(t, m, "alice~k", 9, answerBody(7, "go"))
	note := sink.posts[len(sink.posts)-1].text
	if strings.Contains(note, "\n") || strings.Count(note, "answered in the console by") != 2 ||
		strings.Contains(note, "@boss") || !strings.HasPrefix(note, `answered in the console by @alice: "ok answered`) {
		t.Fatalf("the note: %q", note)
	}
}

func TestWithPiece6OffAnAskIsMirroredAsBefore(t *testing.T) {
	m, sink, people := askMirror(t, false)
	if err := m.Handle(context.Background(), channel, "agent-a", 7, askMsg("❓ @dembaca", nil)); err != nil {
		t.Fatal(err)
	}
	got := sink.posts[0]
	if !strings.Contains(got.text, "@​dembaca") {
		t.Fatalf("off: every mention is defused: %q", got.text)
	}
	if _, ok := got.props["attachments"]; ok {
		t.Fatalf("off: no card: %+v", got.props)
	}
	if len(people.asked) != 0 {
		t.Fatalf("off: no lookup: %v", people.asked)
	}
	// and the same with no switches at all
	m.Switches = nil
	if err := m.Handle(context.Background(), channel, "agent-a", 8, askMsg("❓ @dembaca", nil)); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(sink.posts[1].text, "@​dembaca") {
		t.Fatalf("no switches: defused: %q", sink.posts[1].text)
	}
}

func TestAnAsksMentionNeedsAPersonNamedOnItsFirstLine(t *testing.T) {
	cases := []struct {
		name  string
		text  string
		props map[string]any
	}{
		{"a bot", "❓ @agent-c", map[string]any{"x_ask_to": "agent-c"}},
		{"a group", "❓ @channel", map[string]any{"x_ask_to": "channel"}},
		{"not on the first line", "❓ ask\n@dembaca", nil},
		{"a longer name", "❓ @dembaca2", nil},
		{"not an ask", "@dembaca hi", map[string]any{"x_a2a_kind": "TASK"}},
		{"no username", "❓ @dembaca", map[string]any{"x_ask_to": "Not A Name!"}},
	}
	for _, tc := range cases {
		m, sink, _ := askMirror(t, true)
		if err := m.Handle(context.Background(), channel, "agent-a", 7, askMsg(tc.text, tc.props)); err != nil {
			t.Fatal(tc.name, err)
		}
		if strings.Contains(strings.ReplaceAll(sink.posts[0].text, "@​", ""), "@") {
			t.Fatalf("%s: a mention kept: %q", tc.name, sink.posts[0].text)
		}
	}
	// a reminder in the ask's thread keeps its mention, and has no card
	m, sink, _ := askMirror(t, true)
	reminder := askMsg("⏰ @dembaca — reminder", map[string]any{"x_a2a_kind": "reminder"})
	root := uint64(7)
	reminder.Root = &root
	if err := m.Handle(context.Background(), channel, "agent-a", 9, reminder); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(sink.posts[0].text, "⏰ @dembaca —") {
		t.Fatalf("reminder: %q", sink.posts[0].text)
	}
	if _, ok := sink.posts[0].props["attachments"]; ok {
		t.Fatalf("a reminder has no card: %+v", sink.posts[0].props)
	}
}

func TestAFailedLookupIsTriedAgainOnlyWhenItMaySucceed(t *testing.T) {
	for _, err := range []error{errors.New("connection refused"), statusErr(502), statusErr(429)} {
		m, sink, people := askMirror(t, true)
		people.err = err
		if got := m.Handle(context.Background(), channel, "agent-a", 7, askMsg("❓ @dembaca", nil)); got == nil {
			t.Fatalf("%v: a transient failure must fail the message, so the reader retries it", err)
		}
		if len(sink.posts) != 0 {
			t.Fatalf("%v: posted without the mention: %+v", err, sink.posts)
		}
	}
	// any other refusal (a forged ask of a name Mattermost refuses) stalls nothing: plain
	for _, code := range []int{400, 403, 404} {
		m, sink, people := askMirror(t, true)
		people.err = statusErr(code)
		if err := m.Handle(context.Background(), channel, "agent-a", 7, askMsg("❓ @dembaca", nil)); err != nil {
			t.Fatalf("%d: %v", code, err)
		}
		if !strings.Contains(sink.posts[0].text, "@\u200bdembaca") {
			t.Fatalf("%d: %q", code, sink.posts[0].text)
		}
	}
}

func TestOnlyAPersonTheDirectoryBindsIsMentioned(t *testing.T) {
	m, sink, _ := askMirror(t, true)
	m.Directory = fakeDirectory{} // an active person, but no account record binds the account
	if err := m.Handle(context.Background(), channel, "agent-a", 7, askMsg("❓ @dembaca", nil)); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(sink.posts[0].text, "@\u200bdembaca") {
		t.Fatalf("an unbound person was mentioned: %q", sink.posts[0].text)
	}
	m.Directory = nil
	if err := m.Handle(context.Background(), channel, "agent-a", 8, askMsg("❓ @dembaca", nil)); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(sink.posts[1].text, "@\u200bdembaca") {
		t.Fatalf("no directory: %q", sink.posts[1].text)
	}
}

func TestAReminderWithoutARootMentionsNobody(t *testing.T) {
	m, sink, people := askMirror(t, true)
	msg := askMsg("⏰ @dembaca — reminder", map[string]any{"x_a2a_kind": "reminder"})
	if err := m.Handle(context.Background(), channel, "agent-a", 7, msg); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(sink.posts[0].text, "@\u200bdembaca") || len(people.asked) != 0 {
		t.Fatalf("a top-level reminder: %q %v", sink.posts[0].text, people.asked)
	}
	// nor does an ask in a thread
	root := uint64(3)
	ask := askMsg("❓ @dembaca", nil)
	ask.Root = &root
	if err := m.Handle(context.Background(), channel, "agent-a", 8, ask); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(sink.posts[1].text, "@\u200bdembaca") {
		t.Fatalf("an ask in a thread: %q", sink.posts[1].text)
	}
}

func TestASendersKeptMentionsAreLimitedPerHour(t *testing.T) {
	m, sink, _ := askMirror(t, true)
	for i := 0; i < MentionsPerHour+2; i++ {
		if err := m.Handle(context.Background(), channel, "agent-a", uint64(10+i), askMsg("❓ @dembaca", nil)); err != nil {
			t.Fatal(err)
		}
	}
	kept := 0
	for _, p := range sink.posts {
		if !strings.Contains(p.text, "@\u200b") {
			kept++
		}
	}
	if kept != MentionsPerHour {
		t.Fatalf("kept %d mentions, want %d", kept, MentionsPerHour)
	}
	// another sender has its own count
	if err := m.Handle(context.Background(), channel, "agent-c", 99, askMsg("❓ @dembaca", nil)); err != nil {
		t.Fatal(err)
	}
	if strings.Contains(sink.posts[len(sink.posts)-1].text, "@\u200b") {
		t.Fatalf("agent-c: %q", sink.posts[len(sink.posts)-1].text)
	}
}

// A create that fails is tried again with the same message: the retry spends
// no second unit of the sender's mention limit (#287).
func TestARetriedAskSpendsItsMentionOnlyOnce(t *testing.T) {
	m, sink, _ := askMirror(t, true)
	for i := 0; i < MentionsPerHour-1; i++ {
		if err := m.Handle(context.Background(), channel, "agent-a", uint64(10+i), askMsg("❓ @dembaca", nil)); err != nil {
			t.Fatal(err)
		}
	}
	sink.err = errors.New("create failed")
	for i := 0; i < 3; i++ {
		if err := m.Handle(context.Background(), channel, "agent-a", 500, askMsg("❓ @dembaca", nil)); err == nil {
			t.Fatal("the create failed: want an error to retry")
		}
	}
	sink.err = nil
	before := len(sink.posts)
	if err := m.Handle(context.Background(), channel, "agent-a", 500, askMsg("❓ @dembaca", nil)); err != nil {
		t.Fatal(err)
	}
	if err := m.Handle(context.Background(), channel, "agent-a", 501, askMsg("❓ @dembaca", nil)); err != nil {
		t.Fatal(err)
	}
	if strings.Contains(sink.posts[before].text, "@\u200b") {
		t.Fatalf("the retried ask lost its mention: %q", sink.posts[before].text)
	}
	// the limit's last unit went to the retried ask once: the next ask is plain
	if !strings.Contains(sink.posts[before+1].text, "@\u200b") {
		t.Fatalf("the limit was not spent once: %q", sink.posts[before+1].text)
	}
}

// A card that breaks a rule is left out, but the copy keeps the question (#621): a
// stand-in card with the ask card's title, else its fallback; none when the text
// names neither.
func TestACardThatBreaksARuleIsLeftOutButNotItsQuestion(t *testing.T) {
	for bad, kept := range map[string]string{
		`not json`: "",
		`[]`:       "",
		`[{"color":"#000000","fallback":"Merge #42?","fields":[]}]`:                                                                                      "Merge #42?",
		`[{"color":"#e8a317","fallback":"f","title":"Go, @all?","fields":[],"author_icon":"http://x"}]`:                                                  "Go, @​all?",
		`[{"color":"#e8a317","fallback":"x","fields":[{"title":"t","value":"v","short":false,"x":1}]}]`:                                                  "x",
		`[{"color":"#e8a317","fallback":"x","fields":[]},{"color":"#e8a317","fallback":"y","fields":[]},{"color":"#e8a317","fallback":"z","fields":[]}]`: "x",
		`[{"color":"#e8a317","fallback":"x","fields":[]}] trailing`:                                                                                      "",
		`[{"color":"#e8a317","title":7,"fallback":"   ","fields":[]}]`:                                                                                   "",
	} {
		if _, err := Card(bad); err == nil {
			t.Errorf("accepted: %.80s", bad)
		}
		m, sink, _ := askMirror(t, true)
		if err := m.Handle(context.Background(), channel, "agent-a", 7, askMsg("❓ @dembaca", map[string]any{"x_ask_card": bad})); err != nil {
			t.Fatal(err)
		}
		if !strings.Contains(sink.posts[0].text, "❓ @dembaca") {
			t.Fatalf("the mention: %q", sink.posts[0].text)
		}
		got, ok := sink.posts[0].props["attachments"].([]any)
		if kept == "" {
			if ok {
				t.Errorf("%.60s: a stand-in from nothing: %+v", bad, got)
			}
			continue
		}
		if !ok || len(got) != 1 || got[0].(map[string]any)["title"] != kept {
			t.Errorf("%.60s: the stand-in %+v, want the title %q", bad, got, kept)
		}
	}
	// a debug card after the ask's own is kept
	got, err := Card(`[{"color":"#d24b4e","fallback":"a","fields":[]},{"color":"#8b8b8b","fallback":"MCP debug","title":"debug","fields":[]}]`)
	if err != nil || len(got) != 2 {
		t.Fatalf("debug card: %v %v", got, err)
	}
}

func TestTheOwnBotKeepsTheAsksMentionToo(t *testing.T) {
	m, _, _ := askMirror(t, true)
	own := &fakeSink{}
	m.Bots = &fakeBots{own: map[string]*fakeSink{"agent-a": own}}
	if err := m.Handle(context.Background(), channel, "agent-a", 7, askMsg("❓ @dembaca, see @bob", nil)); err != nil {
		t.Fatal(err)
	}
	if len(own.posts) != 1 || own.posts[0].text != "❓ @dembaca, see @​bob — Merge #42?" {
		t.Fatalf("own bot: %+v", own.posts)
	}
	if _, ok := own.posts[0].props["attachments"]; !ok {
		t.Fatalf("own bot: no card: %+v", own.posts[0].props)
	}
}

// memberPeople is fakePeople with the channel members (mirror.Members).
type memberPeople struct {
	*fakePeople
	members map[string]bool
	err     error
}

func (f memberPeople) Member(_ context.Context, _, id string) (bool, error) {
	return f.members[id], f.err
}

// RT-6.11 step 7: a kept mention of a person outside the home is logged and
// still posted (not needed for safety; the owner's decision on #281).
func TestAMentionOfAPersonOutsideTheHomeIsLoggedNotChanged(t *testing.T) {
	for name, tc := range map[string]struct {
		members map[string]bool
		err     error
		log     string
	}{
		"a member":  {map[string]bool{"id-dembaca": true}, nil, ""},
		"no member": {nil, nil, "no member of the home"},
		"not read":  {nil, errors.New("down"), "membership was not read"},
	} {
		t.Run(name, func(t *testing.T) {
			m, sink, people := askMirror(t, true)
			var buf bytes.Buffer
			m.Log = slog.New(slog.NewTextHandler(&buf, nil))
			m.People = memberPeople{fakePeople: people, members: tc.members, err: tc.err}
			if err := m.Handle(context.Background(), channel, "agent-a", 7, askMsg("❓ @dembaca", nil)); err != nil {
				t.Fatal(err)
			}
			if !strings.Contains(sink.posts[0].text, "❓ @dembaca") || strings.Contains(sink.posts[0].text, "@​dembaca") {
				t.Fatalf("the mention changed: %q", sink.posts[0].text)
			}
			got := buf.String()
			if logged := strings.Contains(got, "membership") || strings.Contains(got, "no member"); logged != (tc.log != "") || !strings.Contains(got, tc.log) {
				t.Fatalf("log %q, want %q", got, tc.log)
			}
		})
	}
}

// A card too long for MaxCard is cut to fit, never left out (#621): first the debug
// card after it goes, then its longest texts are cut and marked.
func TestATooLongCardIsCutToFitNotLeftOut(t *testing.T) {
	long := strings.Repeat("a", MaxCard+1)
	got, err := Card(`[{"color":"#e8a317","fallback":"` + long + `","title":"Merge #42?","fields":[]}]`)
	if err != nil || len(got) != 1 {
		t.Fatalf("a long fallback: %v %v", got, err)
	}
	if c := got[0].(map[string]any); c["title"] != "Merge #42?" || !strings.HasSuffix(c["fallback"].(string), cutMark) {
		t.Fatalf("the cut card: %.200v", c)
	}
	ctx := strings.Repeat("b", MaxCard-100)
	debug := `{"color":"#8b8b8b","fallback":"MCP debug","title":"debug","fields":[{"title":"t","value":"` +
		strings.Repeat("d", 500) + `","short":false}]}`
	// fits without the debug card: the ask's own stays whole
	got, err = Card(`[{"color":"#e8a317","fallback":"f","title":"Q?","fields":[{"title":"Context","value":"` + ctx + `","short":false}]},` + debug + `]`)
	if err != nil || len(got) != 1 || strings.Contains(fmt.Sprint(got), cutMark) {
		t.Fatalf("the debug card first: %d cards, %v", len(got), err)
	}
	// two long fields: the longest is cut first, then the next, until it fits
	two := `[{"color":"#d24b4e","fallback":"f","title":"Q?","fields":[` +
		`{"title":"Context","value":"` + strings.Repeat("c", MaxCard) + `","short":false},` +
		`{"title":"Recommendation","value":"` + strings.Repeat("r", MaxCard/2) + `","short":false},` +
		`{"title":"Answer","value":"👍 = go · 👎 = no-go","short":false}]}]`
	got, err = Card(two)
	if err != nil {
		t.Fatal(err)
	}
	c := got[0].(map[string]any)
	n := 0
	for _, f := range c["fields"].([]any) {
		n += len([]rune(f.(map[string]any)["value"].(string))) + len([]rune(f.(map[string]any)["title"].(string)))
	}
	n += len([]rune(c["title"].(string))) + len([]rune(c["fallback"].(string)))
	if n > MaxCard || c["title"] != "Q?" || c["fields"].([]any)[2].(map[string]any)["value"] != "👍 = go · 👎 = no-go" {
		t.Fatalf("%d characters, the card: %.300v", n, c)
	}
	// many short texts that cannot be cut: left out, the question kept as a stand-in
	var fs []string
	for range maxCardFields {
		fs = append(fs, `{"title":"`+strings.Repeat("t", MaxCard/maxCardFields)+`","value":"v","short":true}`)
	}
	many := `[{"color":"#e8a317","fallback":"f","title":"Q?","fields":[` + strings.Join(fs, ",") + `]}]`
	if _, err := Card(many); err == nil {
		t.Fatal("too many long field titles were accepted")
	}
	if tc := TitleCard(many); len(tc) != 1 || tc[0].(map[string]any)["title"] != "Q?" {
		t.Fatalf("the stand-in: %v", tc)
	}
}

// The debug card the MCP server adds after an ask's own carries its body as `text`
// (RT-6.31 step 5): the bridge takes it, neutralised, so an ask with debug on keeps its
// card (#621, #608).
func TestTheDebugCardsTextIsTaken(t *testing.T) {
	got, err := Card(`[{"color":"#e8a317","fallback":"f","title":"Q?","fields":[]},` +
		`{"color":"#8b8b8b","title":"debug","fallback":"MCP debug","text":"woken by @dembaca"}]`)
	if err != nil || len(got) != 2 || got[1].(map[string]any)["text"] != "woken by @​dembaca" {
		t.Fatalf("the debug card: %v %v", got, err)
	}
}

// Every copy that goes without an ask's card says why in the log, with the post (#621):
// before, three of the ways left only the mention and nothing in the log.
func TestEverySkippedCardIsLogged(t *testing.T) {
	for name, c := range map[string]struct {
		on  bool
		msg message.Msg
		why string
	}{
		"piece 6 off": {false, askMsg("❓ @dembaca", nil), "asks are off in this home"},
		"a reply":     {true, func() message.Msg { r := uint64(3); m := askMsg("❓ @dembaca", nil); m.Root = &r; return m }(), "no top-level ask"},
		"no card":     {true, askMsg("❓ @dembaca", map[string]any{"x_ask_card": 7}), "carries no card"},
		"a bad card":  {true, askMsg("❓ @dembaca", map[string]any{"x_ask_card": `[]`}), "one or two cards"},
	} {
		m, _, _ := askMirror(t, c.on)
		var buf bytes.Buffer
		m.Log = slog.New(slog.NewTextHandler(&buf, nil))
		if err := m.Handle(context.Background(), channel, "agent-a", 7, c.msg); err != nil {
			t.Fatal(err)
		}
		if log := buf.String(); !strings.Contains(log, "an ask's card is left out") ||
			!strings.Contains(log, c.why) || !strings.Contains(log, "post=n1:home:7") {
			t.Errorf("%s: the log %q", name, log)
		}
	}
	// a copy with its card logs nothing of the kind
	m, _, _ := askMirror(t, true)
	var buf bytes.Buffer
	m.Log = slog.New(slog.NewTextHandler(&buf, nil))
	if err := m.Handle(context.Background(), channel, "agent-a", 7, askMsg("❓ @dembaca", nil)); err != nil {
		t.Fatal(err)
	}
	if strings.Contains(buf.String(), "left out") {
		t.Fatalf("a good card logged: %q", buf.String())
	}
}

// An ask's copy repeats its question after the mention (#621): Mattermost's search and a
// mention's notification read the text, never the card. Neutralised as the card's title,
// cut to maxQuestionLine; not for a reminder or a first line that holds it already.
func TestAnAsksCopyCarriesItsQuestionInItsText(t *testing.T) {
	m, sink, _ := askMirror(t, true)
	card := func(title string) string {
		return `[{"color":"#e8a317","fallback":"f","title":` + strconv.Quote(title) + `,"fields":[]}]`
	}
	for seq, c := range map[uint64]struct{ text, card, want string }{
		7:  {"👑 🙋 @dembaca", card("Quality goals: keep\nthe four, @all?"), "👑 🙋 @dembaca — Quality goals: keep the four, @\u200ball?"},
		8:  {"🙋 @dembaca — **Merge #42?**", card("Merge #42?"), "🙋 @dembaca — **Merge #42?**"},
		9:  {"🙋 @dembaca", `[{"color":"#e8a317","fallback":"f","fields":[]}]`, "🙋 @dembaca"},
		10: {"🙋 @dembaca\nmore", card(strings.Repeat("q", 400)), "🙋 @dembaca — " + strings.Repeat("q", maxQuestionLine) + "…\nmore"},
		// a card the bridge cannot take: its stand-in's question, the same line
		11: {"🙋 @dembaca", `[{"color":"#000000","title":"Go?","fallback":"f","fields":[]}]`, "🙋 @dembaca — Go?"},
	} {
		if err := m.Handle(context.Background(), channel, "agent-a", seq, askMsg(c.text, map[string]any{"x_ask_card": c.card})); err != nil {
			t.Fatal(err)
		}
		got := sink.posts[len(sink.posts)-1].text
		if !strings.HasSuffix(got, c.want) {
			t.Errorf("seq %d: %q, want it to end %q", seq, got, c.want)
		}
	}
}

// A post that is no ask carries its debug card as `debug_card` (RT-6.31 step 5, #608):
// the copy shows it in grey, neutralised; the prop itself never reaches Mattermost, and
// a card of another shape is left out.
func TestAPostsDebugCardIsPostedInGrey(t *testing.T) {
	m, sink, _ := askMirror(t, true)
	good := `{"color":"#8b8b8b","title":"debug","fallback":"MCP debug","text":"woken by @dembaca"}`
	for seq, c := range map[uint64]struct {
		raw  string
		kept bool
	}{
		7:  {good, true},
		8:  {`{"color":"#e8a317","title":"debug","fallback":"MCP debug","text":"x"}`, false},
		9:  {`{"color":"#8b8b8b","title":"Merge?","fallback":"MCP debug","text":"x"}`, false},
		10: {`{"color":"#8b8b8b","title":"debug","fallback":"MCP debug","text":"x","fields":[{"title":"a","value":"b","short":false}]}`, false},
		11: {`{"color":"#8b8b8b","title":"debug","fallback":"MCP debug","text":"` + strings.Repeat("x", MaxDebugCard+1) + `"}`, false},
		12: {`[` + good + `]`, false},
		13: {good + ` x`, false},
	} {
		msg := message.Msg{Kind: message.Post, Text: "RESULT done",
			Props: map[string]any{"x_a2a_kind": "RESULT", "x_debug_card": c.raw}}
		if err := m.Handle(context.Background(), channel, "agent-a", seq, msg); err != nil {
			t.Fatal(err)
		}
		p := sink.posts[len(sink.posts)-1]
		if _, ok := p.props["x_debug_card"]; ok {
			t.Fatalf("seq %d: the prop reached Mattermost", seq)
		}
		got, ok := p.props["attachments"].([]any)
		if ok != c.kept {
			t.Errorf("seq %d: attachments %v, want kept %v", seq, got, c.kept)
			continue
		}
		if ok && got[0].(map[string]any)["text"] != "woken by @\u200bdembaca" {
			t.Errorf("seq %d: the card %v", seq, got)
		}
	}
	// an ask's own card holds its debug card: a debug_card beside it adds nothing
	if err := m.Handle(context.Background(), channel, "agent-a", 20, askMsg("🙋 @dembaca", map[string]any{"x_debug_card": good})); err != nil {
		t.Fatal(err)
	}
	if got := sink.posts[len(sink.posts)-1].props["attachments"].([]any); len(got) != 1 || got[0].(map[string]any)["color"] != "#e8a317" {
		t.Fatalf("the ask's cards: %v", got)
	}
}

// #723, RT-6.15 step 7: the post ids in an ask's card are linked like the post's text, in the
// same session: its fields' values only, never the title (the question line),
// the fallback or a field's title; a card the links would push past MaxCard keeps
// its ids as text.
func TestAnAsksCardLinksItsIdsInTheSameSessionAsTheText(t *testing.T) {
	m, sink, _ := askMirror(t, true)
	links := &fakePostLinks{}
	m.PostLinks = links
	raw := `[{"color":"#e8a317","fallback":"see ID","title":"Merge ID?","fields":[` +
		`{"title":"Context ID","value":"brief ID","short":false}]}]`
	if err := m.Handle(context.Background(), channel, "agent-a", 7, askMsg("🙋 @dembaca see ID", map[string]any{"x_ask_card": raw})); err != nil {
		t.Fatal(err)
	}
	got := sink.posts[len(sink.posts)-1]
	c := got.props["attachments"].([]any)[0].(map[string]any)
	f := c["fields"].([]any)[0].(map[string]any)
	if f["value"] != "brief [post](/team/pl/ID)" {
		t.Fatalf("the field's value: %q", f["value"])
	}
	if f["title"] != "Context ID" || c["title"] != "Merge ID?" || c["fallback"] != "see ID" {
		t.Fatalf("linked where it must not: %+v", c)
	}
	if !strings.Contains(got.text, "see [post](/team/pl/ID)") {
		t.Fatalf("the text: %q", got.text)
	}
	if links.sessions != 1 {
		t.Fatalf("%d sessions for one post, want one shared by its text and its card", links.sessions)
	}
	// linked past MaxCard: the ids stay text, the card is posted as without links
	long := strings.Repeat("x", MaxCard-60)
	raw = `[{"color":"#e8a317","fallback":"f","title":"Q?","fields":[` +
		`{"title":"Context","value":"` + long + ` ID ID ID","short":false}]}]`
	if err := m.Handle(context.Background(), channel, "agent-a", 8, askMsg("🙋 @dembaca", map[string]any{"x_ask_card": raw})); err != nil {
		t.Fatal(err)
	}
	c = sink.posts[len(sink.posts)-1].props["attachments"].([]any)[0].(map[string]any)
	if v := c["fields"].([]any)[0].(map[string]any)["value"].(string); strings.Contains(v, "/team/pl/") || !strings.HasSuffix(v, " ID ID ID") {
		t.Fatalf("a card past MaxCard with its links: %q", v[len(v)-40:])
	}
}
