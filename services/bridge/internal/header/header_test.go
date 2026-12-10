package header

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/dembaca/choirbus/services/bridge/internal/homes"
	"github.com/dembaca/choirbus/services/bridge/internal/netloc"
	"github.com/dembaca/choirbus/services/bridge/internal/presence"
	"github.com/dembaca/choirbus/services/bridge/internal/requests"
)

const (
	crownMark = "\U0001F451"
	today     = "\U0001F68C agent bus · plain post → \U0001F451 routes it · @agent → that agent · \U0001F64B = a question for you"
	endDate   = "2026-12-01 00:00Z"
)

func TestBusHeaderText(t *testing.T) {
	if OldBusHeader != today {
		t.Fatalf("got %q", OldBusHeader)
	}
}

func oldBus(name, at string) string {
	return "\U0001F68C agent bus · \U0001F451 @" + name + " since " + at + "\n" +
		"plain post → \U0001F451 routes it · @agent → that agent · \U0001F64B = a question for you"
}

func TestWithBusHeaderLimitAndSeparator(t *testing.T) {
	out := WithBusHeader(strings.Repeat("x", 2000), OldBusHeader)
	if len([]rune(out)) != HeaderMax || !strings.HasSuffix(out, OldBusHeader) || !strings.Contains(out, "…\n\n") {
		t.Fatalf("got %d runes", len([]rune(out)))
	}
	if got := WithBusHeader("", OldBusHeader); got != OldBusHeader {
		t.Fatalf("got %q", got)
	}
	if got := WithBusHeader("a\n"+OldBusHeader, OldBusHeader); got != "a\n\n"+OldBusHeader {
		t.Fatalf("got %q", got)
	}
}

func TestWithBusHeaderReplacesEveryOlderForm(t *testing.T) {
	next := OldBusHeader + " · asks → " + crownMark + " first · tasks here from " + crownMark + " of ~hub ends " + endDate
	for _, old := range []string{
		today,
		oldBus("agent-old", "22:40"),
		today + " · asks → " + crownMark + " first",
		today + " · tasks here from " + crownMark + " of ~hub ends 2026-11-20 00:00Z",
		today + " · asks → " + crownMark + " first · tasks here from " + crownMark + " of ~x ends 2026-01-01 00:00Z",
	} {
		if got := WithBusHeader("Release on Fridays\n\n"+old+"\nmore notes", next); got != "Release on Fridays\n\n"+next+"\nmore notes" {
			t.Errorf("old %q: got %q", old, got)
		}
	}
	if got := WithBusHeader("Notes\n\n"+next, today); got != "Notes\n\n"+today {
		t.Fatalf("got %q", got)
	}
}

func TestTheLongestLineStaysWithinTheLimit(t *testing.T) {
	line := OldBusHeader + " · asks → " + crownMark + " first · tasks here from " + crownMark + " of ~" +
		strings.Repeat("h", 64) + " ends " + endDate
	out := WithBusHeader(strings.Repeat("x", 2000), line)
	if len([]rune(out)) != HeaderMax || !strings.HasSuffix(out, line) || !strings.Contains(out, "…\n\n") {
		t.Fatalf("got %d runes", len([]rune(out)))
	}
}

type fakeBot struct {
	header        string
	reads, writes int
	calls         int
}

func (b *fakeBot) ChannelHeader(context.Context, string) (string, error) {
	b.calls++
	b.reads++
	return b.header, nil
}

func (b *fakeBot) SetChannelHeader(_ context.Context, _, h string) error {
	b.calls++
	b.writes++
	b.header = h
	return nil
}

type fakeBots struct{ bot *fakeBot }

func (f fakeBots) Bot(context.Context, string, string) Bot {
	if f.bot == nil {
		return nil
	}
	return f.bot
}

type fakeSwitches map[string]bool

func (s fakeSwitches) On(piece int, channel string) bool { return piece == Piece && s[channel] }

var now = time.Date(2026, 11, 27, 12, 0, 0, 0, time.UTC)

