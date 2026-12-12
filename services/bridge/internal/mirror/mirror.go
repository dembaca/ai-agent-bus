// Package mirror turns NATS bus messages of a home into Mattermost posts with
// the bridge's own bot, or each agent's own bot where that is on (RT-6.44),
// one way (RT-6.36, ADR-016 point 4): the NATS side stays the source of
// truth, the mirror is for people.
//
// Every mirrored post carries the NATS id in its props, so an agent's MCP
// server drops it on read instead of reading it twice. A message already in
// the id map is skipped, so a restart after a crash neither repeats nor loses
// a post (best effort: a crash between the Mattermost post and the map write
// can repeat that one post, never drop one).
package mirror

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"github.com/dembaca/choirbus/services/bridge/internal/linkguard"
	"github.com/dembaca/choirbus/services/bridge/internal/message"
)

// MaxProps bounds the props a sender may carry through: the bus's own cap
// (a2a.user_props) is 2 000 characters of key and value.
const MaxProps = 2000

// MaxPost bounds a mirrored post's text: Mattermost refuses one above 16 383
// characters, so the mirror cuts to 16 000 runes and marks the cut. A bus post
// above that is one the agents read over NATS in full; the mirror is for
// people and says it was cut.
const MaxPost = 16000

// Post is what the bridge remembers about a mirrored message.
type Post struct {
	ID     string `json:"id"`             // the Mattermost post id
	RootID string `json:"root,omitempty"` // the Mattermost root, when it answers one
	// Reaction marks the entry of a reaction or an unreaction: it holds the
	// reacted post's id so the map still answers for the reaction's sequence,
	// but it is no way back, which stays the post's own (the Store's Save).
	Reaction bool `json:"reaction,omitempty"`
	// Answers are an ask's own alternatives as the asking agent sent them
	// (ask_answers), kept so a console answer's note can name the chosen one's
	// text (#654, ChoiceText); none for any other post or an older entry.
	Answers []string `json:"answers,omitempty"`
}

// Refused is Mattermost refusing a message for good (4xx, but not 429: a rate
// limit is transient). The reader logs it and moves on: one unmirrorable post
// must not stop a home.
type Refused struct {
	Status int
	Err    error
}

func (r *Refused) Error() string {
	return fmt.Sprintf("mattermost refused it (%d): %v", r.Status, r.Err)
}
func (r *Refused) Unwrap() error { return r.Err }

// Sink writes to Mattermost with the bridge's bot.
type Sink interface {
	// Create posts `text` in channelID, as a reply to rootID when that is set,
	// with props; it returns the new post's id.
	Create(ctx context.Context, channelID, text, rootID string, props map[string]any) (string, error)
	// React adds emoji to a post, Unreact removes the bridge's own reaction.
	React(ctx context.Context, postID, emoji string) error
	Unreact(ctx context.Context, postID, emoji string) error
}

// Store is the id map, the position and the reaction counts, in the bridge's
// own KV bucket.
type Store interface {
	Position(ctx context.Context, home string) (uint64, bool, error)
	Post(ctx context.Context, home string, seq uint64) (Post, bool, error)
	// Save remembers a mirror and moves the home's position. A message that
	// became a post also gets the way back from the post to its sequence; a
	// Post with Reaction set gets none, so a reaction never replaces the way
	// back of the post it reacted to.
	Save(ctx context.Context, home string, seq uint64, p Post) error
	// Reaction adds or removes one sender's reaction of a home's message and
	// emoji, and returns how many senders reacted; the bridge's bot reacts on
	// 1 and unreacts on 0.
	// The message is named by ref: its stream sequence in decimal (SeqRef),
	// or a Mattermost post named by its id (MMRef, replies).
	Reaction(ctx context.Context, home, ref, emoji, sender string, add bool) (int, error)
	// OwnReaction says whether the sender's own bot holds its reaction
	// (RT-6.44); SetOwnReaction records or clears that, beside the counts.
	OwnReaction(ctx context.Context, home, ref, emoji, sender string) (bool, error)
	SetOwnReaction(ctx context.Context, home, ref, emoji, sender string, on bool) error
}

