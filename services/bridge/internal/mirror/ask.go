package mirror

// Plan B piece 6 (RT-6.11, ADR-014 phase 5): an ask to a human that the
// agent sent over NATS. With the piece switched on for the home, the bridge
// posts its card and keeps the one mention of the person it asks; with the
// piece off, an ask is mirrored like any other post (its mentions defused,
// no card), as before.

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"regexp"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"github.com/dembaca/choirbus/services/bridge/internal/linkguard"
	"github.com/dembaca/choirbus/services/bridge/internal/message"
)

// AskPiece is plan B's piece number of asks to humans and their answers.
const AskPiece = 6

// MaxCard bounds the characters of an ask's card, all its texts together:
// the same bound as a post's text.
const MaxCard = MaxPost

// maxCardFields bounds the fields of one card; an ask has at most eight.
const maxCardFields = 20

// personTTL is how long a lookup of a person's username holds.
const personTTL = 5 * time.Minute

// MentionsPerHour bounds the mentions the bridge keeps for one sender in an
// hour, asks and reminders together: an agent asks one human at a time, and
// a reminder comes hours apart (RT-6.19); past it the mention is plain.
const MentionsPerHour = 20

// The props of an ask over NATS, after the props prefix: the card and the
// alternatives as JSON text, and the username its text mentions.
const (
	askCard    = "ask_card"
	askAnswers = "ask_answers"
	askTo      = "ask_to"
	askKind    = "a2a_kind" // the bus's note, flat: the post's kind
)

// cardColors are the colours an ask's card may have: red for a blocking
// ask, amber for any other, grey for the debug card after it (RT-6.31).
var cardColors = map[string]bool{"#d24b4e": true, "#e8a317": true, "#8b8b8b": true}

var usernameRE = regexp.MustCompile(`^[a-z0-9][a-z0-9._-]{0,63}$`)

// Switches says which plan B pieces are on in a channel (presence.Switches).
type Switches interface {
	On(piece int, channel string) bool
}

// People gives the Mattermost user id of a username's account when it is
// a person's: it exists, is active and is no bot; "" otherwise, not an
// error. An error is a failed read (mm.Client.Person).
type People interface {
	Person(ctx context.Context, username string) (string, error)
}

// Members, when People has it, says whether an account is a member of a
// channel. Only for the log: a kept mention of a person outside the home is
// logged, never changed (the owner's decision on #281, an open point).
type Members interface {
	Member(ctx context.Context, channelID, userID string) (bool, error)
}

// logOutsider logs a kept mention of a person who is no member of the home's
// channel, or whose membership could not be read; what is posted stays as is.
func (m *Mirror) logOutsider(ctx context.Context, channelID, sender, keep string) {
	mem, ok := m.People.(Members)
	if keep == "" || !ok {
		return
	}
	id, _ := m.person(ctx, keep) // cached by ask
	if id == "" {
		return
	}
	in, err := mem.Member(ctx, channelID, id)
	switch {
	case err != nil:
		m.Log.Info("bridge: an ask's mention is kept; the person's membership was not read",
			"home", m.Home, "agent", sender, "error", err)
	case !in:
		m.Log.Warn("bridge: an ask mentions a person who is no member of the home",
			"home", m.Home, "agent", sender, "person", keep)
	}
}

// Directory names the person the login service's account record binds a
// Mattermost account to ("" for none): the people an ask may mention
// (ADR-014 phase 5, piece 6; inbound.Accounts).
type Directory interface {
	Anchor(userID string) string
}

type personSeen struct {
	id string
	at time.Time
}

// personCache remembers People's answers for personTTL.
type personCache struct {
	mu   sync.Mutex
	seen map[string]personSeen
}

func (c *personCache) get(name string, now time.Time) (string, bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	s, ok := c.seen[name]
	if !ok || now.Sub(s.at) >= personTTL {
		return "", false
	}
	return s.id, true
}

func (c *personCache) put(name, id string, now time.Time) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.seen == nil {
		c.seen = map[string]personSeen{}
	}
	if len(c.seen) > 1000 {
		c.seen = map[string]personSeen{}
	}
	c.seen[name] = personSeen{id, now}
}

// mentionLimit counts the mentions kept per sender in the last hour.
type mentionLimit struct {
	mu   sync.Mutex
	kept map[string][]keptMention
}

