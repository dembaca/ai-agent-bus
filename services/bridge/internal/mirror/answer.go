package mirror

// A person's answer from the operator console (#285, RT-6.42 step 14): the
// console publishes it on <bus>.ans.<home>.<anchor token> under the person's
// own credential, and the asking agent reads it there. The bridge copies every
// one into the ask's Mattermost thread as a note of its own bot, so a person
// sees each answer given in their name (RISK-12: a console server taken over
// could answer as anyone logged in to it). The note names the person the
// subject's anchor is bound to, the choice and the stream's time; nothing else
// of the body, whose `name` is never trusted.

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"regexp"
	"strconv"
	"sync"
	"time"
	"unicode/utf8"

	"github.com/dembaca/choirbus/services/bridge/internal/presence"
)

// MaxAnswer is a console answer's largest body, the person's payload limit
// (the login service's callout.MaxAnswer).
const MaxAnswer = 1024

// ConsoleAnswer is what the note takes from a console answer's body.
type ConsoleAnswer struct {
	Ask    uint64 // the ask's stream sequence: n1:<home>:<ask>
	Choice string // go, no, A, B, C or D
}

// Answer is the last answer of one person to one ask the bridge saw, from the
// console or as a reaction in the chat: Post is the ask's Mattermost post when
// it was known (a stream reset gives the number another post), "" when not.
type Answer struct {
	Post   string `json:"post"`
	Choice string `json:"choice"`
}

// Answers keeps the last Answer per ask and person in the bridge's bucket.
type Answers interface {
	Answer(ctx context.Context, home string, ask uint64, token string) (Answer, bool, error)
	SetAnswer(ctx context.Context, home string, ask uint64, token string, a Answer) error
}

// Owners is the login service's account records (inbound.Accounts): the
// Mattermost user id an anchor is bound to, "" for none, more than one, or
// before the records are read, which CaughtUp tells apart.
type Owners interface {
	Owner(anchor string) string
	CaughtUp() bool
}

// Usernames reads an account's username: "" for one Mattermost does not show
// (gone), an error for a failed read (mm.Client.Username).
type Usernames interface {
	Username(ctx context.Context, userID string) (string, error)
}

var (
	answerKeys    = map[string]bool{"v": true, "kind": true, "ask": true, "choice": true, "card": true, "name": true}
	answerChoices = map[string]bool{"go": true, "no": true, "A": true, "B": true, "C": true, "D": true}
	askSeqRE      = regexp.MustCompile(`^[1-9][0-9]{0,17}$`)
	cardRE        = regexp.MustCompile(`^[0-9a-f]{64}$`)
	// anchorRE is an owner's anchor as the login service makes it (callout's ownerRE).
	anchorRE = regexp.MustCompile(`^[a-z0-9][a-z0-9._-]{0,63}$`)
)

// DecodeAnswer reads a console answer's body as strictly as the MCP server
// (natsbus.decode_console_answer): format v1, at most MaxAnswer bytes, exactly
// the six keys, none twice. The reason is fixed text, never the body's.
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
	if !versionOne(fields["v"]) {
		return ConsoleAnswer{}, "unknown version"
	}
	return answerValues(fields)
}

// versionOne says a raw JSON value is the number 1.
func versionOne(raw json.RawMessage) bool {
	var v json.Number
	if len(raw) == 0 || raw[0] == '"' || json.Unmarshal(raw, &v) != nil {
		return false
	}
	f, err := v.Float64()
	return err == nil && f == 1
}