// Links resolves an agent's name to the Mattermost username of its bot, when
// the link is proven, like RT-6.37 step 4. Unknown or unproven: "".
type Links interface {
	ShownAs(ctx context.Context, agent string) (string, error)
}

// LinksNone resolves nothing: the attribution names the NATS name (the phase
// before the presence consumer is wired in).
type LinksNone struct{}

// ShownAs implements Links.
func (LinksNone) ShownAs(context.Context, string) (string, error) { return "", nil }

// Bots gives an agent its own Mattermost bot to post and react with
// (RT-6.44, internal/agentbots); nil means the one bridge bot.
type Bots interface {
	Bot(ctx context.Context, name, home string) Sink
	// Unreact removes name's own bot's reaction from a post whatever state
	// the bot is in, nil when it is gone already; an error is retried.
	Unreact(ctx context.Context, name, post, emoji string) error
	// Forget drops a bot's client after Mattermost failed it, so the next
	// use finds the bot and mints its token again.
	Forget(name string)
}

// PostLinks turns the post ids of an agent's text, a post of the channel
// channelID, into readable permalinks (internal/postlinks, #476, RT-6.15
// step 7); what it cannot link stays as it was, and it never fails a post.
// A session links the texts of one post, its text and its ask's card (#723),
// under one bound; done ends it.
type PostLinks interface {
	Session(ctx context.Context, channelID string) (rewrite func(string) string, done func())
}

// Mirror mirrors messages of one home.
type Mirror struct {
	Home   string // the home's channel name, for the NATS subject and the id
	Prefix string // the props prefix, the same as the home's MM_PROPS_PREFIX
	Log    *slog.Logger
	Sink   Sink
	Store  Store
	Links  Links
	Bots   Bots // optional: the agents' own bots; nil posts everything with Sink
	// Asks (RT-6.11, ask.go) need the lookup of a person's username; without
	// it they are mirrored like any post. Replies and reactions (target.go) reads the posts a message names by Mattermost id
	// with Targets; without it nothing such is written.
	Targets   Targets
	People    People
	Directory Directory
	// Files (files.go): the copies of the posts, for the sender's
	// copy request; nil records none.
	Copies *Copies
	// PostLinks links the post ids in a mirrored text; nil leaves them text.
	PostLinks PostLinks
	// A person's answers from the console (answer.go, RT-6.42 step 14): the
	// account records, the usernames and the last answers; without all three
	// no note is posted, logged. Notes finds a note posted before a crash;
	// nil posts it again.
	Owners      Owners
	Usernames   Usernames
	Answers     Answers
	Notes       NoteCheck
	people      personCache
	mentions    mentionLimit
	answerDrops answerDropLog
	noteLimit   noteLimit
	folds       map[string]Fold // fold.<home>, read once (loadFolds)
	foldsRead   bool
	lookup      lookupState
	clock       func() time.Time // tests: the lookup bound's and the note limit's clock
}