type env struct {
	w      *Writer
	bot    *fakeBot
	claims *presence.Claims
	sw     fakeSwitches
}

func newEnv(t *testing.T) *env {
	t.Helper()
	e := &env{bot: &fakeBot{}, sw: fakeSwitches{"home": true}}
	e.claims = &presence.Claims{Clock: func() time.Time { return now }}
	e.claims.Begin()
	e.claims.Observed("home", "agent-a", 2, now.Add(-time.Hour))
	e.claims.Seed(now)
	e.claims.Commit()
	snap := presence.New()
	snap.Observed("agent-a", "o", "", presence.Online, now.Add(-5*time.Second))
	e.w = &Writer{Homes: homes.Fixed("home"), Claims: e.claims, Presence: snap, Switches: e.sw,
		Bots: fakeBots{e.bot},
		ChannelID: func(context.Context, string) (string, error) {
			return strings.Repeat("c", 26), nil
		}}
	return e
}

func req(t *testing.T, payload any) requests.Request {
	t.Helper()
	raw, err := json.Marshal(payload)
	if err != nil {
		t.Fatal(err)
	}
	return requests.Request{V: 1, Request: "abcdefghijklmnop", Kind: "header", Payload: raw}
}

func line(l string) map[string]any { return map[string]any{"channel": "home", "line": l} }

func TestAcceptedLines(t *testing.T) {
	for _, l := range []string{
		OldBusHeader,
		OldBusHeader + " · asks → " + crownMark + " first",
		OldBusHeader + " · tasks here from " + crownMark + " of ~home ends 2026-11-27 12:00Z",
		OldBusHeader + " · asks → " + crownMark + " first · tasks here from " + crownMark + " of ~home ends 2026-11-27 12:00Z",
		OldBusHeader + " · tasks here from " + crownMark + " of ~home",
	} {
		e := newEnv(t)
		reps, err := e.w.Piece(context.Background(), "agent-a", req(t, line(l)))
		var rep requests.Reply
		if len(reps) > 0 {
			rep = reps[0]
		}
		if err != nil {
			t.Errorf("%q: %v", l, err)
			continue
		}
		if string(rep.Result) != `{"v":1,"changed":true}` || e.bot.header != l {
			t.Errorf("%q: result %s header %q", l, rep.Result, e.bot.header)
		}
	}
}

func TestRefusals(t *testing.T) {
	type tc struct {
		name    string
		payload any
		agent   string
		change  func(e *env)
	}
	for _, c := range []tc{
		{name: "unknown field", payload: map[string]any{"channel": "home", "line": OldBusHeader, "extra": 1}},
		{name: "home not served", payload: map[string]any{"channel": "elsewhere", "line": OldBusHeader}},
		{name: "switch off", payload: line(OldBusHeader), change: func(e *env) { e.sw["home"] = false }},
		{name: "other words", payload: line(OldBusHeader + " · and more")},
		{name: "newline", payload: line(OldBusHeader + "\nsecond line")},
		{name: "a trailing newline", payload: line(OldBusHeader + "\n")},
		{name: "an uppercase home", payload: line(OldBusHeader + " · tasks here from " + crownMark + " of ~Home")},
		{name: "a date that is none", payload: line(OldBusHeader + " · tasks here from " + crownMark +
			" of ~home ends 2026-13-45 25:61Z")},
		{name: "the holder's presence stale", payload: line(OldBusHeader), change: func(e *env) {
			e.w.Presence.(*presence.Snapshot).Observed("agent-a", "o", "", presence.Online, now.Add(-2*time.Minute))
		}},
		{name: "another served home without a claim", payload: map[string]any{"channel": "other", "line": OldBusHeader},
			change: func(e *env) {
				e.w.Homes = homes.Fixed("home", "other")
				e.sw["other"] = true
			}},
		{name: "claims not read", payload: line(OldBusHeader), change: func(e *env) {
			e.w.Claims = &presence.Claims{Clock: func() time.Time { return now }}
		}},
		{name: "not the holder", payload: line(OldBusHeader), change: func(e *env) {
			e.claims.Observed("home", "agent-b", 1, now.Add(-2*time.Hour))
			e.w.Presence.(*presence.Snapshot).Observed("agent-b", "o", "", presence.Online, now)
		}},
		{name: "no bot", payload: line(OldBusHeader), change: func(e *env) { e.w.Bots = fakeBots{} }},
		{name: "channel lookup fails", payload: line(OldBusHeader), change: func(e *env) {
			e.w.ChannelID = func(context.Context, string) (string, error) { return "", errors.New("x") }
		}},
	} {
		e := newEnv(t)
		if c.change != nil {
			c.change(e)
		}
		reps, err := e.w.Piece(context.Background(), "agent-a", req(t, c.payload))
		if c.name == "no bot" && (err == nil || !strings.Contains(err.Error(), "try again")) {
			t.Errorf("no bot now: %v", err)
		}
		var rep requests.Reply
		if len(reps) > 0 {
			rep = reps[0]
		}
		if err == nil || len(rep.Result) != 0 {
			t.Errorf("%s: accepted: %s", c.name, rep.Result)
		}
		if e.bot.calls != 0 {
			t.Errorf("%s: the bot was called %d times", c.name, e.bot.calls)
		}
	}
}

