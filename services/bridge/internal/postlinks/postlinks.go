// Package postlinks turns the post ids in an agent's post into readable
// permalinks while the bridge mirrors it into Mattermost (#476, RT-6.15 step 7).
//
// With a Mattermost bot the agent's MCP server links the post ids it writes
// (RT-6.15 step 2); over NATS nobody did, and the bridge mirrored the text as
// it stood, so a person saw a 26-character id or an `n1:<channel>:<seq>` and
// could not follow it. Now the bridge links, from what it knows:
//
//   - a Mattermost post id, when Mattermost has that post, in a channel the
//     bridge serves, not deleted and an ordinary post: so a 26-character word
//     that is no post (a user's or bot's id) stays text;
//   - a NATS id, when the bridge's own map (`p.<home>.<seq>` of the BUS_BRIDGE
//     bucket) holds the Mattermost copy it made: the link goes to that copy.
//     An id without a copy stays text.
//
// The link is relative (`/<team>/pl/<id>`), which Mattermost resolves against
// its own site address: the bridge's own address for Mattermost may be an
// internal one. Its text is readable, never the id. The start of a post is
// quoted only in the channel the post is in: an agent that may write to one
// channel could otherwise name a post of another (a NATS id is a number) and
// have its start copied over; there, and for a post with nothing to show, the
// text says "post in <channel> at <time> UTC". Code (fences, indented blocks,
// backtick spans of any length), links, images, URLs and an id a word runs into
// stay as written. A lookup that fails leaves the id as text: a link is a help,
// never a reason to hold a post back.
package postlinks

import (
	"context"
	"errors"
	"log/slog"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode"

	"github.com/dembaca/choirbus/services/bridge/internal/mirror"
)

const (
	maxLinks    = 10                     // ids linked in one post; the rest stay text
	maxLookups  = 10                     // uncached lookups (a read or a map lookup) for one post
	labelRunes  = 48                     // the start of a post shown as a link's text
	budget      = 5 * time.Second        // all lookups of one post
	readTimeout = 3 * time.Second        // one lookup
	hitTTL      = 5 * time.Minute        // a post's label is kept
	missTTL     = 30 * time.Second       // an id that is no post is not asked again at once
	pauseFor    = 30 * time.Second       // no linking after a lookup that timed out
	cacheMax    = 1024                   // entries; a full cache starts again
	timeFormat  = "2006-01-02 15:04 UTC" // the time in a label without a start
)

// idPattern finds the two kinds of id: a NATS id (`n1:<channel>:<seq>`) and a
// 26-character Mattermost id.
var idPattern = regexp.MustCompile(`n1:[a-z0-9_-]+:[0-9]+|[a-z0-9]{26}`)

// protected finds what an id inside must not be linked: a link or an image with
// its text, title and target, an autolink, a URL, and a reference definition.
var protected = regexp.MustCompile(`(?mi)!?\[[^\]\n]*\]\([^)\n]*\)|<[a-z][a-z0-9+.-]*:[^>\s]*>|(?:https?|ftp)://[^\s<>]+|www\.[^\s<>]+|^ {0,3}\[[^\]\n]+\]:[^\n]*`)

// urlPattern finds an address in the start of a post.
var urlPattern = regexp.MustCompile(`\S*://\S*`)

// Post is what a link needs of a Mattermost post.
type Post struct {
	ID, ChannelID, Type, Message string
	CreateAt, DeleteAt           int64 // ms
}

// Reader reads a Mattermost post by id; an error says there is none or the
// read failed (the id stays text either way).
type Reader interface {
	Read(ctx context.Context, id string) (Post, error)
}

// Copies tells which Mattermost post is the copy of a NATS message.
type Copies interface {
	Copy(ctx context.Context, home string, seq uint64) (string, bool, error)
}

// StoreCopies answers from the mirror's own id map: the entry of a message
// that became a post, not that of a reaction (which holds its target's id).
type StoreCopies struct{ Store mirror.Store }

// Copy implements Copies.
func (s StoreCopies) Copy(ctx context.Context, home string, seq uint64) (string, bool, error) {
	p, ok, err := s.Store.Post(ctx, home, seq)
	if err != nil || !ok || p.Reaction || p.ID == "" {
		return "", false, err
	}
	return p.ID, true, nil
}

// Linker rewrites the ids of a text into links. The zero cache is ready.
type Linker struct {
	Team   string // the team's name, for the permalink
	Reader Reader
	Copies Copies
	// Channels names the channels the bridge serves, by id: a post outside them
	// is never linked, so a label never shows the start of a post of a channel
	// the bridge does not mirror.
	Channels func(ctx context.Context) (map[string]string, error)
	Log      *slog.Logger

	mu     sync.Mutex
	cache  map[string]entry
	paused time.Time // no linking before this
}

