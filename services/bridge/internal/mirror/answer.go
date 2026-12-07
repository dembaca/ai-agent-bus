package mirror

// A person's answer from the operator console (#285, RT-6.42 step 14): the
// console publishes it on <bus>.ans.<home>.<anchor token> under the person's
// own credential, and the asking agent reads it there. The bridge copies every
// one into the ask's Mattermost thread as a note of its own bot, so a person
// sees each answer given in their name (RISK-12: a console server taken over
// could answer as anyone logged in to it). The note names the person the
// subject's anchor is bound to, with a live mention so they are told, the
// choice and the stream's time; nothing else of the body, whose `name` is
// never trusted.
//
// ConsoleAnswer and ChatAnswer run on the home's reader goroutine alone, one
// message at a time; the lookup bound below relies on that.

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"maps"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"github.com/dembaca/choirbus/services/bridge/internal/presence"
)

const (
	// MaxAnswer is a console answer's largest body, the person's payload
	// limit (the login service's callout.MaxAnswer).
	MaxAnswer = 1024
	// AnswerLookupWait bounds how long one console answer waits for its
	// person's name (the account records read, the username read): after it
	// the note goes out naming the anchor, so the home's mirror never waits
	// behind one answer for longer.
	AnswerLookupWait = time.Minute
	// AnswerNotesPerMinute bounds the notes per person and home: answers
	// beyond it within a minute are kept (fold.<home>) and listed once that
	// minute is over, foldList asks a note, never posted one by one.
	AnswerNotesPerMinute = 5
	// foldList is how many asks one note of a list names; the next note
	// names the next ones.
	foldList = 10
	// foldPeople bounds the people whose counted answers wait in a home.
	foldPeople = 256
	// foldMaxBytes bounds the home's one fold key, far below the NATS payload
	// limit. One bridge writes it: there is no compare-and-set, so two
	// bridges carrying one home (outside the deployment, one replica) would
	// overwrite each other's lists.
	foldMaxBytes = 64 * 1024
	// foldShare is the most of it one person's list holds (some 190 asks of
	// the longest ids, beyond the person's 5 notes of a minute): one person's
	// flood never takes another's room. The asks of all people fill at most
	// foldMaxBytes-foldShare; the last share is room for the counts of the
	// answers beyond that, so a person's list is never dropped for another's.
	foldShare = foldMaxBytes / 8
	// noteSkew is how far before the answer's stream time a note of it is
	// looked for after a crash: the NATS server's and Mattermost's clocks.
	noteSkew = 5 * time.Minute
)

// ConsoleAnswer is what the note takes from a console answer's body.
type ConsoleAnswer struct {
	Ask    uint64 // the ask's stream sequence: n1:<home>:<ask>
	Choice string // go, no, A, B, C or D
}

// Answer is the last answer of one person to one ask the bridge saw, from the
// console or as a reaction in the chat: Post is the ask's Mattermost post when
// it was known (a stream reset gives the number another post), "" when not;
// Choice is "" after the person took their reaction back. Pending is the
// console answer's stream sequence while its note is being posted; Noted says
// a note named this person for this ask already (the later ones mention them
// defused).
type Answer struct {
	Post    string `json:"post"`
	Choice  string `json:"choice"`
	Pending uint64 `json:"pending,omitempty"`
	Noted   bool   `json:"noted,omitempty"`
}

// Fold is one person's console answers counted beyond their notes of a
// minute, listed once Due (unix ms) is past: every ask with its last choice,
// foldList a note. Listed is how many asks the notes posted so far named
// (Asks holds the rest), More the answers counted, not named, beyond the
// person's share or the home's (foldShare), each logged with its ask, Seq the
// last such answer's stream sequence.
type Fold struct {
	Due    int64       `json:"due"`
	Seq    uint64      `json:"seq"`
	Asks   []FoldedAsk `json:"asks"`
	Listed int         `json:"listed,omitempty"`
	More   int         `json:"more,omitempty"`
}

// ErrFoldsTooBig is a write of the fold key refused for its size (the
// store's maximum payload or the stream's message size).
var ErrFoldsTooBig = errors.New("mirror: the counted answers are too big to write")

