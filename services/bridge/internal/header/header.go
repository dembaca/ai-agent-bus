// Package header writes the bus line of a home's channel header for the
// home's crown holder (ADR-014 phase 5, plan B piece 9; RT-6.6 step 7). In a
// home where piece 9 is on, the holder's session sends the line on
// <req>.header.<agent>; the bridge writes it with that agent's own bot
// (RT-6.44) only while the claims say the sender holds the home's crown
// (RT-6.38), else it refuses. It replaces only the bus line and keeps what
// people wrote, as the MCP server does for a home not over NATS
// (lease.with_bus_header). Since #541 it sets the line's mark (Emoji) and the
// link to its own console (Writer.Console): the agent never sends a link.
package header

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"regexp"
	"strings"
	"sync"
	"time"
	"unicode"

	"github.com/dembaca/choirbus/services/bridge/internal/homes"
	"github.com/dembaca/choirbus/services/bridge/internal/presence"
	"github.com/dembaca/choirbus/services/bridge/internal/requests"
)

// Piece is plan B's piece for the header line (ADR-014 phase 5).
const Piece = 9

// HeaderMax is Mattermost's header limit, in characters.
const HeaderMax = 1024

// The bus line of a header since #541 (the owner's request of 2026-12-03 on the
// bus; RT-6.6 step 7), as the MCP server writes it (lease.bus_line):
// `<mark> <Words>. Ask mode: <direct|coordinator>, Delegation: <none | crown of
// ~<home> [until <YYYY-MM-DD HH:MMZ>]>`. The holder's session sends it without a
// link; the bridge sets the mark from its emoji check (Emoji) and turns Words at
// their one fixed place into the link to its own console (Writer.Console).
const (
	// EmojiName is the custom emoji the operator uploads (GET /api/v4/emoji/name/<name>).
	EmojiName = "choirbus"
	// MarkCustom is the custom emoji's shortcode, the line's mark where it exists.
	MarkCustom = ":" + EmojiName + ":"
	// MarkFallback (bus) stands in while the custom emoji is missing.
	MarkFallback = "\U0001F68C"
	// Words are the owner's words, the link's text where the bridge has a console.
	Words = "Choirbus enabled Channel"
	// DeepLinkQuery follows the console's origin: its Agents page grouped by home
	// with one home unfolded (console/web nav.ts), the home URL-encoded after it.
	DeepLinkQuery = "/?group=home&open="
	// EmojiRecheck is how often a missing custom emoji is looked up again.
	EmojiRecheck = time.Hour
	crown        = "\U0001F451"
)

// The bus line before #541 (lease.OLD_HEADER_MARK, OLD_HEADER_RULE,
// OLD_BUS_HEADER), accepted and written unchanged for one release, for an MCP
// server that sends only it; the next release drops it.
const (
	OldHeaderMark = MarkFallback + " agent bus"
	oldHeaderRule = "plain post → \U0001F451 routes it · @agent → that agent · \U0001F64B = a question for you"
	OldBusHeader  = OldHeaderMark + " · " + oldHeaderRule
)

// ruleHead is the old rule's first 12 characters: a rule's line after the mark's
// (a header from before 0.65.4) belongs to the bus part.
var ruleHead = string([]rune(oldHeaderRule)[:12])

// busPart finds the bus part of a header in every form a writer put there
// (lease._BUS_PART): the old mark's line with a rule line after it, or the new
// line with either mark, its words plain or a link.
var busPart = regexp.MustCompile(`\n*(?:` + regexp.QuoteMeta(OldHeaderMark) + `[^\n]*(?:\n` +
	regexp.QuoteMeta(ruleHead) + `[^\n]*)?|(?:` + regexp.QuoteMeta(MarkCustom) + `|` + MarkFallback + `) \[?` +
	regexp.QuoteMeta(Words) + `[^\n]*)`)

// oldLineRE is every line an MCP server before #541 writes (the old
// lease.bus_line): the old bus header, the ask mode when it is not direct
// (RT-6.25), the mandate that holds, with its end (RT-6.26 step 3).
var oldLineRE = regexp.MustCompile(`^` + regexp.QuoteMeta(OldBusHeader) +
	`(?: · asks → ` + crown + ` first)?` +
	`(?: · tasks here from ` + crown + ` of ~[a-z0-9][a-z0-9_-]{0,63}(?: ends (\d{4}-\d\d-\d\d \d\d:\d\d)Z)?)?$`)

// newLineRE is every line the MCP server writes since #541, without a link: a
// line with a link, brackets, parentheses, the words twice or any other text
// does not match. Submatch 1 is the mark, 2 the mandate's end.
var newLineRE = regexp.MustCompile(`^(` + regexp.QuoteMeta(MarkCustom) + `|` + MarkFallback + `) ` +
	regexp.QuoteMeta(Words) + `\. Ask mode: (?:direct|coordinator), Delegation: (?:none|` + crown +
	` of ~[a-z0-9][a-z0-9_-]{0,63}(?: until (\d{4}-\d\d-\d\d \d\d:\d\d)Z)?)$`)