// keptMention is one unit spent at at, for the message id: a retry of the same
// message spends nothing more (#287).
type keptMention struct {
	at time.Time
	id string
}

// take says whether sender may have the mention of message id kept now, and
// counts it once: the same message again, as a retry after a failed create is,
// is let through without a second unit.
func (l *mentionLimit) take(sender, id string, now time.Time) bool {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.kept == nil {
		l.kept = map[string][]keptMention{}
	}
	recent := l.kept[sender][:0]
	for _, t := range l.kept[sender] {
		if now.Sub(t.at) < time.Hour {
			recent = append(recent, t)
		}
	}
	for _, t := range recent {
		if t.id == id {
			l.kept[sender] = recent
			return true
		}
	}
	if len(recent) >= MentionsPerHour {
		l.kept[sender] = recent
		return false
	}
	l.kept[sender] = append(recent, keptMention{now, id})
	return true
}

// asksOn says whether piece 6 is on for this home.
func (m *Mirror) asksOn() bool {
	return m.Switches != nil && m.Switches.On(AskPiece, m.Home)
}

// askKind says whether a post is an ask (kind ask, top-level) or its
// reminder (kind reminder, in a thread, also a Mattermost one named by
// `mm_root` with piece 7 on: an ask asked before the switch, target.go): ""
// for anything else, also for a reminder without a root, which would mention
// someone outside any ask.
func (m *Mirror) askKind(msg message.Msg) string {
	k, _ := msg.Props[m.Prefix+askKind].(string)
	switch {
	case k == "ask" && msg.Root == nil && msg.MMRoot == "",
		k == "reminder" && (msg.Root != nil || msg.MMRoot != ""):
		return k
	}
	return ""
}

// askAnswers are an ask's own alternatives (ask_answers, a JSON list of texts) for its
// Store entry (#654): two to four, each neutralised for the bridge's own note before it
// is kept (one line, links checked, no sender mark, no mention: a sender's text must not
// forge a second note line, a misleading link or the mark) and cut to maxAnswerText
// characters; none for any other post or a list that is not one.
func (m *Mirror) askAnswers(msg message.Msg) []string {
	raw, ok := msg.Props[m.Prefix+askAnswers].(string)
	if !ok || m.askKind(msg) != "ask" {
		return nil
	}
	var got []string
	if json.Unmarshal([]byte(raw), &got) != nil || len(got) < 2 || len(got) > 4 {
		return nil
	}
	for i, s := range got {
		s = DefuseMentions(unmark(linkguard.Guard(strings.Join(strings.Fields(s), " "))))
		if r := []rune(s); len(r) > maxAnswerText {
			s = string(r[:maxAnswerText])
		}
		got[i] = s
	}
	return got
}

// maxAnswerText bounds one kept answer text: the note names it, nothing more.
const maxAnswerText = 200

// withoutAsk is props without the ask's own keys, which the bridge reads
// itself and never passes through.
func (m *Mirror) withoutAsk(props map[string]any) map[string]any {
	out := make(map[string]any, len(props))
	for k, v := range props {
		switch strings.TrimPrefix(k, m.Prefix) {
		case askCard, askAnswers, askTo:
			if strings.HasPrefix(k, m.Prefix) {
				continue
			}
		}
		out[k] = v
	}
	return out
}