// info is what is known of a linkable post: where it is, and the two texts a
// link to it may have.
type info struct {
	channelID string
	start     string // the start of the post, "" when there is nothing to show
	neutral   string // "post in <channel> at <time> UTC"
}

// text is the link's text in the channel dest: the start of the post only in
// the post's own channel.
func (i info) text(dest string) string {
	if i.channelID == dest && i.start != "" {
		return i.start
	}
	return i.neutral
}

type entry struct {
	info  info
	ok    bool   // false: an id that is no post to link
	copy  string // for a NATS id: the Mattermost post that is its copy
	until time.Time
}

// quota bounds the work for one post: the links made and the uncached lookups.
type quota struct{ links, lookups int }

// Rewrite returns text, a post of the channel dest, with its post ids linked
// where it can; text it cannot improve comes back as it was.
func (l *Linker) Rewrite(ctx context.Context, dest, text string) string {
	rewrite, done := l.Session(ctx, dest)
	defer done()
	return rewrite(text)
}

// Session links the texts of one post of the channel dest, its text and its
// ask's card (#723), under one quota (maxLinks, maxLookups) and one budget, so
// a card adds no work beyond a post's bound. Each call of rewrite returns its
// text linked where it can; done ends the budget.
func (l *Linker) Session(ctx context.Context, dest string) (rewrite func(string) string, done func()) {
	if l == nil || l.Reader == nil || l.Channels == nil || l.isPaused() {
		return func(text string) string { return text }, func() {}
	}
	ctx, cancel := context.WithTimeout(ctx, budget)
	q := &quota{links: maxLinks, lookups: maxLookups}
	return func(text string) string { return l.rewrite(ctx, dest, text, q) }, cancel
}

// rewrite links the ids of one text under the session's quota.
func (l *Linker) rewrite(ctx context.Context, dest, text string, q *quota) string {
	if !idPattern.MatchString(text) {
		return text
	}
	var b strings.Builder
	for _, seg := range segments(text) {
		if seg.code {
			b.WriteString(seg.text)
			continue
		}
		b.WriteString(l.prose(ctx, dest, seg.text, q))
	}
	return b.String()
}

// prose links the ids of a stretch of text outside code.
func (l *Linker) prose(ctx context.Context, dest, s string, q *quota) string {
	skip := protected.FindAllStringIndex(s, -1)
	var b strings.Builder
	last := 0
	for _, loc := range idPattern.FindAllStringIndex(s, -1) {
		if q.links == 0 || ctx.Err() != nil {
			break // an id already cached still links after the lookups are spent
		}
		if !standalone(s, loc[0], loc[1]) || within(skip, loc[0]) {
			continue
		}
		link, ok := l.link(ctx, dest, s[loc[0]:loc[1]], q)
		if !ok {
			continue
		}
		q.links--
		b.WriteString(s[last:loc[0]])
		b.WriteString(link)
		last = loc[1]
	}
	b.WriteString(s[last:])
	return b.String()
}

func within(ranges [][]int, i int) bool {
	for _, r := range ranges {
		if i >= r[0] && i < r[1] {
			return true
		}
	}
	return false
}

// link is the markdown link for one id, or false: it stays text.
func (l *Linker) link(ctx context.Context, dest, tok string, q *quota) (string, bool) {
	id := tok
	if strings.HasPrefix(tok, "n1:") {
		var ok bool
		if id, ok = l.copyOf(ctx, tok, q); !ok {
			return "", false
		}
	}
	text, ok := l.text(ctx, dest, id, q)
	if !ok {
		return "", false
	}
	return "[" + text + "](/" + l.Team + "/pl/" + id + ")", true
}

// copyOf is the Mattermost copy of a NATS id of the bridge's map.
func (l *Linker) copyOf(ctx context.Context, nats string, q *quota) (string, bool) {
	if e, hit := l.cached(nats); hit {
		return e.copy, e.copy != ""
	}
	parts := strings.Split(nats, ":")
	if len(parts) != 3 || l.Copies == nil || q.lookups == 0 {
		return "", false
	}
	seq, err := strconv.ParseUint(parts[2], 10, 64)
	if err != nil {
		return "", false
	}
	q.lookups--
	id, ok, err := l.Copies.Copy(ctx, parts[1], seq)
	if err != nil {
		l.note("the copy of a NATS id was not read", nats, err)
		return "", false
	}
	if ok {
		l.keep(nats, entry{copy: id}, hitTTL) // a copy never changes; a missing one may still come
	}
	return id, ok
}

// text is the link's text for a post in the channel dest, false for a post
// that is not to be linked.
func (l *Linker) text(ctx context.Context, dest, id string, q *quota) (string, bool) {
	e, hit := l.cached(id)
	if !hit {
		if q.lookups == 0 {
			return "", false
		}
		q.lookups--
		e = l.fetch(ctx, id)
	}
	if !e.ok {
		return "", false
	}
	return e.info.text(dest), true
}