// FoldedAsk is an ask a counted answer named, with its last choice.
type FoldedAsk struct {
	Ask    uint64 `json:"ask"`
	Choice string `json:"choice"`
}

// Answers keeps the last Answer per ask and person, and a home's Folds by
// anchor token, in the bridge's bucket.
type Answers interface {
	Answer(ctx context.Context, home string, ask uint64, token string) (Answer, bool, error)
	SetAnswer(ctx context.Context, home string, ask uint64, token string, a Answer) error
	Folds(ctx context.Context, home string) (map[string]Fold, error)
	SetFolds(ctx context.Context, home string, f map[string]Fold) error
}

// Owners is the login service's account records (inbound.Accounts): the
// Mattermost user id an anchor is bound to, "" for none, more than one, or
// before the records are read, which CaughtUp tells apart.
type Owners interface {
	Owner(anchor string) string
	CaughtUp() bool
}

// Usernames reads an account's username: "" for one Mattermost does not have
// (deleted or deactivated), an error for a failed read (mm.Client.Username).
type Usernames interface {
	Username(ctx context.Context, userID string) (string, error)
}

// NoteCheck finds a post of a channel, created or changed since sinceMs (ms),
// whose prop key holds value: a note posted before a crash (mm.Client).
type NoteCheck interface {
	PropPosted(ctx context.Context, channelID, key, value string, sinceMs int64) (bool, error)
}

var (
	answerKeys    = map[string]bool{"v": true, "kind": true, "ask": true, "choice": true, "card": true, "name": true}
	answerChoices = map[string]bool{"go": true, "no": true, "A": true, "B": true, "C": true, "D": true}
	askSeqRE      = regexp.MustCompile(`^[1-9][0-9]{0,17}$`)
	cardRE        = regexp.MustCompile(`^[0-9a-f]{64}$`)
	// anchorRE is an owner's anchor as the login service makes it (callout's
	// ownerRE, the MCP server's OWNER_RE).
	anchorRE = regexp.MustCompile(`^[a-z0-9][a-z0-9._-]{0,63}$`)
	// mentionRE is a username a live mention may name.
	mentionRE = regexp.MustCompile(`^[a-z0-9][a-z0-9._-]{0,63}$`)
)

// DecodeAnswer reads a console answer's body and takes every body the MCP
// server's decoder takes (natsbus.decode_console_answer; the shared cases in
// tests/vectors/console-answer.json): format v1 (`v` the integer 1), at most
// MaxAnswer bytes of UTF-8, exactly the six keys, none twice, `ask` an integer
// sequence of at most 18 digits, `choice` one of go, no, A to D, `card` 64
// lower-case hex. `name` is not checked: it is never shown, and a body the
// server refuses only for it makes a note too many, never one too few. The
// reason is fixed text, never the body's.
func DecodeAnswer(data []byte) (ConsoleAnswer, string) {
	if len(data) > MaxAnswer {
		return ConsoleAnswer{}, "answer too big"
	}
	if !utf8.Valid(data) {
		return ConsoleAnswer{}, "body is not UTF-8"
	}
	fields, reason := answerFields(data)
	if reason != "" {
		return ConsoleAnswer{}, reason
	}
	if string(fields["v"]) != "1" {
		return ConsoleAnswer{}, "unknown version"
	}
	var kind, choice, card string
	if json.Unmarshal(fields["kind"], &kind) != nil || kind != "answer" {
		return ConsoleAnswer{}, "unknown kind"
	}
	ask, err := strconv.ParseUint(string(fields["ask"]), 10, 64)
	if !askSeqRE.Match(fields["ask"]) || err != nil {
		return ConsoleAnswer{}, "ask is not a sequence"
	}
	if json.Unmarshal(fields["choice"], &choice) != nil || !answerChoices[choice] {
		return ConsoleAnswer{}, "choice is none of go, no, A to D"
	}
	if json.Unmarshal(fields["card"], &card) != nil || !cardRE.MatchString(card) {
		return ConsoleAnswer{}, "card is not a SHA-256 in hex"
	}
	return ConsoleAnswer{Ask: ask, Choice: choice}, ""
}