// Handle mirrors one message; sender is the subject's last token, seq the
// stream sequence. It is idempotent: a message already saved is skipped.
func (m *Mirror) Handle(ctx context.Context, channelID func(context.Context) (string, error),
	sender string, seq uint64, msg message.Msg) error {
	if seen, done, err := m.Store.Post(ctx, m.Home, seq); err != nil {
		return err
	} else if done {
		// Already mirrored (a replay after a crash): only move the position on.
		return m.save(ctx, seq, seen)
	}
	cid, err := channelID(ctx)
	if err != nil {
		return err
	}
	shown, err := m.Links.ShownAs(ctx, sender)
	if err != nil {
		// Display only: a roster or presence hiccup must not stop a post.
		m.Log.Info("bridge: shown_as not resolved", "agent", sender, "error", err)
		shown = ""
	}
	linked := shown
	if shown == "" {
		shown = sender
	}
	// Replies (target.go): a Mattermost post named by its id is checked
	// before anything is looked up or written; one that fails is skipped.
	var mmTarget Target
	if named := msg.MMRoot + msg.MMRef; named != "" {
		t, ok, err := m.target(ctx, cid, sender, linked, named)
		if err != nil {
			return err
		}
		if ok && msg.MMRoot != "" && t.RootID != "" {
			// A reply to a reply joins its thread: the thread's root passes the
			// same check, so no reply lands in another agent's thread.
			_, ok, err = m.target(ctx, cid, sender, linked, t.RootID)
			if err != nil {
				return err
			}
		}
		if !ok {
			if msg.Kind == message.Post {
				m.Copies.Record(m.Home, seq, Copy{Sender: sender, Attached: []string{},
					Refused: refuseAll(msg.Files, WhyNotMirrored)})
			}
			return m.save(ctx, seq, Post{})
		}
		mmTarget = t
	}
	id := fmt.Sprintf("n1:%s:%d", m.Home, seq)
	link, done := m.linker(ctx, cid)
	defer done()
	text := m.linkIDs(link, msg.Text)
	keep, cards, asks := "", []any(nil), msg.Kind == message.Post
	in := msg.Props
	if asks {
		// The ask's card and its one mention; its own keys never pass.
		if keep, cards, err = m.ask(ctx, sender, id, msg, link); err != nil {
			return err
		}
		m.logOutsider(ctx, cid, sender, keep)
		in = m.withoutAsk(msg.Props)
		text = m.questionLine(msg, text, cards)
	}
	cards = m.withDebugCard(cards, id, msg)
	props := m.senderProps(in)
	props[m.Prefix+"nats_id"] = id
	props[m.Prefix+"shown_as"] = shown
	p := Post{}
	switch msg.Kind {
	case message.Post:
		root := ""
		if msg.MMRoot != "" {
			root = mmTarget.ThreadRoot()
		} else if msg.Root != nil {
			if r, ok, err := m.Store.Post(ctx, m.Home, *msg.Root); err != nil {
				return err
			} else if ok && r.ID != "" {
				// The entry may itself be a Mattermost reply (a person's, or a
				// mirrored agent reply): Mattermost refuses a reply as a root, so
				// the copy joins that reply's thread.
				root = r.ID
				if r.RootID != "" {
					root = r.RootID
				}
			} else {
				props[m.Prefix+"nats_root"] = fmt.Sprintf("n1:%s:%d", m.Home, *msg.Root)
			}
		}
		if cards != nil {
			props["attachments"] = cards
		}
		// Files (files.go): the files go only with the sender's own
		// bot, which uploaded them; the bridge bot never posts one.
		attached, refusedFiles := []string{}, []RefusedFile(nil)
		create := func(root string) (string, error) {
			if own := m.own(ctx, sender); own != nil {
				// The agent's own bot shows who wrote it: no attribution line.
				text := Cut(DefuseMentionsExcept(unmark(text), keep))
				if len(msg.Files) > 0 {
					pid, in, out, err := m.copyFiles(ctx, own, sender, cid, text, root, props, msg.Files)
					if err == nil {
						attached, refusedFiles = in, out
					}
					return pid, err
				}
				pid, err := own.Create(ctx, cid, text, root, props)
				m.failed(sender, err)
				return pid, err
			}
			refusedFiles = refuseAll(msg.Files, WhyNoBot)
			return m.Sink.Create(ctx, cid, attribution(shown, text, keep)+notAttached(refusedFiles), root, props)
		}
		pid, err := create(root)
		var refused *Refused
		if err != nil && root != "" && msg.Root != nil && errors.As(err, &refused) &&
			strings.Contains(strings.ToLower(refused.Error()), "root") {
			// RT-6.36 step 4: safety net for a root whose copy was really deleted:
			// Mattermost's refusal names root_id, and the reply goes top-level
			// naming the NATS root, as the MCP server's own reply does, so nobody
			// who reads Mattermost loses it.
			m.Log.Warn("bridge: the refusal names the root_id, the reply goes top-level",
				"home", m.Home, "agent", sender, "seq", seq, "mm_root", root, "nats_root", *msg.Root, "error", err)
			props[m.Prefix+"nats_root"] = fmt.Sprintf("n1:%s:%d", m.Home, *msg.Root)
			root = ""
			pid, err = create("")
		}
		if err != nil {
			if errors.As(err, &refused) {
				// skipped by the reader for good: the copy op reports it
				m.Copies.Record(m.Home, seq, Copy{Sender: sender, Attached: []string{},
					Refused: refuseAll(msg.Files, WhyRefused)})
			}
			return err
		}
		p = Post{ID: pid, RootID: root, Answers: m.askAnswers(msg)}
		// Recorded before the position moves, so a copy request that sees
		// the position past it finds its entry (internal/files).
		m.Copies.Record(m.Home, seq, Copy{Sender: sender, PostID: pid, Attached: attached, Refused: refusedFiles})
	case message.Reaction, message.Unreaction:
		if msg.MMRef != "" {
			// Replies: counted under the Mattermost id; the map keeps no way
			// back from that post to this message.
			if msg.Kind == message.Reaction {
				err = m.react(ctx, sender, MMRef(mmTarget.ID), mmTarget.ID, msg.Emoji)
			} else {
				err = m.unreact(ctx, sender, MMRef(mmTarget.ID), mmTarget.ID, msg.Emoji)
			}
			if err != nil {
				return err
			}
			return m.save(ctx, seq, Post{})
		}
		target, ok, err := m.Store.Post(ctx, m.Home, *msg.Ref)
		if err != nil {
			return err
		}
		if !ok || target.ID == "" {
			// An entry without an id is a message that was refused or skipped.
			m.Log.Info("bridge: a reaction to an unknown post is skipped",
				"home", m.Home, "ref", *msg.Ref, "emoji", msg.Emoji)
			return m.save(ctx, seq, Post{})
		}
		if msg.Kind == message.Reaction {
			err = m.react(ctx, sender, SeqRef(*msg.Ref), target.ID, msg.Emoji)
		} else {
			err = m.unreact(ctx, sender, SeqRef(*msg.Ref), target.ID, msg.Emoji)
		}
		var refused *Refused
		if errors.As(err, &refused) {
			// RT-6.36 step 4: the copy it names is gone (deleted): skipped once,
			// the reader does not retry a refusal.
			m.Log.Info("bridge: a reaction on a post whose copy is gone is skipped",
				"home", m.Home, "agent", sender, "seq", seq, "ref", *msg.Ref, "mm_post", target.ID, "emoji", msg.Emoji, "error", err)
			return m.save(ctx, seq, Post{})
		}
		if err != nil {
			return err
		}
		// A reaction makes no post of its own; keep the target so the map
		// still answers for the sequence, and move on. The way back from the
		// post to its sequence stays the post's: Reaction keeps it from being
		// overwritten with this reaction's (#297).
		p = Post{ID: target.ID, RootID: target.RootID, Reaction: true}
	default:
		return errors.New("bridge: unknown message kind")
	}
	return m.save(ctx, seq, p)
}