// fetch reads a post and judges it. A lookup that was cut short (the post's own
// budget, or a timeout) is not remembered as a miss, and a timeout pauses
// linking for a while: a slow Mattermost must not hold every post back.
func (l *Linker) fetch(ctx context.Context, id string) entry {
	rctx, cancel := context.WithTimeout(ctx, readTimeout)
	defer cancel()
	p, err := l.Reader.Read(rctx, id)
	if err != nil {
		if rctx.Err() != nil || errors.Is(err, context.DeadlineExceeded) {
			l.pause()
			return entry{}
		}
		return l.keep(id, entry{}, missTTL)
	}
	names, err := l.Channels(ctx)
	name, served := names[p.ChannelID]
	if err != nil || !served || p.ID != id || p.DeleteAt != 0 || p.Type != "" {
		return l.keep(id, entry{}, missTTL)
	}
	i := info{channelID: p.ChannelID, start: Start(p.Message),
		neutral: "post in " + name + " at " + time.UnixMilli(p.CreateAt).UTC().Format(timeFormat)}
	return l.keep(id, entry{info: i, ok: true}, hitTTL)
}

func (l *Linker) cached(id string) (entry, bool) {
	l.mu.Lock()
	defer l.mu.Unlock()
	e, ok := l.cache[id]
	return e, ok && time.Now().Before(e.until)
}

func (l *Linker) keep(id string, e entry, ttl time.Duration) entry {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.cache == nil || len(l.cache) >= cacheMax {
		l.cache = map[string]entry{}
	}
	e.until = time.Now().Add(ttl)
	l.cache[id] = e
	return e
}

func (l *Linker) pause() {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.paused = time.Now().Add(pauseFor)
}

func (l *Linker) isPaused() bool {
	l.mu.Lock()
	defer l.mu.Unlock()
	return time.Now().Before(l.paused)
}

func (l *Linker) note(msg, id string, err error) {
	if l.Log != nil {
		l.Log.Info("bridge: "+msg, "id", id, "error", err)
	}
}

// Start is the beginning of a post's text as a link's text: the bridge's own
// sender line left out, addresses dropped, whitespace collapsed, markdown and
// mention characters dropped so the text cannot break the link or notify anyone,
// cut at a word with a mark. "" when too little is left to read.
func Start(message string) string {
	msg := strings.TrimSpace(message)
	if strings.HasPrefix(msg, mirror.SenderMark) {
		_, msg, _ = strings.Cut(msg, "\n")
	}
	runes := squeeze(urlPattern.ReplaceAllString(msg, " "))
	if letters(runes) < 3 {
		return ""
	}
	if len(runes) <= labelRunes {
		return string(runes)
	}
	cut := runes[:labelRunes]
	if i := lastSpace(cut); i > labelRunes/2 {
		cut = cut[:i]
	}
	return string(cut) + "…"
}

func lastSpace(rs []rune) int {
	for i, r := range slices.Backward(rs) {
		if r == ' ' {
			return i
		}
	}
	return -1
}

// squeeze collapses whitespace and drops what could break a link's text.
func squeeze(s string) []rune {
	out := make([]rune, 0, labelRunes+8)
	space := false
	for _, r := range s {
		switch {
		case unicode.IsSpace(r):
			space = len(out) > 0
		case dropped(r):
		default:
			if space {
				out = append(out, ' ')
				space = false
			}
			out = append(out, r)
		}
		if len(out) > labelRunes+1 {
			break
		}
	}
	return out
}

// dropped says whether a rune stays out of a link's text: control and format
// characters (bidi, zero-width), and the markdown and mention characters that
// could close the text, open an image or notify.
func dropped(r rune) bool {
	return unicode.IsControl(r) || unicode.Is(unicode.Cf, r) || strings.ContainsRune("[]<>\\`*_~|@", r)
}

func letters(rs []rune) int {
	n := 0
	for _, r := range rs {
		if unicode.IsLetter(r) || unicode.IsDigit(r) {
			n++
		}
	}
	return n
}

// standalone says whether the id at s[i:j] is a word of its own: not part of a
// longer word, a path, a query, an address, an e-mail address or a piece of
// HTML, not an image (`!<id>`), not followed by another `:<digit>` of a longer
// NATS id, and neither inside the brackets of a link (`[… <id> …](…)`, `[…][ref]`)
// nor the target of one (`](<id>)`).
func standalone(s string, i, j int) bool {
	return startsWord(s, i) && endsWord(s, j) && !inBrackets(s, i, j)
}