// answerFields splits one JSON object into its six keys' raw values, refusing
// an unknown, a duplicate or a missing key and anything after the object.
func answerFields(data []byte) (map[string]json.RawMessage, string) {
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.UseNumber()
	if t, err := dec.Token(); err != nil || t != json.Delim('{') {
		return nil, "not a JSON object"
	}
	fields := map[string]json.RawMessage{}
	for dec.More() {
		t, err := dec.Token()
		key, ok := t.(string)
		if err != nil || !ok {
			return nil, "not a JSON object"
		}
		if !answerKeys[key] {
			return nil, "not exactly the fields of its kind"
		}
		if _, dup := fields[key]; dup {
			return nil, "duplicate key"
		}
		var raw json.RawMessage
		if err := dec.Decode(&raw); err != nil {
			return nil, "not a JSON object"
		}
		fields[key] = raw
	}
	if t, err := dec.Token(); err != nil || t != json.Delim('}') {
		return nil, "not a JSON object"
	}
	if _, err := dec.Token(); !errors.Is(err, io.EOF) {
		return nil, "not a JSON object"
	}
	if len(fields) != len(answerKeys) {
		return nil, "not exactly the fields of its kind"
	}
	return fields, ""
}

// ChoiceOf is the console's choice a chat reaction on an ask stands for (the
// MCP server's symbols: 👍 and ✅ go, 👎 and ❌ no, the keycaps A to D), "" for
// any other emoji.
func ChoiceOf(emoji string) string {
	switch emoji {
	case "+1", "thumbsup", "white_check_mark", "heavy_check_mark", "ballot_box_with_check":
		return "go"
	case "-1", "thumbsdown", "x", "no_entry", "no_entry_sign":
		return "no"
	case "one":
		return "A"
	case "two":
		return "B"
	case "three":
		return "C"
	case "four":
		return "D"
	}
	return ""
}

// ChatAnswer keeps a bound person's reaction in the chat on the post of the
// stream sequence ask (its Mattermost id post) as their last answer, so a
// console answer after it that changes nothing makes no note and one that
// changes it does (RT-6.42 step 14). A removal (added false) of the reaction
// their last answer is clears it, so the console's same answer after it is a
// change again.
func (m *Mirror) ChatAnswer(ctx context.Context, token string, ask uint64, post, choice string, added bool) error {
	if m.Answers == nil || choice == "" || presence.OwnerAnchor(token) == "" {
		return nil
	}
	last, _, err := m.Answers.Answer(ctx, m.Home, ask, token)
	if err != nil {
		return err
	}
	noted := last.Noted && last.Post == post
	if added {
		return m.Answers.SetAnswer(ctx, m.Home, ask, token, Answer{Post: post, Choice: choice, Noted: noted})
	}
	if last.Post != post || last.Choice != choice {
		return nil
	}
	return m.Answers.SetAnswer(ctx, m.Home, ask, token, Answer{Post: post, Noted: noted})
}

// ConsoleAnswer copies the console answer data of the stream sequence seq,
// published at `at` by the anchor token, into the ask's thread as a note
// (RT-6.42 step 14). A body the MCP server would not take makes no note and is
// logged once a minute per reason; the same answer again (the console's
// resend, or after the same reaction in the chat) makes none either, and
// beyond AnswerNotesPerMinute a person's answers are counted, not noted one by
// one. An error is tried again by the reader; a name not looked up within
// AnswerLookupWait is shown as the anchor.
func (m *Mirror) ConsoleAnswer(ctx context.Context, channelID func(context.Context) (string, error),
	token string, seq uint64, at time.Time, data []byte) error {
	if seen, done, err := m.Store.Post(ctx, m.Home, seq); err != nil {
		return err
	} else if done {
		return m.save(ctx, seq, seen)
	}
	a, reason := m.answerOf(token, data)
	if reason != "" {
		m.answerDrops.warn(m, reason)
		return m.save(ctx, seq, Post{})
	}
	who, err := m.answerer(ctx, seq, presence.OwnerAnchor(token))
	if err != nil {
		return err
	}
	post, thread, err := m.askThread(ctx, a.Ask)
	if err != nil {
		return err
	}
	last, _, err := m.Answers.Answer(ctx, m.Home, a.Ask, token)
	if err != nil {
		return err
	}
	now := Answer{Post: post, Choice: a.Choice, Noted: last.Noted && last.Post == post}
	if now.Noted, err = m.noteAnswer(ctx, channelID, token, seq, a, last, now, who, thread, at); err != nil {
		return err
	}
	if err := m.Answers.SetAnswer(ctx, m.Home, a.Ask, token, now); err != nil {
		return err
	}
	return m.save(ctx, seq, Post{})
}