// Form is which form of the bus line a line is.
type Form int

const (
	NoLine  Form = iota // not a line the MCP server writes: refused
	OldLine             // the form before #541: written as it came
	NewLine             // the form since #541: written with the bridge's mark and link
)

// LineForm says which form of the bus line line is (oldLineRE, newLineRE), its
// mandate's end a real time; NoLine for anything else. Nothing else is written:
// a crown holder cannot put its own words or a link of its own into the header.
func LineForm(line string) Form {
	form, end := NoLine, ""
	if m := newLineRE.FindStringSubmatch(line); m != nil {
		form, end = NewLine, m[2]
	} else if m := oldLineRE.FindStringSubmatch(line); m != nil {
		form, end = OldLine, m[1]
	}
	if end != "" {
		if _, err := time.Parse("2006-01-02 15:04", end); err != nil {
			return NoLine
		}
	}
	return form
}

// CheckLine says whether line is one the MCP server writes, in either form.
func CheckLine(line string) bool { return LineForm(line) != NoLine }

// Emoji says which mark the line shows: the custom emoji when the server has
// it, else the fallback. Looked up once (at the bridge's start and the first
// line), then at most every EmojiRecheck, found or missing, so an emoji removed
// later falls back to the bus symbol. Exists counts a refusal (403, 404), a 5xx
// or a failure as missing. The lock is never held across the lookup: one lookup
// at a time, and a Mark meanwhile gives the state as it stands.
type Emoji struct {
	Exists func(ctx context.Context) bool
	Every  time.Duration    // EmojiRecheck when 0
	Clock  func() time.Time // time.Now when nil

	mu      sync.Mutex
	found   bool
	looked  time.Time
	looking bool
}

// Mark is MarkCustom while the custom emoji exists, else MarkFallback.
func (e *Emoji) Mark(ctx context.Context) string {
	due, found := e.due()
	if due {
		found = e.Exists(ctx)
		e.mu.Lock()
		e.found, e.looking = found, false
		e.mu.Unlock()
	}
	if found {
		return MarkCustom
	}
	return MarkFallback
}

// due says, under the lock, whether this caller looks the emoji up now (and
// marks the lookup as running), and what is known meanwhile.
func (e *Emoji) due() (bool, bool) {
	e.mu.Lock()
	defer e.mu.Unlock()
	now := time.Now()
	if e.Clock != nil {
		now = e.Clock()
	}
	every := e.Every
	if every == 0 {
		every = EmojiRecheck
	}
	if e.looking || (!e.looked.IsZero() && now.Sub(e.looked) < every) {
		return false, e.found
	}
	e.looked, e.looking = now, true
	return true, e.found
}

// refusal is an answer's error with a code (requests.Coder): an MCP server tells
// "not a bus line" from other refusals by it, a server before #541 by the text.
type refusal struct{ msg, code string }

func (r refusal) Error() string { return r.msg }
func (r refusal) Code() string  { return r.code }

var errNotABusLine = refusal{"not a bus line of the header (RT-6.6 step 7)", "not_a_bus_line"}

// Bot is what the bridge reads and writes of a channel with an agent's own bot
// (mm.Client).
type Bot interface {
	ChannelHeader(ctx context.Context, channelID string) (string, error)
	SetChannelHeader(ctx context.Context, channelID, header string) error
}

// Bots gives an agent's own bot, joined to home, or nil while it has none.
type Bots interface {
	Bot(ctx context.Context, name, home string) Bot
}

// Switches are plan B's switches per channel (presence.Switches).
type Switches interface {
	On(piece int, channel string) bool
}

// Writer is the request scaffold's piece for kind "header".
type Writer struct {
	Homes     *homes.Set // the homes the bridge serves
	ChannelID func(ctx context.Context, home string) (string, error)
	Claims    *presence.Claims
	Presence  presence.PresenceOf
	Switches  Switches
	Bots      Bots
	// Member says whether an agent is a member of a channel, as the crown
	// counts it (presence.Snapshot.CrownMember, #597); nil checks no
	// membership (the claims alone).
	Member func(channel, name string) bool
	// MembersRead says the memberships Member reads were read to their end
	// (presence.Snapshot.MembersRead); before that a line is refused as "not
	// read yet; try again", never as "not the crown holder". nil waits for nothing.
	MembersRead func() bool
	Window      time.Duration // presence freshness; 90 s when 0
	// Possible says whether an agent name can ever have a bot of its own
	// (agentbots.Bots.CanHave); nil counts every name as possible.
	Possible func(agent string) bool
	// Console is the console's origin (CB_BRIDGE_CONSOLE_URL, netloc.ConsoleOrigin):
	// a new line's words link to the served home on its Agents page; "" no link.
	Console string
	// Emoji gives a new line's mark; nil keeps the mark the line came with.
	Emoji *Emoji
}