// linkIDs is the text of a post of the channel cid as the copy shows it: first
// the link guard (RT-6.15 step 4, #627) writes out every link that is not what
// it shows, for any NATS client, then the post ids are linked, as it is without
// PostLinks. The guard runs first so the bridge's own permalinks, which the
// linker adds, are never guarded. Links make a text longer: one that would pass
// MaxPost keeps its ids as text (the guarded text, never the original), so Cut
// never ends a post inside a link.
func (m *Mirror) linkIDs(link func(string) string, text string) string {
	text = linkguard.Guard(text)
	if link == nil {
		return text
	}
	linked := link(text)
	// measured as it is posted: defusing a mention adds a character to each @
	if utf8.RuneCountInString(DefuseMentions(linked)) > MaxPost {
		return text
	}
	return linked
}

// linker is the session that links the ids of one post of the channel cid, its
// text and its ask's card under one bound (#723); nil without PostLinks.
func (m *Mirror) linker(ctx context.Context, cid string) (func(string) string, func()) {
	if m.PostLinks == nil {
		return nil, func() {}
	}
	return m.PostLinks.Session(ctx, cid)
}

// own is the sender's own bot, nil for the bridge bot (RT-6.44).
func (m *Mirror) own(ctx context.Context, sender string) Sink {
	if m.Bots == nil {
		return nil
	}
	return m.Bots.Bot(ctx, sender, m.Home)
}