func startsWord(s string, i int) bool {
	if i == 0 {
		return true
	}
	if strings.ContainsRune("_-/=?#&@~%+[!<>", rune(s[i-1])) || isAlnum(s[i-1]) || strings.HasSuffix(s[:i], "mailto:") {
		return false
	}
	// after a dot that ends a word (`example.<id>`, a bare domain), not after one that ends a sentence
	if s[i-1] == '.' && i >= 2 && s[i-2] != ' ' && s[i-2] != '\n' {
		return false
	}
	return !(i >= 2 && s[i-2:i] == "](")
}

func endsWord(s string, j int) bool {
	if j >= len(s) {
		return true
	}
	if isAlnum(s[j]) || strings.ContainsRune("_-/@>", rune(s[j])) {
		return false
	}
	return !(s[j] == ':' && j+1 < len(s) && isAlnum(s[j+1]))
}

// inBrackets says whether the id lies inside a `[` … `]` of its paragraph: the
// text of a link, nested or not, a reference-style link, or a link text over a
// line break. A bare `[` with no `]` after the id does not count.
func inBrackets(s string, i, j int) bool {
	start := strings.LastIndex(s[:i], "\n\n") + 1
	depth := 0
	for _, c := range s[start:i] {
		switch c {
		case '[':
			depth++
		case ']':
			depth = max(depth-1, 0)
		}
	}
	if depth == 0 {
		return false
	}
	end := strings.Index(s[j:], "\n\n")
	if end < 0 {
		end = len(s) - j
	}
	return strings.Contains(s[j:j+end], "]")
}

func isAlnum(c byte) bool {
	return c >= '0' && c <= '9' || c >= 'a' && c <= 'z' || c >= 'A' && c <= 'Z'
}

type segment struct {
	text string
	code bool
}

// segments cuts a text into prose and code: fenced blocks (``` or ~~~),
// indented blocks (four spaces or a tab, after a blank line or more code) and
// backtick spans of any length, over a line break too. An unclosed span makes
// the rest of its block code.
func segments(text string) []segment {
	var (
		out      []segment
		prose    strings.Builder
		fence    string
		prevCode = true // a blank start: indented code may open
	)
	flush := func() {
		if prose.Len() > 0 {
			out = append(out, spans(prose.String())...)
			prose.Reset()
		}
	}
	for _, line := range strings.SplitAfter(text, "\n") {
		blank := strings.TrimSpace(line) == ""
		switch {
		case fence != "":
			out = append(out, segment{line, true})
			if closesFence(line, fence) {
				fence = ""
			}
		case opensFence(line) != "":
			flush()
			fence = opensFence(line)
			out = append(out, segment{line, true})
		case prevCode && !blank && indented(line):
			flush()
			out = append(out, segment{line, true})
			prevCode = true
			continue
		default:
			prose.WriteString(line)
		}
		prevCode = blank || fence != ""
	}
	flush()
	return out
}

// opensFence is the fence a line opens (``` or ~~~, three or more), else "".
func opensFence(line string) string {
	t := strings.TrimLeft(line, " ")
	if len(line)-len(t) > 3 || len(t) < 3 || (t[0] != '`' && t[0] != '~') {
		return ""
	}
	n := runLen(t, t[0])
	if n < 3 || (t[0] == '`' && strings.Contains(t[n:], "`")) {
		return ""
	}
	return t[:n]
}

// closesFence says whether a line closes the fence: the same character, at least
// as long, and nothing else on the line.
func closesFence(line, fence string) bool {
	t := strings.TrimSpace(line)
	return len(t) >= len(fence) && runLen(t, fence[0]) == len(t)
}

func indented(line string) bool {
	return strings.HasPrefix(line, "    ") || strings.HasPrefix(line, "\t")
}

func runLen(s string, c byte) int {
	n := 0
	for n < len(s) && s[n] == c {
		n++
	}
	return n
}

// spans cuts a block of prose at its backtick spans: a run of n backticks opens
// a span that the next run of exactly n closes.
func spans(s string) []segment {
	var out []segment
	for s != "" {
		i := strings.IndexByte(s, '`')
		if i < 0 {
			out = append(out, segment{s, false})
			break
		}
		if i > 0 {
			out = append(out, segment{s[:i], false})
		}
		n := runLen(s[i:], '`')
		j := closingRun(s[i+n:], n)
		if j < 0 {
			out = append(out, segment{s[i:], true})
			break
		}
		end := i + n + j + n
		out = append(out, segment{s[i:end], true})
		s = s[end:]
	}
	return out
}

// closingRun is the index of the next run of exactly n backticks, or -1.
func closingRun(s string, n int) int {
	for i := 0; i < len(s); {
		if s[i] != '`' {
			i++
			continue
		}
		m := runLen(s[i:], '`')
		if m == n {
			return i
		}
		i += m
	}
	return -1
}