// noteAnswer posts the note the answer needs, if any, and says whether a note
// named the person for this ask by now.
func (m *Mirror) noteAnswer(ctx context.Context, channelID func(context.Context) (string, error),
	token string, seq uint64, a ConsoleAnswer, last, now Answer, who, thread string, at time.Time) (bool, error) {
	note, posted, err := m.needsNote(ctx, channelID, seq, a.Ask, last, now, at)
	if err != nil || !note {
		// a note of this very message found posted named the person
		return now.Noted || posted, err
	}
	if now.Noted && !strings.HasPrefix(who, "@\u200b") {
		// the person was told with the first note on this ask
		who = DefuseMentions(who)
	}
	noted, err := m.limitedNote(ctx, channelID, token, seq, a, now, who, thread, at)
	return now.Noted || noted, err
}

// answerOf decodes a console answer of the anchor token; the reason is why
// it makes no note.
func (m *Mirror) answerOf(token string, data []byte) (ConsoleAnswer, string) {
	a, reason := DecodeAnswer(data)
	switch {
	case reason != "":
		return a, reason
	case token == "-" || strings.Contains(token, ".") || !anchorRE.MatchString(presence.OwnerAnchor(token)):
		return a, "no anchor"
	case m.Owners == nil || m.Usernames == nil || m.Answers == nil:
		return a, "the bridge reads no account records"
	}
	return a, ""
}

// askThread is the Mattermost post of the ask's stream sequence and the root
// of its thread; "" for both when the ask's copy is unknown (no entry, one
// without a post, or a reaction's, which names a post but no ask).
func (m *Mirror) askThread(ctx context.Context, ask uint64) (string, string, error) {
	p, ok, err := m.Store.Post(ctx, m.Home, ask)
	if err != nil || !ok || p.ID == "" || p.Reaction {
		return "", "", err
	}
	if p.RootID != "" {
		return p.ID, p.RootID, nil
	}
	return p.ID, p.ID, nil
}

// needsNote says whether the answer gets a note: not when it repeats the
// person's last answer, unless that one's note is still pending; and when a note of this very message was being posted
// (a crash after it, or a failed post, before the key was written), only when
// Mattermost holds none with its nats_id, which `posted` then says.
func (m *Mirror) needsNote(ctx context.Context, channelID func(context.Context) (string, error),
	seq, ask uint64, last, now Answer, at time.Time) (note, posted bool, err error) {
	if last.Pending == seq {
		if m.Notes == nil {
			return true, false, nil
		}
		cid, err := channelID(ctx)
		if err != nil {
			return false, false, err
		}
		posted, err := m.Notes.PropPosted(ctx, cid, m.Prefix+"nats_id", m.natsID(seq), at.Add(-noteSkew).UnixMilli())
		if posted {
			m.Log.Info("bridge: the console note was posted before a restart", "home", m.Home, "seq", seq)
		}
		return !posted && err == nil, posted, err
	}
	if last.Pending != 0 {
		// the note of another answer never went out (Mattermost refused it, and
		// the reader moved past it): this one is not a repeat
		return true, false, nil
	}
	if last.Post == now.Post && last.Choice == now.Choice {
		m.Log.Info("bridge: the same console answer again, no note", "home", m.Home, "seq", seq, "ask", ask)
		return false, false, nil
	}
	return true, false, nil
}