// failed drops the sender's bot client when Mattermost refused its token
// (401, 403): the bot is found and minted again after the backoff. A rate
// limit, a 5xx or a timeout keeps the client; the reader retries the message
// under the same bot.
func (m *Mirror) failed(sender string, err error) {
	if Revoked(err) {
		m.Bots.Forget(sender)
	}
}

// Revoked says Mattermost refused the token itself (401, 403), told by the
// status an error carries (mm.StatusError).
func Revoked(err error) bool {
	var st interface{ HTTPStatus() int }
	if !errors.As(err, &st) {
		return false
	}
	s := st.HTTPStatus()
	return s == 401 || s == 403
}

// react adds the sender's reaction: under its own bot, recorded so the
// removal goes to that bot whatever state it is in then; else under the
// bridge bot, which reacts once for all senders without one.
func (m *Mirror) react(ctx context.Context, sender, ref, post, emoji string) error {
	if own := m.own(ctx, sender); own != nil {
		err := own.React(ctx, post, emoji)
		m.failed(sender, err)
		if err != nil {
			return err
		}
		return m.Store.SetOwnReaction(ctx, m.Home, ref, emoji, sender, true)
	}
	n, err := m.Store.Reaction(ctx, m.Home, ref, emoji, sender, true)
	if err != nil {
		return err
	}
	if n == 1 {
		if err := m.Sink.React(ctx, post, emoji); err != nil {
			// The set moved with the reaction; a refused one must not be
			// counted, so take it back before returning.
			if _, undo := m.Store.Reaction(ctx, m.Home, ref, emoji, sender, false); undo != nil {
				m.Log.Error("bridge: reaction count out of step", "post", post, "emoji", emoji)
			}
			return err
		}
	}
	return nil
}

// unreact removes the sender's reaction wherever it went: the own bot's, by
// its record, through Bots.Unreact (its client, or the admin account as the bot,
// so a bot in its backoff loses no removal), and the sender's place in the
// bridge bot's count, in case it reacted before its bot was there; the
// bridge bot's reaction goes when that count reaches 0. A reaction or post
// already gone (404) counts as removed; anything else is retried, each step
// idempotent.
func (m *Mirror) unreact(ctx context.Context, sender, ref, post, emoji string) error {
	had, err := m.Store.OwnReaction(ctx, m.Home, ref, emoji, sender)
	if err != nil {
		return err
	}
	if had {
		if m.Bots == nil {
			m.Log.Warn("bridge: an own bot's reaction stays: agent bots are off", "post", post, "emoji", emoji)
		} else if err := m.Bots.Unreact(ctx, sender, post, emoji); err != nil && !refused(err) {
			return err
		}
		if err := m.Store.SetOwnReaction(ctx, m.Home, ref, emoji, sender, false); err != nil {
			return err
		}
	}
	n, err := m.Store.Reaction(ctx, m.Home, ref, emoji, sender, false)
	if err != nil {
		return err
	}
	if n == 0 {
		if err := m.Sink.Unreact(ctx, post, emoji); err != nil && !refused(err) {
			if _, undo := m.Store.Reaction(ctx, m.Home, ref, emoji, sender, true); undo != nil {
				m.Log.Error("bridge: reaction count out of step", "post", post, "emoji", emoji)
			}
			return err
		}
	}
	return nil
}