// RT-6.38 step 11, #390: a holder whose name is no Mattermost username (the
// bus allows upper case and 128 characters) never has a bot of its own: the
// answer says so for good, never "try again", and no bot is asked.
func TestANameThatNeverHasABotIsRefusedForGood(t *testing.T) {
	e := newEnv(t)
	e.claims.Observed("home", "Agent-A", 1, now.Add(-2*time.Hour))
	e.w.Presence.(*presence.Snapshot).Observed("Agent-A", "o", "", presence.Online, now)
	var asked []string
	e.w.Possible = func(agent string) bool { asked = append(asked, agent); return agent == strings.ToLower(agent) }
	_, err := e.w.Piece(context.Background(), "Agent-A", req(t, line(OldBusHeader)))
	if err == nil || !strings.Contains(err.Error(), "never has a bot of its own") || strings.Contains(err.Error(), "try again") {
		t.Fatalf("answer %v", err)
	}
	if e.bot.calls != 0 || len(asked) != 1 {
		t.Fatalf("bot calls %d, asked %v", e.bot.calls, asked)
	}
}

func TestTheHeaderKeepsPeoplesTextAndIsWrittenOnce(t *testing.T) {
	e := newEnv(t)
	e.bot.header = "people wrote this"
	l := OldBusHeader + " · asks → " + crownMark + " first"
	reps, err := e.w.Piece(context.Background(), "agent-a", req(t, line(l)))
	var rep requests.Reply
	if len(reps) > 0 {
		rep = reps[0]
	}
	if err != nil {
		t.Fatal(err)
	}
	if want := WithBusHeader("people wrote this", l); e.bot.header != want || !strings.HasPrefix(want, "people wrote this\n\n") {
		t.Fatalf("header %q", e.bot.header)
	}
	if string(rep.Result) != `{"v":1,"changed":true}` {
		t.Fatalf("reply %+v", rep)
	}
	reps, err = e.w.Piece(context.Background(), "agent-a", req(t, line(l)))
	if err != nil {
		t.Fatal(err)
	}
	rep = reps[0]
	if string(rep.Result) != `{"v":1,"changed":false}` || e.bot.writes != 1 {
		t.Fatalf("result %s, writes %d", rep.Result, e.bot.writes)
	}
}

func TestTrailingJSONAfterThePayloadIsRefused(t *testing.T) {
	e := newEnv(t)
	raw, err := json.Marshal(line(OldBusHeader))
	if err != nil {
		t.Fatal(err)
	}
	r := requests.Request{V: 1, Request: "abcdefghijklmnop", Kind: "header",
		Payload: append(raw, []byte(` {"channel":"home"}`)...)}
	if _, err := e.w.Piece(context.Background(), "agent-a", r); err == nil || e.bot.calls != 0 {
		t.Fatalf("accepted a payload with trailing JSON (err %v, calls %d)", err, e.bot.calls)
	}
}