// limitedNote posts the note within the person's bound, true when it did:
// the key marks it pending first, so a crash after the post is found again
// (needsNote). Beyond the bound the answer is kept for the minute's list.
func (m *Mirror) limitedNote(ctx context.Context, channelID func(context.Context) (string, error),
	token string, seq uint64, a ConsoleAnswer, now Answer, who, thread string, at time.Time) (bool, error) {
	ok, last, end := m.noteLimit.take(token, m.now())
	if !ok {
		m.Log.Info("bridge: a console answer counted, not noted: the person's notes of this minute are out",
			"home", m.Home, "seq", seq, "ask", a.Ask)
		return false, m.fold(ctx, token, seq, a, end)
	}
	pending := now
	pending.Pending = seq
	err := m.Answers.SetAnswer(ctx, m.Home, a.Ask, token, pending)
	if err == nil {
		line := AnswerNote(who, a.Choice, m.choiceText(ctx, a), at)
		if last {
			line += fmt.Sprintf(" (%d notes this minute: further answers by the same person within it are "+
				"listed, each ask by name, when the minute is over)", AnswerNotesPerMinute)
		}
		err = m.answerNote(ctx, channelID, seq, a, line, thread)
	}
	if err != nil {
		m.noteLimit.giveBack(token)
	}
	return err == nil, err
}

// loadFolds reads the home's waiting counted answers once (after a restart,
// those of the bridge before it).
func (m *Mirror) loadFolds(ctx context.Context) error {
	if m.foldsRead {
		return nil
	}
	f, err := m.Answers.Folds(ctx, m.Home)
	if err != nil {
		return err
	}
	m.folds, m.foldsRead = f, true
	return nil
}

// fold keeps a counted answer for the person's list, due when their minute
// ends; written before the answer's position moves. A new ask is named in the
// list while the person's list stays within foldShare and all lists within
// foldMaxBytes-foldShare; beyond either it is counted in the person's own More
// and logged with its id. No answer drops another person's list.
func (m *Mirror) fold(ctx context.Context, token string, seq uint64, a ConsoleAnswer, due time.Time) error {
	if err := m.loadFolds(ctx); err != nil {
		return err
	}
	f, ok := m.folds[token]
	if !ok && len(m.folds) >= foldPeople {
		m.Log.Error("bridge: too many people's counted console answers wait, this one is not listed",
			"home", m.Home, "seq", seq, "ask", m.natsID(a.Ask), "choice", a.Choice)
		return nil
	}
	if !ok {
		f.Due = due.UnixMilli()
	}
	next := maps.Clone(m.folds)
	if next == nil {
		next = map[string]Fold{}
	}
	in, added := foldIn(f, seq, a)
	next[token] = in
	if why := foldFull(next, token); added && why != "" {
		m.Log.Error("bridge: a counted console answer not named in the list, only counted",
			"home", m.Home, "seq", seq, "ask", m.natsID(a.Ask), "choice", a.Choice, "reason", why)
		next[token] = counted(f, seq)
	}
	if foldBytes(next) > foldMaxBytes {
		m.Log.Error("bridge: the home's counted console answers are full, this one is not listed",
			"home", m.Home, "seq", seq, "ask", m.natsID(a.Ask), "choice", a.Choice)
		return nil
	}
	return m.writeFolds(ctx, next, token, f, seq, a)
}

// foldIn is the person's list with the answer: its ask's choice replaced, or
// the ask added (true).
func foldIn(f Fold, seq uint64, a ConsoleAnswer) (Fold, bool) {
	f.Seq = seq
	f.Asks = slices.Clone(f.Asks)
	if i := slices.IndexFunc(f.Asks, func(x FoldedAsk) bool { return x.Ask == a.Ask }); i >= 0 {
		f.Asks[i].Choice = a.Choice
		return f, false
	}
	f.Asks = append(f.Asks, FoldedAsk{Ask: a.Ask, Choice: a.Choice})
	return f, true
}

// counted is the person's list with the answer counted, not named.
func counted(f Fold, seq uint64) Fold {
	f.Seq, f.More = seq, f.More+1
	return f
}