// ask reads what the bridge does for an ask with piece 6 on: the one
// username whose mention it keeps ("" for none: everything is defused) and
// the card to post as the copy's attachments (nil for none). The username
// counts only when the first line of the text mentions it, it names no
// group (channel, all, here), Mattermost says it is an active person's
// account, the login service's record binds that account to a person (the
// directory) and the sender is within MentionsPerHour; a card that breaks a
// rule is left out and logged, the post goes without it. An error is a
// lookup that failed for a while (a 5xx, a 429, the network): the reader
// tries the message again; any other refusal counts as no person.
func (m *Mirror) ask(ctx context.Context, sender, msgID string, msg message.Msg, link func(string) string) (string, []any, error) {
	text, props := msg.Text, msg.Props
	kind := m.askKind(msg)
	if kind == "" {
		if _, ok := props[m.Prefix+askCard]; ok {
			m.cardSkipped(msgID, "the post is no top-level ask (its kind, or it has a root)")
		}
		return "", nil, nil
	}
	var cards []any
	if kind == "ask" {
		cards = m.askCards(msgID, props, link)
	}
	name, _ := props[m.Prefix+askTo].(string)
	name = strings.ToLower(name)
	if !usernameRE.MatchString(name) || name == "channel" || name == "all" || name == "here" {
		return "", cards, nil
	}
	if _, ok := mentionAt(firstLine(text), name); !ok {
		return "", cards, nil
	}
	id, err := m.person(ctx, name)
	if err != nil {
		if transient(err) {
			return "", nil, err
		}
		m.Log.Warn("bridge: an ask's mention is plain: the username was refused", "home", m.Home,
			"agent", sender, "error", err)
		id = ""
	}
	if id == "" {
		return "", cards, nil
	}
	if m.Directory == nil || m.Directory.Anchor(id) == "" {
		m.Log.Info("bridge: an ask's mention is plain: no account record binds the person",
			"home", m.Home, "agent", sender)
		return "", cards, nil
	}
	if !m.mentions.take(sender, msgID, time.Now()) {
		m.Log.Warn("bridge: an ask's mention is plain: the sender's mentions this hour are used up",
			"home", m.Home, "agent", sender, "limit", MentionsPerHour)
		return "", cards, nil
	}
	return name, cards, nil
}

// askCards is the copy's attachments from an ask's card (Card), or the stand-in
// holding its question when the bridge cannot take it (TitleCard, #621); logged
// whenever the card is left out. link, when set, links the post ids in the
// card's text and field values (#723).
func (m *Mirror) askCards(msgID string, props map[string]any, link func(string) string) []any {
	raw, ok := props[m.Prefix+askCard].(string)
	if !ok {
		m.cardSkipped(msgID, "the ask carries no card")
		return nil
	}
	got, err := linkedCard(raw, link)
	if err != nil {
		// #621: the copy keeps the question all the same, as a card of its own
		cards := TitleCard(raw)
		m.Log.Warn("bridge: an ask's card is left out", "home", m.Home, "post", msgID,
			"error", err, "question_kept", cards != nil)
		return cards
	}
	return got
}

// cardOff logs a post that carries an ask's card where the copy takes none because
// asks are off in the home (#621); asks says the copy reads them.
func (m *Mirror) cardOff(asks bool, natsID string, msg message.Msg) {
	if _, ok := msg.Props[m.Prefix+askCard]; ok && !asks && msg.Kind == message.Post {
		m.cardSkipped(natsID, "asks are off in this home (plan B piece 6)")
	}
}

// maxQuestionLine bounds the question the copy's text repeats.
const maxQuestionLine = 300

// questionLine is an ask's text with its question after the mention on the first line,
// `🙋 @dembaca — <question>` (#621): Mattermost's search and a mention's notification
// read only a post's text, never its card, so a question only in the card could not be
// found. The question is the card's title as the copy shows it (neutralised by Card or
// TitleCard), cut to maxQuestionLine; the text as it is for a reminder, a card without
// a title, or a first line that holds the question already.
func (m *Mirror) questionLine(msg message.Msg, text string, cards []any) string {
	if m.askKind(msg) != "ask" || len(cards) == 0 {
		return text
	}
	c, _ := cards[0].(map[string]any)
	q, _ := c["title"].(string)
	// the text is neutralised again when posted: the title's own defusing would double
	q = strings.Join(strings.Fields(strings.ReplaceAll(q, "\u200b", "")), " ")
	first, rest, _ := strings.Cut(text, "\n")
	if q == "" || strings.Contains(first, q) {
		return text
	}
	if r := []rune(q); len(r) > maxQuestionLine {
		q = string(r[:maxQuestionLine]) + "…"
	}
	if rest != "" {
		rest = "\n" + rest
	}
	return first + " — " + q + rest
}

// cardSkipped logs an ask's card the copy goes without for a reason Card does not
// give (#621): before, such a copy showed only the mention, with nothing in the log.
func (m *Mirror) cardSkipped(natsID, why string) {
	m.Log.Warn("bridge: an ask's card is left out", "home", m.Home, "post", natsID, "why", why)
}