// unread says what the holder check still waits for: the crown claims, then
// the memberships (#597); nil once both were read.
func (w *Writer) unread() error {
	if !w.Claims.Read() {
		return errors.New("the crown claims are not read yet; try again")
	}
	if w.MembersRead != nil && !w.MembersRead() {
		return errors.New("the memberships are not read yet; try again")
	}
	return nil
}

// Written is the line the bridge writes for a line it accepted, for its served
// home (never a home the line names): an old line as it came; a new line with
// the mark Emoji gives and, with a Console, Words at their one fixed place after
// the mark turned into the link to home on the console's Agents page.
func (w *Writer) Written(ctx context.Context, line, home string) string {
	m := newLineRE.FindStringSubmatchIndex(line)
	if m == nil {
		return line
	}
	mark, rest := line[m[2]:m[3]], line[m[3]+len(" "+Words):]
	if w.Emoji != nil {
		mark = w.Emoji.Mark(ctx)
	}
	words := Words
	if w.Console != "" {
		words = "[" + Words + "](" + w.Console + DeepLinkQuery + url.QueryEscape(home) + ")"
	}
	return mark + " " + words + rest
}

// Payload is a header request's payload: the home and the line.
type Payload struct {
	Channel string `json:"channel"`
	Line    string `json:"line"`
}

// Result is the answer's result: whether the header changed.
type Result struct {
	V       int  `json:"v"`
	Changed bool `json:"changed"`
}

// Piece answers one header request of agent (the subject's last token).
func (w *Writer) Piece(ctx context.Context, agent string, req requests.Request) ([]requests.Reply, error) {
	var p Payload
	dec := json.NewDecoder(bytes.NewReader(req.Payload))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&p); err != nil || dec.More() {
		return nil, errors.New(`a header request's payload is {"channel": <home>, "line": <bus line>}`)
	}
	if !w.Homes.Has(p.Channel) {
		return nil, fmt.Errorf("the bridge serves no home %q", p.Channel)
	}
	if !w.Switches.On(Piece, p.Channel) {
		return nil, fmt.Errorf("plan B piece 9 is off in ~%s: the header stays the session's", p.Channel)
	}
	if !CheckLine(p.Line) {
		return nil, errNotABusLine
	}
	if err := w.unread(); err != nil {
		return nil, err
	}
	window := w.Window
	if window == 0 {
		window = 90 * time.Second
	}
	if holder := w.Claims.Holder(p.Channel, w.Presence, window, w.Member); holder != agent {
		return nil, fmt.Errorf("not the crown holder of ~%s by the claims (RT-6.38)", p.Channel)
	}
	cid, err := w.ChannelID(ctx, p.Channel)
	if err != nil {
		return nil, fmt.Errorf("the home's channel: %w", err)
	}
	if w.Possible != nil && !w.Possible(agent) {
		return nil, errors.New("the agent's name is no Mattermost username, so it never has a bot of its own; " +
			"the header stays the session's")
	}
	bot := w.Bots.Bot(ctx, agent, p.Channel)
	if bot == nil {
		return nil, errors.New("the agent has no bot of its own now; try again")
	}
	current, err := bot.ChannelHeader(ctx, cid)
	if err != nil {
		return nil, fmt.Errorf("the header was not read: %w", err)
	}
	next := WithBusHeader(current, w.Written(ctx, p.Line, p.Channel))
	changed := next != current
	if changed {
		if err := bot.SetChannelHeader(ctx, cid, next); err != nil {
			return nil, fmt.Errorf("the header was not written: %w", err)
		}
	}
	out, err := json.Marshal(Result{V: 1, Changed: changed})
	if err != nil {
		return nil, err
	}
	return []requests.Reply{{Result: out}}, nil
}

// WithBusHeader is header with its bus part replaced by bus, or bus appended
// (lease.with_bus_header). Every bus part found goes (an older holder's line
// beside a newer one), bus stands where the first stood. What people wrote
// stays; past HeaderMax it is cut, never the bus part.
func WithBusHeader(header, bus string) string {
	before, after := header, ""
	if loc := busPart.FindStringIndex(header); loc != nil {
		before, after = header[:loc[0]], busPart.ReplaceAllLiteralString(header[loc[1]:], "")
	}
	before = strings.TrimRightFunc(before, unicode.IsSpace)
	before = cut(before, HeaderMax-runes(bus)-runes(after)-2)
	sep := ""
	if before != "" {
		sep = "\n\n"
	}
	after = cut(after, HeaderMax-runes(before)-runes(sep)-runes(bus))
	out := []rune(before + sep + bus + after)
	if len(out) > HeaderMax {
		out = out[:HeaderMax]
	}
	return string(out)
}

func runes(s string) int { return len([]rune(s)) }

func cut(text string, room int) string {
	r := []rune(text)
	if len(r) <= room {
		return text
	}
	if room > 1 {
		return strings.TrimRightFunc(string(r[:room-1]), unicode.IsSpace) + "…"
	}
	return ""
}