// foldFull says why the lists name no further ask of the person: their
// share is full, or the home's room for asks; "" when neither is.
func foldFull(folds map[string]Fold, token string) string {
	switch {
	case foldBytes(map[string]Fold{token: folds[token]}) > foldShare:
		return "the person's share of the lists is full"
	case foldBytes(folds) > foldMaxBytes-foldShare:
		return "the home's lists are full"
	}
	return ""
}

// writeFolds writes the home's lists. A write refused for its size drops no
// list: the answer is counted instead of named and written once more, then it
// goes unlisted, logged, so the home goes on. Any other failure is the
// reader's to retry.
func (m *Mirror) writeFolds(ctx context.Context, next map[string]Fold, token string, f Fold, seq uint64,
	a ConsoleAnswer) error {
	err := m.Answers.SetFolds(ctx, m.Home, next)
	if errors.Is(err, ErrFoldsTooBig) {
		m.Log.Error("bridge: the counted console answers refused for their size, this one only counted",
			"home", m.Home, "seq", seq, "ask", m.natsID(a.Ask), "choice", a.Choice, "error", err)
		next[token] = counted(f, seq)
		if err = m.Answers.SetFolds(ctx, m.Home, next); errors.Is(err, ErrFoldsTooBig) {
			m.Log.Error("bridge: the counted console answers not written, this one is not listed",
				"home", m.Home, "seq", seq, "ask", m.natsID(a.Ask), "error", err)
			return nil
		}
	}
	if err != nil {
		return err
	}
	m.folds = next
	return nil
}

// foldBytes is the size of the lists as the fold key holds them.
func foldBytes(folds map[string]Fold) int {
	raw, err := json.Marshal(folds)
	if err != nil {
		return foldMaxBytes + 1
	}
	return len(raw)
}

// FlushFolded lists each person's counted answers whose minute is over in
// root notes of the home (RT-6.42 step 14), not waiting for their next
// answer; the reader calls it between messages. A note Mattermost refuses
// for good is dropped, logged; any other failure is tried at the next call.
func (m *Mirror) FlushFolded(ctx context.Context, channelID func(context.Context) (string, error)) error {
	if m.Answers == nil || m.Owners == nil || m.Usernames == nil {
		return nil
	}
	if err := m.loadFolds(ctx); err != nil {
		return err
	}
	now := m.now().UnixMilli()
	for _, token := range slices.Sorted(maps.Keys(m.folds)) {
		if f := m.folds[token]; f.Due <= now {
			if err := m.listFold(ctx, channelID, token, f); err != nil {
				return err
			}
		}
	}
	return nil
}

// listFold posts one person's list, foldList asks a note, until every ask is
// named. After each note the rest is kept and written, so a failed note is
// tried again at the next call and none before it is posted twice.
func (m *Mirror) listFold(ctx context.Context, channelID func(context.Context) (string, error),
	token string, f Fold) error {
	anchor := presence.OwnerAnchor(token)
	who, err := m.lookupName(ctx, anchor)
	if err != nil {
		m.Log.Error("bridge: the counted console answers' person not looked up, the note names the anchor",
			"home", m.Home, "error", err)
		who = "`" + anchor + "`"
	}
	for {
		n := min(foldList, len(f.Asks))
		if err := m.foldNote(ctx, channelID, who, f, n); err != nil {
			return err
		}
		rest := f
		rest.Asks, rest.Listed = slices.Clone(f.Asks[n:]), f.Listed+n
		next := maps.Clone(m.folds)
		if len(rest.Asks) == 0 {
			delete(next, token)
		} else {
			next[token] = rest
		}
		// listed: gone from memory even if the write fails (a restart may list
		// it once more, the safe side)
		m.folds = next
		if err := m.Answers.SetFolds(ctx, m.Home, next); err != nil || len(rest.Asks) == 0 {
			return err
		}
		f = rest
	}
}

// foldNote posts one note of a person's list, naming its next n asks.
func (m *Mirror) foldNote(ctx context.Context, channelID func(context.Context) (string, error),
	who string, f Fold, n int) error {
	cid, err := channelID(ctx)
	if err != nil {
		return err
	}
	_, err = m.Sink.Create(ctx, cid, FoldNote(m.Home, who, f, n), "",
		map[string]any{m.Prefix + "nats_id": m.natsID(f.Seq)})
	if refused(err) {
		m.Log.Error("bridge: a note of counted console answers refused, its asks not listed", "home", m.Home,
			"who", who, "asks", strings.Join(foldAsks(m.Home, f.Asks[:n]), ", "), "error", err)
		return nil
	}
	return err
}

