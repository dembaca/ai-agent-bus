package homes

// A home's agent settings (ADR-029): the ask mode, the mandate and the debug
// categories its owner set in the console (or an administrator on `authd
// dir`), as the login service writes them into the home's record. The bridge
// signs its mode, mandate and debug records from them.

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"slices"
	"time"
	"unicode"
	"unicode/utf8"
)

// Agents are the record's `agents`; a nil field is a setting that is not set.
type Agents struct {
	AskMode *AskMode `json:"ask_mode,omitempty"`
	Mandate *Mandate `json:"mandate,omitempty"`
	Debug   *Debug   `json:"debug,omitempty"`
}

// Setter is who set a setting: By the person's username, ByAnchor the anchor
// of their identity record (the bus's `hu:<anchor>`), At the act's time in
// Unix milliseconds.
type Setter struct {
	By       string `json:"by"`
	ByAnchor string `json:"by_anchor"`
	At       int64  `json:"at"`
}

// AskMode is "direct" or "coordinator".
type AskMode struct {
	Mode string `json:"mode"`
	Setter
}

// Mandate names the home whose 👑 holds it; Until is "" or YYYY-MM-DD, Note
// at most 200 characters.
type Mandate struct {
	Home  string `json:"home"`
	Until string `json:"until"`
	Note  string `json:"note"`
	Setter
}

// Debug names the categories in their canonical order and when the setting
// ends, in Unix milliseconds.
type Debug struct {
	Categories []string `json:"categories"`
	UntilMs    int64    `json:"until_ms"`
	Setter
}

// DebugCategories are the debug categories in their canonical order, as
// core.DebugCategories and the login service's directory.DebugCategories.
var DebugCategories = []string{"wake", "identity", "sig", "asks", "calls", "props", "crown"}

var (
	// a username as the hosts read a record's set_by (attest._HANDLE)
	byRE = regexp.MustCompile(`^[A-Za-z0-9._-]{1,64}$`)
	// an anchor as the hosts read it (attest._ANCHOR, presence attestAnchorRE)
	anchorRE = regexp.MustCompile(`^[a-z0-9][a-z0-9._-]{0,63}$`)
)

// maxNote is the longest mandate note, in characters.
const maxNote = 200

// decodeAgents reads a record's `agents` strictly: only the known keys, each
// setting with its setter, and values the hosts read.
func decodeAgents(raw json.RawMessage) (*Agents, error) {
	if string(raw) == "null" {
		return nil, nil
	}
	var a Agents
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&a); err != nil {
		return nil, fmt.Errorf("agents: %w", err)
	}
	if err := a.check(); err != nil {
		return nil, fmt.Errorf("agents: %w", err)
	}
	if a.AskMode == nil && a.Mandate == nil && a.Debug == nil {
		return nil, nil
	}
	return &a, nil
}

func (a Agents) check() error {
	if m := a.AskMode; m != nil {
		if m.Mode != "direct" && m.Mode != "coordinator" {
			return fmt.Errorf("unknown ask mode %q", m.Mode)
		}
		if err := m.Setter.check(); err != nil {
			return fmt.Errorf("ask mode: %w", err)
		}
	}
	if m := a.Mandate; m != nil {
		if err := m.check(); err != nil {
			return fmt.Errorf("mandate: %w", err)
		}
	}
	if d := a.Debug; d != nil {
		if err := d.check(); err != nil {
			return fmt.Errorf("debug: %w", err)
		}
	}
	return nil
}

func (s Setter) check() error {
	switch {
	case !byRE.MatchString(s.By):
		return errors.New("by is no username")
	case !anchorRE.MatchString(s.ByAnchor):
		return errors.New("by_anchor is no anchor")
	case s.At <= 0:
		return errors.New("at is not after 1970")
	}
	return nil
}

func (m Mandate) check() error {
	switch {
	case !channelRE.MatchString(m.Home):
		return errors.New("home is no home's name")
	case m.Until != "" && !validDay(m.Until):
		return errors.New("until is no day")
	case utf8.RuneCountInString(m.Note) > maxNote || !utf8.ValidString(m.Note) ||
		slices.ContainsFunc([]rune(m.Note), unicode.IsControl):
		return errors.New("the note is longer than 200 characters or holds a control character")
	}
	return m.Setter.check()
}

func (d Debug) check() error {
	if len(d.Categories) == 0 {
		return errors.New("no category")
	}
	// canonical order, each once, known only
	next := 0
	for _, c := range d.Categories {
		i := slices.Index(DebugCategories, c)
		if i < next {
			return fmt.Errorf("the category %q is unknown, repeated or out of order", c)
		}
		next = i + 1
	}
	if d.UntilMs <= 0 {
		return errors.New("until_ms is not after 1970")
	}
	return d.Setter.check()
}

func validDay(s string) bool {
	t, err := time.Parse("2006-01-02", s)
	return err == nil && t.Format("2006-01-02") == s
}