// answerValues checks the answer's fields but its version, each of its type
// and form.
func answerValues(fields map[string]json.RawMessage) (ConsoleAnswer, string) {
	var kind, choice, card, name string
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
	if json.Unmarshal(fields["name"], &name) != nil || !displayLine(name, 64) {
		return ConsoleAnswer{}, "name is not one line of display text"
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

// displayLine is one line of 1 to limit characters without a control or
// direction character (natsbus._CARD_CONTROL).
func displayLine(s string, limit int) bool {
	if n := utf8.RuneCountInString(s); n == 0 || n > limit {
		return false
	}
	for _, r := range s {
		switch {
		case r <= 0x1f, r >= 0x7f && r <= 0x9f, r == 0xad, r == 0x61c, r == 0x180e,
			r >= 0x200b && r <= 0x200f, r >= 0x2028 && r <= 0x202e, r >= 0x2060 && r <= 0x2069,
			r == 0xfeff, r >= 0xfff9 && r <= 0xfffb, r >= 0xe0000 && r <= 0xe007f:
			return false
		}
	}
	return true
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

// ChatAnswer remembers a bound person's reaction in the chat on the post of
// the stream sequence ask (its Mattermost id post) as their last answer, so a
// console answer after it that changes nothing makes no note, and one that
// changes it makes one (RT-6.42 step 14).
func (m *Mirror) ChatAnswer(ctx context.Context, token string, ask uint64, post, choice string) error {
	if m.Answers == nil || choice == "" || presence.OwnerAnchor(token) == "" {
		return nil
	}
	return m.Answers.SetAnswer(ctx, m.Home, ask, token, Answer{Post: post, Choice: choice})
}

// ConsoleAnswer copies the console answer data of the stream sequence seq,
// published at `at` by the anchor token, into the ask's thread as a note
// (RT-6.42 step 14). A body that is not format v1 makes no note and is logged
// once a minute per reason; the same answer again (the console's resend, or
// after the same reaction in the chat) makes none either. An error is tried
// again by the reader: the account records not read yet among them, since the
// note never guesses a name.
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
	who, err := m.answerer(ctx, presence.OwnerAnchor(token))
	if err != nil {
		return err
	}
	post, thread, err := m.askThread(ctx, a.Ask)
	if err != nil {
		return err
	}
	if last, ok, err := m.Answers.Answer(ctx, m.Home, a.Ask, token); err != nil {
		return err
	} else if ok && last == (Answer{Post: post, Choice: a.Choice}) {
		m.Log.Info("bridge: the same console answer again, no note", "home", m.Home, "seq", seq, "ask", a.Ask)
		return m.save(ctx, seq, Post{})
	}
	if err := m.answerNote(ctx, channelID, seq, a, who, thread, at); err != nil {
		return err
	}
	if err := m.Answers.SetAnswer(ctx, m.Home, a.Ask, token, Answer{Post: post, Choice: a.Choice}); err != nil {
		return err
	}
	return m.save(ctx, seq, Post{})
}

// answerOf decodes a console answer of the anchor token; the reason is why
// it makes no note.
func (m *Mirror) answerOf(token string, data []byte) (ConsoleAnswer, string) {
	a, reason := DecodeAnswer(data)
	switch {
	case reason != "":
		return a, reason
	case !anchorRE.MatchString(presence.OwnerAnchor(token)):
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

// answerNote posts the note with the bridge's bot: in the ask's thread, or,
// when its thread is not known or its root refused (deleted), as a root post
// naming the ask's id.
func (m *Mirror) answerNote(ctx context.Context, channelID func(context.Context) (string, error),
	seq uint64, a ConsoleAnswer, who, thread string, at time.Time) error {
	cid, err := channelID(ctx)
	if err != nil {
		return err
	}
	props := map[string]any{m.Prefix + "nats_id": fmt.Sprintf("n1:%s:%d", m.Home, seq)}
	line := AnswerNote(who, a.Choice, at)
	if thread != "" {
		_, err = m.Sink.Create(ctx, cid, line, thread, props)
		if !refused(err) {
			return err
		}
		m.Log.Warn("bridge: the ask's thread refused the console note, it goes top-level",
			"home", m.Home, "seq", seq, "ask", a.Ask, "mm_root", thread, "error", err)
	}
	_, err = m.Sink.Create(ctx, cid, fmt.Sprintf("n1:%s:%d %s", m.Home, a.Ask, line), "", props)
	return err
}

// AnswerNote is the note's text: who answered, the choice as given, and the
// stream's time of the answer in UTC.
func AnswerNote(who, choice string, at time.Time) string {
	return "answered in the console by " + who + ": " + choice + " at " +
		at.UTC().Format("2006-01-02 15:04:05") + " UTC"
}

// answerer is how the note names the person: @username of the Mattermost
// account the anchor is bound to, defused; the anchor itself when none is
// bound (or more than one, or the account is gone).
func (m *Mirror) answerer(ctx context.Context, anchor string) (string, error) {
	if !m.Owners.CaughtUp() {
		return "", errors.New("bridge: the account records are not read yet")
	}
	if uid := m.Owners.Owner(anchor); uid != "" {
		name, err := m.Usernames.Username(ctx, uid)
		if err != nil {
			return "", err
		}
		if name != "" {
			return DefuseMentions("@" + name), nil
		}
	}
	return "`" + anchor + "`", nil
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