// FoldNote is the text of a note of a person's list: its next n asks, each
// with its last choice, which note of how many when the list takes more than
// one, and in the last one the answers counted beyond what the bridge keeps.
func FoldNote(home, who string, f Fold, n int) string {
	asks := foldAsks(home, f.Asks[:n])
	part := ""
	if notes := (f.Listed + len(f.Asks) + foldList - 1) / foldList; notes > 1 {
		part = fmt.Sprintf(" (note %d of %d)", f.Listed/foldList+1, notes)
	}
	s := fmt.Sprintf("more console answers by %s within a minute than %d notes, the rest counted%s: %s",
		who, AnswerNotesPerMinute, part, strings.Join(asks, ", "))
	if n == len(f.Asks) && f.More > 0 {
		s += fmt.Sprintf(", and %d more answers, not named: more than the bridge keeps, "+
			"its error log names each ask", f.More)
	}
	return s
}

// foldAsks names each ask with its choice: n1:<home>:<ask> <choice>.
func foldAsks(home string, asks []FoldedAsk) []string {
	out := make([]string, 0, len(asks))
	for _, a := range asks {
		out = append(out, fmt.Sprintf("n1:%s:%d %s", home, a.Ask, a.Choice))
	}
	return out
}

// answerNote posts the note with the bridge's bot: in the ask's thread, or,
// when its thread is not known or its root refused (deleted), as a root post
// naming the ask's id.
func (m *Mirror) answerNote(ctx context.Context, channelID func(context.Context) (string, error),
	seq uint64, a ConsoleAnswer, line, thread string) error {
	cid, err := channelID(ctx)
	if err != nil {
		return err
	}
	props := map[string]any{m.Prefix + "nats_id": m.natsID(seq)}
	if thread != "" {
		_, err = m.Sink.Create(ctx, cid, line, thread, props)
		if !refused(err) {
			return err
		}
		m.Log.Warn("bridge: the ask's thread refused the console note, it goes top-level",
			"home", m.Home, "seq", seq, "ask", a.Ask, "mm_root", thread, "error", err)
	}
	_, err = m.Sink.Create(ctx, cid, m.natsID(a.Ask)+" "+line, "", props)
	return err
}

func (m *Mirror) natsID(seq uint64) string { return fmt.Sprintf("n1:%s:%d", m.Home, seq) }

// AnswerNote is the note's text: who answered, the chosen answer's own text with
// the wire choice after it in brackets where the text is known (#654, ChoiceText;
// neutralised when the ask's copy kept it, askAnswers), else the choice as given, and
// the stream's time of the answer in UTC.
func AnswerNote(who, choice, text string, at time.Time) string {
	chosen := choice
	if text != "" {
		chosen = `"` + text + `" (` + choice + ")" // quoted: the agent's text, not the bridge's word
	}
	return "answered in the console by " + who + ": " + chosen + " at " +
		at.UTC().Format("2006-01-02 15:04:05") + " UTC"
}

// ChoiceText is the text of the answer a console choice stands for (#654, RT-6.11):
// for an ask with two answers go and no stand for the first and the second, for one
// with three or four A to D stand for them in order; "" where the ask's answers are
// not known or the choice names none of them.
func ChoiceText(choice string, answers []string) string {
	var i int
	switch {
	case len(answers) == 2 && (choice == "go" || choice == "no"):
		i = map[string]int{"go": 0, "no": 1}[choice]
	case len(answers) >= 3 && len(choice) == 1 && choice[0] >= 'A' && int(choice[0]-'A') < len(answers):
		i = int(choice[0] - 'A')
	default:
		return ""
	}
	return answers[i]
}