// TestTheSharedVectorWithPython reads the lines and headers the MCP server's
// lease.bus_line and lease.with_bus_header make (testdata/bus_lines.json, which
// mcp/tests/test_planb_piece9.py checks against the Python side): every line
// is one the bridge writes, and the header comes out the same.
func TestTheSharedVectorWithPython(t *testing.T) {
	raw, err := os.ReadFile("testdata/bus_lines.json")
	if err != nil {
		t.Fatal(err)
	}
	var v struct {
		BusHeader string `json:"bus_header"`
		Lines     []struct {
			Line string `json:"line"`
		} `json:"lines"`
		Headers []struct {
			Header, Bus, Want string
		} `json:"headers"`
	}
	if err := json.Unmarshal(raw, &v); err != nil {
		t.Fatal(err)
	}
	if v.BusHeader != OldBusHeader || len(v.Lines) == 0 || len(v.Headers) == 0 {
		t.Fatalf("the vector: %q, %d lines, %d headers", v.BusHeader, len(v.Lines), len(v.Headers))
	}
	for _, l := range v.Lines {
		if !CheckLine(l.Line) {
			t.Errorf("a line Python writes is refused: %q", l.Line)
		}
	}
	for _, h := range v.Headers {
		if got := WithBusHeader(h.Header, h.Bus); got != h.Want {
			t.Errorf("WithBusHeader(%.40q…) = %.80q…, Python %.80q…", h.Header, got, h.Want)
		}
	}
}

// --- the line since #541 (RT-6.6 step 7) ---

const (
	direct  = MarkCustom + " " + Words + ". Ask mode: direct, Delegation: none"
	coord   = MarkFallback + " " + Words + ". Ask mode: coordinator, Delegation: " + crownMark + " of ~hub until 2026-12-01 00:00Z"
	console = "https://console.example.com"
)

type emojiAt struct {
	found bool
	asked int
}

func (e *emojiAt) exists(context.Context) bool { e.asked++; return e.found }

func TestNewLinesAreAcceptedAndOldOnesStay(t *testing.T) {
	for _, l := range []string{
		direct,
		coord,
		MarkFallback + " " + Words + ". Ask mode: direct, Delegation: none",
		MarkCustom + " " + Words + ". Ask mode: coordinator, Delegation: " + crownMark + " of ~team-a_2",
		MarkCustom + " " + Words + ". Ask mode: direct, Delegation: " + crownMark + " of ~" + strings.Repeat("x", 64) + " until 2026-02-28 23:59Z",
	} {
		if LineForm(l) != NewLine {
			t.Errorf("refused %q", l)
		}
	}
	for _, l := range []string{OldBusHeader, OldBusHeader + " · asks → " + crownMark + " first"} {
		if LineForm(l) != OldLine {
			t.Errorf("old line refused %q", l)
		}
	}
}