func refused(err error) bool {
	var r *Refused
	return errors.As(err, &r)
}

// save writes the map and the position although the reader may be stopping:
// a post that Mattermost accepted must be remembered, or a restart repeats it.
func (m *Mirror) save(ctx context.Context, seq uint64, p Post) error {
	sctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
	defer cancel()
	return m.Store.Save(sctx, m.Home, seq, p)
}

// senderProps keeps what a sender may carry through: keys with the bus props
// prefix and scalar values, without the keys the bridge itself sets (a forged
// system, nats_id, shown_as or nats_root must not reach Mattermost). Nothing
// else from Mattermost's own prop namespace passes, so no from_webhook, no
// override_username, no attachments. Too many bytes: the sender's props go.
func (m *Mirror) senderProps(in map[string]any) map[string]any {
	out := map[string]any{}
	for k, v := range in {
		if !strings.HasPrefix(k, m.Prefix) {
			continue
		}
		switch v.(type) {
		case string, bool, json.Number, float64, int, int64:
		default:
			continue
		}
		switch strings.TrimPrefix(k, m.Prefix) {
		case "system", "nats_id", "shown_as", "nats_root", debugCard:
			continue
		}
		out[k] = v
	}
	if raw, err := json.Marshal(out); err != nil || len(raw) > MaxProps {
		return map[string]any{}
	}
	return out
}

// Attribution puts the sender above the text, as the bridge posts with one
// bot for every agent (the pilot's decision): a line of its own, so Markdown
// blocks and tables below it stay intact.
// SenderMark starts the sender line. The bridge strips it from every text, so
// a post cannot imitate the line: its own "**agent-other**" lacks the mark.
const SenderMark = "▍"

func Attribution(shown, text string) string {
	return attribution(shown, text, "")
}

// attribution is Attribution keeping the mention of keep (an ask's, ask.go).
func attribution(shown, text, keep string) string {
	// The sender line is ours and marked; the text cannot move it. Mentions in
	// the text would notify people through the bridge's bot, so every @ gets a
	// zero-width space after it. Cut after defusing, so the limit holds for what
	// is posted.
	return SenderMark + "**" + shown + "**\n\n" + Cut(DefuseMentionsExcept(unmark(text), keep))
}

// unmark replaces SenderMark in a mirrored text, under the bridge bot and an
// agent's own bot alike, so no text imitates a sender line.
func unmark(text string) string { return strings.ReplaceAll(text, SenderMark, "▏") }

// DefuseMentions makes @channel, @all and @name in a mirrored text plain text, as the MCP
// server reads a mention (RT-6.11 step 1, server._MENTION_RE): an @ that Mattermost would read
// as one gets a zero-width space after it, which is an @ that no letter or digit stands before
// and a letter or digit follows. Code is left as written (#827): a fenced block and a code span
// keep every @, Mattermost takes no mention from them, so a command copied from a post (a
// jsonpath `[?(@.name=="x")]`, `user@host`, `@choirbus/pi`) stays what it was.
func DefuseMentions(text string) string { return defuse(text, -1) }

