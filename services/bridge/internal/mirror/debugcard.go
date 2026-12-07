package mirror

import (
	"bytes"
	"encoding/json"
	"errors"
	"unicode/utf8"

	"github.com/dembaca/choirbus/services/bridge/internal/linkguard"
	"github.com/dembaca/choirbus/services/bridge/internal/message"
)

// debugCard is the prop, after the props prefix, that carries the MCP server's grey
// debug card on a post that is no ask (RT-6.31 step 5, #608): an ask's rides in its
// ask_card after the ask's own.
const debugCard = "debug_card"

// MaxDebugCard bounds the debug card's text: the MCP server cuts it at 4,000
// characters, the rest is room for its escapes.
const MaxDebugCard = 4500

// DebugCard reads the debug card of a post that is no ask from its JSON text: one
// card, grey, titled `debug` with the fallback `MCP debug`, a text of at most
// MaxDebugCard characters and no fields; no other key. Its text is neutralised as a
// post's is (no mention, no sender mark, links checked). The result is the copy's
// attachments.
func DebugCard(raw string) ([]any, error) {
	if !utf8.ValidString(raw) {
		return nil, errors.New("the debug card is not valid UTF-8")
	}
	dec := json.NewDecoder(bytes.NewReader([]byte(raw)))
	dec.DisallowUnknownFields()
	var c card
	if err := dec.Decode(&c); err != nil {
		return nil, errors.New("the debug card is not one card")
	}
	if dec.More() {
		return nil, errors.New("the debug card has text after it")
	}
	switch {
	case c.Color != "#8b8b8b" || c.Title != "debug" || c.Fallback != "MCP debug":
		return nil, errors.New("the card is not a debug card")
	case len(c.Fields) > 0:
		return nil, errors.New("a debug card has no fields")
	case utf8.RuneCountInString(c.Text) > MaxDebugCard:
		return nil, errors.New("the debug card is too long")
	}
	text := DefuseMentions(unmark(linkguard.Guard(c.Text)))
	return []any{map[string]any{"color": c.Color, "title": c.Title, "fallback": c.Fallback,
		"text": text, "fields": []any{}}}, nil
}

// withDebugCard is the copy's attachments with the debug card of a post that is no
// ask (#608): cards as they are when the post has its own (an ask's carries its debug
// card) or carries none; a card DebugCard refuses is left out, logged.
func (m *Mirror) withDebugCard(cards []any, natsID string, msg message.Msg) []any {
	raw, ok := msg.Props[m.Prefix+debugCard].(string)
	if !ok || cards != nil || msg.Kind != message.Post {
		return cards
	}
	got, err := DebugCard(raw)
	if err != nil {
		m.Log.Info("bridge: a post's debug card is left out", "home", m.Home, "post", natsID, "error", err)
		return nil
	}
	return got
}