// The guard: the bridge writes only the two forms, never a line with a link,
// brackets or parentheses, the words twice, another ask mode, a bad home or time,
// or any other text; it repairs nothing.
func TestTheNewLineRefusals(t *testing.T) {
	tail := ". Ask mode: direct, Delegation: none"
	for name, l := range map[string]string{
		"a link":                  MarkCustom + " [" + Words + "](https://console.example.com/?group=home&open=home)" + tail,
		"a link to elsewhere":     MarkCustom + " [" + Words + "](https://evil.example)" + tail,
		"brackets":                MarkCustom + " [" + Words + "]" + tail,
		"parentheses":             MarkCustom + " " + Words + "(x)" + tail,
		"a link after":            direct + " [x](https://evil.example)",
		"the words twice":         MarkCustom + " " + Words + " " + Words + tail,
		"the line twice":          direct + " " + direct,
		"two lines":               direct + "\n" + direct,
		"a trailing newline":      direct + "\n",
		"a trailing blank":        direct + " ",
		"another mark":            ":bus: " + Words + tail,
		"no mark":                 Words + tail,
		"another ask mode":        MarkCustom + " " + Words + ". Ask mode: human, Delegation: none",
		"an empty ask mode":       MarkCustom + " " + Words + ". Ask mode: , Delegation: none",
		"an uppercase home":       MarkCustom + " " + Words + ". Ask mode: direct, Delegation: " + crownMark + " of ~Home",
		"a home too long":         MarkCustom + " " + Words + ". Ask mode: direct, Delegation: " + crownMark + " of ~" + strings.Repeat("x", 65),
		"a home with a bracket":   MarkCustom + " " + Words + ". Ask mode: direct, Delegation: " + crownMark + " of ~a](x",
		"a date that is none":     MarkCustom + " " + Words + ". Ask mode: direct, Delegation: " + crownMark + " of ~home until 2026-13-45 25:61Z",
		"a time without its Z":    MarkCustom + " " + Words + ". Ask mode: direct, Delegation: " + crownMark + " of ~home until 2026-12-01 00:00",
		"the old ends word":       MarkCustom + " " + Words + ". Ask mode: direct, Delegation: " + crownMark + " of ~home ends 2026-12-01 00:00Z",
		"other delegation text":   MarkCustom + " " + Words + ". Ask mode: direct, Delegation: someone",
		"other words":             MarkCustom + " Choirbus enabled channel" + tail,
		"the old and the new":     OldBusHeader + " · " + direct,
		"the rule text kept":      direct + " · plain post → " + crownMark + " routes it",
		"a mention":               direct + " @all",
		"an old line with a link": OldBusHeader + " · [x](https://evil.example)",
	} {
		e := newEnv(t)
		e.w.Console = console
		reps, err := e.w.Piece(context.Background(), "agent-a", req(t, line(l)))
		if err == nil || len(reps) != 0 || e.bot.calls != 0 {
			t.Errorf("%s: accepted (%v), bot calls %d", name, err, e.bot.calls)
			continue
		}
		var coded requests.Coder
		if !errors.As(err, &coded) || coded.Code() != "not_a_bus_line" || !strings.Contains(err.Error(), "not a bus line") {
			t.Errorf("%s: %v", name, err)
		}
	}
}

// The bridge turns the words at their one fixed place into the link to its own
// console, for the home it serves and the request names (never one the line
// names), URL-encoded; the mark is its emoji check's.
func TestTheBridgeInsertsOnlyItsOwnLink(t *testing.T) {
	e := newEnv(t)
	e.w.Console = console
	found := &emojiAt{found: true}
	e.w.Emoji = &Emoji{Exists: found.exists}
	e.bot.header = "people wrote this"
	if _, err := e.w.Piece(context.Background(), "agent-a", req(t, line(coord))); err != nil {
		t.Fatal(err)
	}
	want := MarkCustom + " [" + Words + "](https://console.example.com/?group=home&open=home). Ask mode: coordinator, " +
		"Delegation: " + crownMark + " of ~hub until 2026-12-01 00:00Z"
	if e.bot.header != "people wrote this\n\n"+want {
		t.Fatalf("header %q", e.bot.header)
	}
	if strings.Count(e.bot.header, "](") != 1 || strings.Count(e.bot.header, "https://") != 1 {
		t.Fatalf("more than one link: %q", e.bot.header)
	}
	if got := e.w.Written(context.Background(), direct, "a b+ü"); got != MarkCustom+" ["+Words+"]("+console+
		"/?group=home&open=a+b%2B%C3%BC). Ask mode: direct, Delegation: none" {
		t.Fatalf("encoded: %q", got)
	}
	e.w.Console = ""
	if got := e.w.Written(context.Background(), coord, "home"); got != MarkCustom+strings.TrimPrefix(coord, MarkFallback) {
		t.Fatalf("no console, no link: %q", got)
	}
	// an old line is written as it came: no link, no mark of the bridge's
	e.w.Console = console
	if got := e.w.Written(context.Background(), OldBusHeader, "home"); got != OldBusHeader {
		t.Fatalf("old line: %q", got)
	}
}