// transient says whether a failed lookup may succeed when tried again: a
// 5xx, a 429 or no answer at all (the network, a timeout).
func transient(err error) bool {
	var st interface{ HTTPStatus() int }
	if !errors.As(err, &st) {
		return true
	}
	s := st.HTTPStatus()
	return s >= 500 || s == 429
}

func (m *Mirror) person(ctx context.Context, name string) (string, error) {
	if m.People == nil {
		return "", nil
	}
	now := time.Now()
	if id, ok := m.people.get(name, now); ok {
		return id, nil
	}
	id, err := m.People.Person(ctx, name)
	if err != nil {
		return "", err
	}
	m.people.put(name, id, now)
	return id, nil
}

func firstLine(text string) string {
	if i := strings.IndexByte(text, '\n'); i >= 0 {
		return text[:i]
	}
	return text
}

func nameByte(b byte) bool {
	return b >= 'a' && b <= 'z' || b >= 'A' && b <= 'Z' || b >= '0' && b <= '9' || b == '.' || b == '_' || b == '-'
}

// mentionAt is the byte index of the first "@name" in text that ends where
// the name ends (case does not matter), and whether there is one.
func mentionAt(text, name string) (int, bool) {
	for i := 0; i < len(text); i++ {
		if text[i] != '@' || i+1+len(name) > len(text) {
			continue
		}
		if !strings.EqualFold(text[i+1:i+1+len(name)], name) {
			continue
		}
		if end := i + 1 + len(name); end < len(text) && nameByte(text[end]) {
			continue
		}
		return i, true
	}
	return 0, false
}

// DefuseMentionsExcept is DefuseMentions but for the first mention of keep
// on the text's first line, which stays a mention; "" keeps none.
func DefuseMentionsExcept(text, keep string) string {
	if keep == "" {
		return DefuseMentions(text)
	}
	i, ok := mentionAt(firstLine(text), keep)
	if !ok {
		return DefuseMentions(text)
	}
	end := i + 1 + len(keep)
	return DefuseMentions(text[:i]) + text[i:end] + DefuseMentions(text[end:])
}

type cardField struct {
	Title string `json:"title"`
	Value string `json:"value"`
	Short bool   `json:"short"`
}

type card struct {
	Color    string      `json:"color"`
	Fallback string      `json:"fallback"`
	Title    string      `json:"title"`
	Text     string      `json:"text"` // the debug card's body (RT-6.31 step 5): an ask's has none
	Fields   []cardField `json:"fields"`
}

// Card reads an ask's card from its JSON text: one or two cards (the ask's
// and a debug card), each with a colour of cardColors, a fallback, an
// optional title and at most maxCardFields fields of a title, a value and
// short; no other key. Every text is neutralised as a post's is (no
// mention, no sender mark), and all of them together hold at most MaxCard
// characters: a longer one loses its debug card first, then its longest texts
// are cut (fitCard, #621). The result is the attachments prop of the copy.
func Card(raw string) ([]any, error) {
	return linkedCard(raw, nil)
}

// linkedCard is Card with the post ids of its text and field values
// linked by link (#723, RT-6.15 step 7), where the cards still fit MaxCard
// with the links; else every id stays text.
func linkedCard(raw string, link func(string) string) ([]any, error) {
	if !utf8.ValidString(raw) {
		return nil, errors.New("the card is not valid UTF-8")
	}
	dec := json.NewDecoder(bytes.NewReader([]byte(raw)))
	dec.DisallowUnknownFields()
	var cards []card
	if err := dec.Decode(&cards); err != nil {
		return nil, errors.New("the card is not a list of cards")
	}
	if dec.More() {
		return nil, errors.New("the card has text after it")
	}
	if len(cards) == 0 || len(cards) > 2 {
		return nil, errors.New("one or two cards")
	}
	for _, c := range cards {
		if !cardColors[c.Color] {
			return nil, errors.New("a card's colour is not an ask's")
		}
		if len(c.Fields) > maxCardFields {
			return nil, errors.New("too many fields")
		}
	}
	return fitCard(cards, link)
}

// cutMark ends a text the bridge cut to fit a card into MaxCard.
const cutMark = " … (cut)"