// choiceText is ChoiceText for the ask a console answer names, from the ask's Store
// entry; "" when the entry or its answers are not there (an ask mirrored before #654).
func (m *Mirror) choiceText(ctx context.Context, a ConsoleAnswer) string {
	p, ok, err := m.Store.Post(ctx, m.Home, a.Ask)
	if err != nil || !ok {
		return ""
	}
	return ChoiceText(a.Choice, p.Answers)
}

// answerer is how the note names the person (lookupName). A lookup that keeps
// failing (the account records not read, Mattermost refusing or down) is tried
// again for AnswerLookupWait from its first failure; then the note names the
// anchor, logged, so the home goes on.
func (m *Mirror) answerer(ctx context.Context, seq uint64, anchor string) (string, error) {
	who, err := m.lookupName(ctx, anchor)
	if err == nil {
		m.lookup = lookupState{}
		return who, nil
	}
	if m.lookup.seq != seq {
		m.lookup = lookupState{seq: seq, since: m.now()}
	}
	if m.now().Sub(m.lookup.since) < AnswerLookupWait {
		return "", err
	}
	m.Log.Error("bridge: the console answer's person not looked up in time, the note names the anchor",
		"home", m.Home, "seq", seq, "wait", AnswerLookupWait.String(), "error", err)
	m.lookup = lookupState{}
	return "`" + anchor + "`", nil
}

// lookupName is @username of the Mattermost account the anchor is bound to, a
// live mention so the person is told; the anchor itself when none is bound
// (or more than one, or the account is gone).
func (m *Mirror) lookupName(ctx context.Context, anchor string) (string, error) {
	if !m.Owners.CaughtUp() {
		return "", errors.New("bridge: the account records are not read yet")
	}
	uid := m.Owners.Owner(anchor)
	if uid == "" {
		return "`" + anchor + "`", nil
	}
	name, err := m.Usernames.Username(ctx, uid)
	switch {
	case err != nil:
		return "", err
	case name == "":
		return "`" + anchor + "`", nil
	case !mentionRE.MatchString(name):
		return DefuseMentions("@" + name), nil
	}
	return "@" + name, nil
}

func (m *Mirror) now() time.Time {
	if m.clock != nil {
		return m.clock()
	}
	return time.Now()
}

// lookupState is the first failed lookup of the message being read.
type lookupState struct {
	seq   uint64
	since time.Time
}

// noteLimit counts each person's notes in their current minute.
type noteLimit struct {
	mu sync.Mutex
	by map[string]*noteWindow
}

type noteWindow struct {
	start time.Time
	used  int
}

// take spends one of the person's notes of the minute: false when they are
// out (the answer is kept for the list); whether this is the minute's last
// note; and when the minute ends.
func (l *noteLimit) take(token string, now time.Time) (bool, bool, time.Time) {
	l.mu.Lock()
	defer l.mu.Unlock()
	w := l.by[token]
	if w == nil {
		if l.by == nil || len(l.by) >= 1024 {
			l.by = map[string]*noteWindow{}
		}
		w = &noteWindow{start: now}
		l.by[token] = w
	}
	if now.Sub(w.start) >= time.Minute {
		w.start, w.used = now, 0
	}
	end := w.start.Add(time.Minute)
	if w.used >= AnswerNotesPerMinute {
		return false, false, end
	}
	w.used++
	return true, w.used == AnswerNotesPerMinute, end
}

// giveBack undoes a take whose note failed, so its retry counts once.
func (l *noteLimit) giveBack(token string) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if w := l.by[token]; w != nil {
		w.used--
	}
}

// answerDropLog logs a dropped console answer once a minute per reason.
type answerDropLog struct {
	mu sync.Mutex
	at map[string]time.Time
}

func (d *answerDropLog) warn(m *Mirror, reason string) {
	d.mu.Lock()
	now := time.Now()
	if last, ok := d.at[reason]; ok && now.Sub(last) < time.Minute {
		d.mu.Unlock()
		return
	}
	if d.at == nil || len(d.at) > 64 {
		d.at = map[string]time.Time{}
	}
	d.at[reason] = now
	d.mu.Unlock()
	m.Log.Warn("bridge: a console answer dropped, no note", "home", m.Home, "reason", reason)
}