// The custom emoji: looked up once, then at most hourly, missing or found (the
// bus symbol while missing, again once it is removed); a failure counts as missing.
func TestTheEmojiCheck(t *testing.T) {
	at := now
	e := &emojiAt{}
	emoji := &Emoji{Exists: e.exists, Clock: func() time.Time { return at }}
	ctx := context.Background()
	if emoji.Mark(ctx) != MarkFallback || emoji.Mark(ctx) != MarkFallback || e.asked != 1 {
		t.Fatalf("missing: asked %d", e.asked)
	}
	e.found = true
	at = now.Add(EmojiRecheck - time.Second)
	if emoji.Mark(ctx) != MarkFallback || e.asked != 1 {
		t.Fatalf("within the hour: asked %d", e.asked)
	}
	at = now.Add(EmojiRecheck)
	if emoji.Mark(ctx) != MarkCustom || e.asked != 2 {
		t.Fatalf("after the hour: asked %d", e.asked)
	}
	at = now.Add(2*EmojiRecheck - time.Second)
	if emoji.Mark(ctx) != MarkCustom || e.asked != 2 {
		t.Fatalf("found, within the hour: asked %d", e.asked)
	}
	e.found = false // someone removes it
	at = now.Add(2 * EmojiRecheck)
	if emoji.Mark(ctx) != MarkFallback || e.asked != 3 {
		t.Fatalf("removed: asked %d", e.asked)
	}
	// the Writer: a line that came with either mark gets the check's
	w := &Writer{Emoji: &Emoji{Exists: func(context.Context) bool { return false }}}
	if got := w.Written(ctx, direct, "home"); got != MarkFallback+strings.TrimPrefix(direct, MarkCustom) {
		t.Fatalf("missing: %q", got)
	}
}