// fitCard is the copy's cards within MaxCard (#621): as they are when they fit; else
// without the debug card after the ask's; else with the longest of the ask card's
// texts cut, marked cutMark, until they fit. Never the ask's card dropped for its
// length: a copy without it would show only the mention, and the question is lost.
// With link the ids are linked first; cards that the links would push past MaxCard
// keep their ids as text, so a cut never ends inside a link (#723).
func fitCard(cards []card, link func(string) string) ([]any, error) {
	if link != nil {
		if out, total := cleanCards(cards, link); total <= MaxCard {
			return out, nil
		}
	}
	for range 64 {
		out, total := cleanCards(cards, nil)
		if total <= MaxCard {
			return out, nil
		}
		if len(cards) == 2 {
			cards = cards[:1]
			continue
		}
		s := longestText(&cards[0])
		n := utf8.RuneCountInString(*s)
		keep := n - (total - MaxCard) - utf8.RuneCountInString(cutMark)
		if keep < 0 || n <= utf8.RuneCountInString(cutMark) {
			// the longest text is a stub: what is too long is the many short ones
			return nil, errors.New("the card is too long")
		}
		*s = string([]rune(*s)[:keep]) + cutMark
	}
	return nil, errors.New("the card is too long")
}

// longestText is the longest of a card's texts a person reads at length: its
// title, its fallback, its text and its fields' values (the field titles are the server's own).
func longestText(c *card) *string {
	best := &c.Title
	for _, s := range []*string{&c.Fallback, &c.Text} {
		if utf8.RuneCountInString(*s) > utf8.RuneCountInString(*best) {
			best = s
		}
	}
	for i := range c.Fields {
		if s := &c.Fields[i].Value; utf8.RuneCountInString(*s) > utf8.RuneCountInString(*best) {
			best = s
		}
	}
	return best
}

// cleanCards are the cards as the copy's attachments, each text neutralised as a
// post's is (no mention, no sender mark), and how many characters they hold.
// link, when set, links the post ids of the texts a person reads as markdown:
// the card's text and its fields' values, after the guard, as linkIDs does for a
// post's text (#723). Never linked: the title, which questionLine copies into the
// post's text cut to maxQuestionLine, where a cut could end inside a link; the
// fallback, shown plain in notifications; and the field titles, the server's own.
func cleanCards(cards []card, link func(string) string) ([]any, int) {
	total := 0
	clean := func(s string, linked bool) string {
		s = linkguard.Guard(s) // RT-6.15 step 4 (#627): a card's link is checked like a post's
		if linked && link != nil {
			s = link(s)
		}
		total += utf8.RuneCountInString(s)
		return DefuseMentions(unmark(s))
	}
	out := make([]any, 0, len(cards))
	for _, c := range cards {
		fields := make([]any, 0, len(c.Fields))
		for _, f := range c.Fields {
			fields = append(fields, map[string]any{"title": clean(f.Title, false), "value": clean(f.Value, true), "short": f.Short})
		}
		a := map[string]any{"color": c.Color, "fallback": clean(c.Fallback, false), "fields": fields}
		if c.Title != "" {
			a["title"] = clean(c.Title, false)
		}
		if c.Text != "" {
			a["text"] = clean(c.Text, true)
		}
		out = append(out, a)
	}
	return out, total
}

// maxTitleCard bounds the question the stand-in card carries.
const maxTitleCard = 2000

// TitleCard is the stand-in for an ask's card the bridge cannot take (#621): one amber
// card with only the question, its title or else its fallback, neutralised as a
// post's text is, so the copy never shows the mention alone; nil when the raw text
// names neither.
func TitleCard(raw string) []any {
	var cards []struct {
		Title    any `json:"title"`
		Fallback any `json:"fallback"`
	}
	if !utf8.ValidString(raw) || json.Unmarshal([]byte(raw), &cards) != nil {
		return nil
	}
	for _, c := range cards {
		for _, v := range []any{c.Title, c.Fallback} {
			if s, ok := v.(string); ok && strings.TrimSpace(s) != "" {
				if r := []rune(s); len(r) > maxTitleCard {
					s = string(r[:maxTitleCard]) + cutMark
				}
				s = DefuseMentions(unmark(linkguard.Guard(s)))
				return []any{map[string]any{"color": "#e8a317", "fallback": s, "title": s}}
			}
		}
		break // the first card is the ask's own
	}
	return nil
}
