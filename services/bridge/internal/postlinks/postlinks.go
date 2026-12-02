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
// internal one. Its text is readable, never the id: the start of the post, or
// "post in <channel> at <time>" when it has none worth showing. Code spans and
// fences, ids inside a URL or a link, and ids a word runs into stay as written.
// A lookup that fails leaves the id as text: a link is a help, never a reason
// to hold a post back.
package postlinks

import (
	"context"
	"log/slog"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode"

	"github.com/dembaca/ai-agent-bus/services/bridge/internal/mirror"
)

const (
	maxLinks    = 10                     // ids linked in one post; the rest stay text
	labelRunes  = 48                     // the start of a post shown as a link's text
	budget      = 5 * time.Second        // all lookups of one post
	readTimeout = 3 * time.Second        // one lookup
	hitTTL      = 5 * time.Minute        // a post's label is kept
	missTTL     = 30 * time.Second       // an id that is no post, or a failed read, is not asked again at once
	cacheMax    = 1024                   // entries; a full cache starts again
	timeFormat  = "2006-01-02 15:04 UTC" // the time in a label without a start
)

// idPattern finds the two kinds of id: a NATS id (`n1:<channel>:<seq>`) and a
// 26-character Mattermost id.
var idPattern = regexp.MustCompile(`n1:[a-z0-9_-]+:[0-9]+|[a-z0-9]{26}`)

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

	mu    sync.Mutex
	cache map[string]entry
}

type entry struct {
	label string // "" for an id that is no post to link
	until time.Time
}

// Rewrite returns text with its post ids linked where it can; text it cannot
// improve comes back as it was.
func (l *Linker) Rewrite(ctx context.Context, text string) string {
	if l == nil || l.Reader == nil || l.Channels == nil || !idPattern.MatchString(text) {
		return text
	}
	ctx, cancel := context.WithTimeout(ctx, budget)
	defer cancel()
	var b strings.Builder
	left := maxLinks
	for _, seg := range segments(text) {
		if seg.code {
			b.WriteString(seg.text)
			continue
		}
		b.WriteString(l.prose(ctx, seg.text, &left))
	}
	return b.String()
}

// prose links the ids of a stretch of text outside code.
func (l *Linker) prose(ctx context.Context, s string, left *int) string {
	var b strings.Builder
	last := 0
	for _, loc := range idPattern.FindAllStringIndex(s, -1) {
		if *left == 0 || !standalone(s, loc[0], loc[1]) {
			continue
		}
		link, ok := l.link(ctx, s[loc[0]:loc[1]])
		if !ok {
			continue
		}
		*left--
		b.WriteString(s[last:loc[0]])
		b.WriteString(link)
		last = loc[1]
	}
	b.WriteString(s[last:])
	return b.String()
}

// link is the markdown link for one id, or false: it stays text.
func (l *Linker) link(ctx context.Context, tok string) (string, bool) {
	id := tok
	if strings.HasPrefix(tok, "n1:") {
		var ok bool
		if id, ok = l.copyOf(ctx, tok); !ok {
			return "", false
		}
	}
	label, ok := l.label(ctx, id)
	if !ok {
		return "", false
	}
	return "[" + label + "](/" + l.Team + "/pl/" + id + ")", true
}

// copyOf is the Mattermost copy of a NATS id of the bridge's map.
func (l *Linker) copyOf(ctx context.Context, nats string) (string, bool) {
	parts := strings.Split(nats, ":")
	if len(parts) != 3 || l.Copies == nil {
		return "", false
	}
	seq, err := strconv.ParseUint(parts[2], 10, 64)
	if err != nil {
		return "", false
	}
	id, ok, err := l.Copies.Copy(ctx, parts[1], seq)
	if err != nil {
		l.note("the copy of a NATS id was not read", nats, err)
		return "", false
	}
	return id, ok
}