// defuse is DefuseMentions, but the @ at byte keep (an ask's own mention, ask.go) stays; with
// keep < 0 none does.
func defuse(text string, keep int) string {
	if !strings.Contains(text, "@") {
		return text
	}
	var b strings.Builder
	b.Grow(len(text) + 8)
	for i := 0; i < len(text); {
		if n := codeEnd(text, i); n > i {
			b.WriteString(text[i:n])
			i = n
			continue
		}
		r, size := utf8.DecodeRuneInString(text[i:])
		b.WriteString(text[i : i+size])
		if r == '@' && i != keep && readAsMention(text, i) {
			b.WriteRune('\u200b')
		}
		i += size
	}
	return b.String()
}

// readAsMention: the @ at i starts something Mattermost reads as a mention: no letter or digit
// stands before it (so not `a@b.example`), an ASCII letter or digit follows (a name's start).
func readAsMention(text string, i int) bool {
	if i > 0 {
		prev, _ := utf8.DecodeLastRuneInString(text[:i])
		if unicode.IsLetter(prev) || unicode.IsDigit(prev) {
			return false
		}
	}
	if i+1 >= len(text) {
		return false
	}
	c := text[i+1]
	return c >= '0' && c <= '9' || c >= 'a' && c <= 'z' || c >= 'A' && c <= 'Z'
}

// codeEnd: where the code that starts at byte i ends (exclusive), or i when none starts there.
// As CommonMark and Mattermost read it, a fenced block opens only on a line of its own (at most
// three spaces of indent, a run of three or more backticks, no backtick after it on that line)
// and ends with a line of at least as many backticks; unclosed, it runs to the text's end. Any
// other run of backticks, three or more too, opens a code span only when the same run closes it
// on the same line; else it is plain text. A run that hid the rest of a text from the guard
// would let a mention through: `x ``` @channel` is no code, and notifies the channel.
func codeEnd(text string, i int) int {
	if text[i] != '`' {
		return i
	}
	n := 1
	for i+n < len(text) && text[i+n] == '`' {
		n++
	}
	if i > 0 && text[i-1] == '`' {
		return i // inside a run that was read from its start
	}
	run := text[i : i+n]
	if n >= 3 && lineStart(text, i) && !strings.Contains(restOfLine(text[i+n:]), "`") {
		return fenceEnd(text, i+n, n)
	}
	line := restOfLine(text[i+n:])
	for from := 0; ; {
		j := strings.Index(line[from:], run)
		if j < 0 {
			return i
		}
		j += from
		if j > 0 && line[j-1] != '`' && (j+n >= len(line) || line[j+n] != '`') {
			return i + n + j + n
		}
		from = j + n
	}
}

// restOfLine: text up to the next newline.
func restOfLine(text string) string {
	if nl := strings.IndexByte(text, '\n'); nl >= 0 {
		return text[:nl]
	}
	return text
}

// lineStart: byte i is the first non-blank of its line, after at most three spaces.
func lineStart(text string, i int) bool {
	for back := 0; back <= 3; back++ {
		if i-back == 0 || text[i-back-1] == '\n' {
			return true
		}
		if text[i-back-1] != ' ' {
			return false
		}
	}
	return false
}

// fenceEnd: the end of a fenced block whose opening run of n backticks ends at byte from: after
// the first later line of at least n backticks and nothing but blanks, else the text's end.
func fenceEnd(text string, from, n int) int {
	pos := from
	for {
		nl := strings.IndexByte(text[pos:], '\n')
		if nl < 0 {
			return len(text)
		}
		pos += nl + 1
		line := restOfLine(text[pos:])
		trimmed := strings.TrimLeft(line, " ")
		if len(line)-len(trimmed) > 3 {
			continue
		}
		ticks := len(trimmed) - len(strings.TrimLeft(trimmed, "`"))
		if ticks >= n && strings.Trim(trimmed[ticks:], " \t") == "" {
			return pos + len(line)
		}
	}
}

// Cut shortens text to MaxPost runes, with a mark when it did.
func Cut(text string) string {
	if utf8.RuneCountInString(text) <= MaxPost {
		return text
	}
	runes := []rune(text)
	return string(runes[:MaxPost]) + " …"
}