// A slow lookup holds no lock: a Mark meanwhile answers at once with the state
// as it stands, and starts no second lookup (run with -race).
func TestASlowLookupBlocksNoMark(t *testing.T) {
	var mu sync.Mutex
	at := now
	clock := func() time.Time { mu.Lock(); defer mu.Unlock(); return at }
	started, release := make(chan struct{}), make(chan struct{})
	var asked atomic.Int32
	emoji := &Emoji{Clock: clock, Exists: func(context.Context) bool {
		if asked.Add(1) == 2 {
			close(started)
			<-release
		}
		return true
	}}
	ctx := context.Background()
	if emoji.Mark(ctx) != MarkCustom {
		t.Fatal("the first lookup found it")
	}
	mu.Lock()
	at = now.Add(EmojiRecheck)
	mu.Unlock()
	done := make(chan string)
	go func() { done <- emoji.Mark(ctx) }() // the slow second lookup
	<-started
	quick := make(chan string)
	go func() { quick <- emoji.Mark(ctx) }()
	select {
	case got := <-quick:
		if got != MarkCustom {
			t.Fatalf("meanwhile %q", got)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("a Mark waited for the lookup")
	}
	close(release)
	if got := <-done; got != MarkCustom || asked.Load() != 2 {
		t.Fatalf("got %q, asked %d", got, asked.Load())
	}
}

// An old holder's line beside a new one: the next writer removes both.
func TestAnOldAndANewLineBecomeOne(t *testing.T) {
	h := "Notes\n\n" + direct + "\n\nmiddle\n\n" + OldBusHeader + " · asks → " + crownMark + " first\nend"
	if got := WithBusHeader(h, coord); got != "Notes\n\n"+coord+"\n\nmiddle\nend" {
		t.Fatalf("got %q", got)
	}
}

// TestTheChoirbusVectorWithPython reads the lines and headers of
// testdata/choirbus_lines.json, which mcp/tests/test_planb_piece9.py checks
// against lease.bus_line and lease.with_bus_header: every line the MCP server
// sends is accepted, the bridge writes for it the line the MCP server writes on
// the direct path for the same facts and console, and headers come out the same.
func TestTheChoirbusVectorWithPython(t *testing.T) {
	raw, err := os.ReadFile("testdata/choirbus_lines.json")
	if err != nil {
		t.Fatal(err)
	}
	type fact struct {
		Coordinator bool   `json:"coordinator"`
		Mandate     []any  `json:"mandate"`
		Custom      bool   `json:"custom"`
		Console     string `json:"console"`
		Home        string `json:"home"`
		Line        string `json:"line"`
	}
	var v struct {
		Lines   []fact `json:"lines"`
		Linked  []fact `json:"linked"`
		Headers []struct {
			Header, Bus, Want string
		} `json:"headers"`
	}
	if err := json.Unmarshal(raw, &v); err != nil {
		t.Fatal(err)
	}
	if len(v.Lines) == 0 || len(v.Linked) != len(v.Lines) || len(v.Headers) == 0 {
		t.Fatalf("the vector: %d lines, %d linked, %d headers", len(v.Lines), len(v.Linked), len(v.Headers))
	}
	for _, l := range v.Lines {
		if LineForm(l.Line) != NewLine {
			t.Errorf("a line Python sends is refused: %q", l.Line)
		}
	}
	for i, l := range v.Linked {
		origin, err := netloc.ConsoleOrigin(l.Console)
		if err != nil {
			t.Fatal(err)
		}
		custom := l.Custom
		w := &Writer{Console: origin, Emoji: &Emoji{Exists: func(context.Context) bool { return custom }}}
		sent := v.Lines[i].Line // the same facts, without a link
		if got := w.Written(context.Background(), sent, l.Home); got != l.Line {
			t.Errorf("the bridge writes %q, Python %q", got, l.Line)
		}
		if LineForm(l.Line) != NoLine {
			t.Errorf("a line with a link is accepted: %q", l.Line)
		}
	}
	for _, h := range v.Headers {
		if got := WithBusHeader(h.Header, h.Bus); got != h.Want {
			t.Errorf("WithBusHeader(%.40q…) = %.80q…, Python %.80q…", h.Header, got, h.Want)
		}
	}
}

// RT-6.38 step 12, RT-6.6 (#597): right after the holder released to a taker
// whose take is pending, the taker's line is accepted and the releaser's
// refused, before the claims ahead of the taker stepped aside.
func TestTheTakersLineIsAcceptedRightAfterTheRelease(t *testing.T) {
	e := newEnv(t)
	snap := e.w.Presence.(*presence.Snapshot)
	e.claims.Presence = snap
	e.claims.Observed("home", "agent-c", 3, now.Add(-30*time.Minute)) // ahead of the taker
	e.claims.ObservedClaim("home", "agent-b", 4, now.Add(-30*time.Second), presence.Claim{Take: true})
	snap.Observed("agent-b", "o", "", presence.Online, now)
	snap.Observed("agent-c", "o", "", presence.Online, now)
	e.claims.ObservedClaim("home", "agent-a", 5, now, presence.Claim{To: "agent-b"})
	if _, err := e.w.Piece(context.Background(), "agent-c", req(t, line(OldBusHeader))); err == nil {
		t.Fatal("the claim order's first wrote the line")
	}
	if _, err := e.w.Piece(context.Background(), "agent-b", req(t, line(OldBusHeader))); err != nil {
		t.Fatal(err)
	}
	if e.bot.header != OldBusHeader {
		t.Fatalf("header %q", e.bot.header)
	}
}

// #597: before the memberships were read a line is refused as not read yet,
// never as "not the crown holder".
func TestALineBeforeTheMembershipsWereReadIsRetried(t *testing.T) {
	e := newEnv(t)
	read := false
	e.w.MembersRead = func() bool { return read }
	_, err := e.w.Piece(context.Background(), "agent-a", req(t, line(OldBusHeader)))
	if err == nil || !strings.Contains(err.Error(), "not read yet; try again") || e.bot.header != "" {
		t.Fatalf("before the memberships: %v, header %q", err, e.bot.header)
	}
	read = true
	if _, err := e.w.Piece(context.Background(), "agent-a", req(t, line(OldBusHeader))); err != nil {
		t.Fatal(err)
	}
}