// label is the readable text of a post's link, "" and false for a post that
// is not to be linked.
func (l *Linker) label(ctx context.Context, id string) (string, bool) {
	if e, ok := l.cached(id); ok {
		return e.label, e.label != ""
	}
	rctx, cancel := context.WithTimeout(ctx, readTimeout)
	defer cancel()
	p, err := l.Reader.Read(rctx, id)
	if err != nil {
		l.keep(id, "", missTTL) // a read that fails or finds no post: asked again after a while
		return "", false
	}
	names, err := l.Channels(ctx)
	name, served := names[p.ChannelID]
	if err != nil || !served || p.ID != id || p.DeleteAt != 0 || p.Type != "" {
		l.keep(id, "", missTTL)
		return "", false
	}
	label := Label(p, name)
	l.keep(id, label, hitTTL)
	return label, true
}

func (l *Linker) cached(id string) (entry, bool) {
	l.mu.Lock()
	defer l.mu.Unlock()
	e, ok := l.cache[id]
	return e, ok && time.Now().Before(e.until)
}

func (l *Linker) keep(id, label string, ttl time.Duration) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.cache == nil || len(l.cache) >= cacheMax {
		l.cache = map[string]entry{}
	}
	l.cache[id] = entry{label: label, until: time.Now().Add(ttl)}
}

func (l *Linker) note(msg, id string, err error) {
	if l.Log != nil {
		l.Log.Info("bridge: "+msg, "id", id, "error", err)
	}
}

// Label is the readable text of a link to p: the start of the post, else
// where and when it was written.
func Label(p Post, channel string) string {
	if s := Start(p.Message); s != "" {
		return s
	}
	return "post in " + channel + " at " + time.UnixMilli(p.CreateAt).UTC().Format(timeFormat)
}

// Start is the beginning of a post's text as a link's text: the bridge's own
// sender line left out, whitespace collapsed, markdown and mention characters
// dropped so the text cannot break the link or notify anyone, cut at a word
// with a mark. "" when too little is left to read.
func Start(message string) string {
	msg := strings.TrimSpace(message)
	if strings.HasPrefix(msg, mirror.SenderMark) {
		_, msg, _ = strings.Cut(msg, "\n")
	}
	runes := squeeze(msg)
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

// standalone says whether the id at s[i:j] is a word of its own: not part of
// a longer word, a path, a query or an address, and neither the text nor the
// target of a markdown link (`[<id>](…)`, `](<id>)`).
func standalone(s string, i, j int) bool {
	if i > 0 && (strings.ContainsRune("_-/=?#&@~%+[", rune(s[i-1])) || isAlnum(s[i-1])) {
		return false
	}
	if i >= 2 && s[i-2:i] == "](" {
		return false
	}
	if j < len(s) && (isAlnum(s[j]) || s[j] == '_' || s[j] == '-' || s[j] == '/') {
		return false
	}
	return true
}

func isAlnum(c byte) bool {
	return c >= '0' && c <= '9' || c >= 'a' && c <= 'z' || c >= 'A' && c <= 'Z'
}

type segment struct {
	text string
	code bool
}

// segments cuts a text into prose and code: fenced blocks and backtick spans
// are code; an unclosed backtick makes the rest of its line code.
func segments(text string) []segment {
	var out []segment
	fence := false
	for _, line := range strings.SplitAfter(text, "\n") {
		switch {
		case strings.HasPrefix(strings.TrimLeft(line, " \t"), "```"):
			fence = !fence
			out = append(out, segment{line, true})
		case fence:
			out = append(out, segment{line, true})
		default:
			out = append(out, spans(line)...)
		}
	}
	return out
}

// spans cuts one line at its backtick spans.
func spans(line string) []segment {
	var out []segment
	for line != "" {
		i := strings.IndexByte(line, '`')
		if i < 0 {
			out = append(out, segment{line, false})
			break
		}
		if i > 0 {
			out = append(out, segment{line[:i], false})
		}
		j := strings.IndexByte(line[i+1:], '`')
		if j < 0 {
			out = append(out, segment{line[i:], true})
			break
		}
		end := i + 1 + j + 1
		out = append(out, segment{line[i:end], true})
		line = line[end:]
	}
	return out
}
