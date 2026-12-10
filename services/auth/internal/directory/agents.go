package directory

import (
	"slices"
	"time"
	"unicode"
	"unicode/utf8"
)

// The agent settings of a home (ADR-029): the ask mode, the mandate and the
// debug categories a home's owner sets in the console, or an administrator
// on `authd dir`. They are kept in the channel's record, with who set each
// and when, and published in the per-home record (homes.Record) from which
// the bridge signs its records.

// AskModes are the values an ask mode takes; "" in Agents means none set.
var AskModes = []string{"direct", "coordinator"}

// DebugCategories are the debug categories in their canonical (wire) order.
// A copy of core.DebugCategories in
// services/bridge/internal/registrar/core/debug.go: the same set in the same
// order. "full" is a command word for all of them, never a category.
var DebugCategories = []string{"wake", "identity", "sig", "asks", "calls", "props", "crown"}

// Limits of the settings.
const (
	MaxNote      = 200 // runes of a mandate's note
	DebugDefault = time.Hour
	DebugMax     = 24 * time.Hour
	DebugMin     = time.Minute
	// MandateMaxDays is how far ahead a mandate's until may lie; the hosts
	// end a mandate after 30 days whatever it says (RT-6.26 step 3).
	MandateMaxDays = 30
)

// Setter says who set one setting and when. By is the person's username
// (the token's `preferred_username`), ByAnchor the anchor of the person's
// identity record (Identity.Anchor): the value the login service attests as a
// trusted human of a session (RT-6.41) and the bridge carries as `hu:<anchor>`.
type Setter struct {
	By       string    `json:"by"`
	ByAnchor string    `json:"by_anchor"`
	At       time.Time `json:"at"`
}

// Agents are the settings; a nil field is a setting that is not set.
type Agents struct {
	// AskMode is "direct", "coordinator" or "" (none set); AskModeBy is who
	// set it, nil with it.
	AskMode   string   `json:"ask_mode,omitempty"`
	AskModeBy *Setter  `json:"ask_mode_by,omitempty"`
	Mandate   *Mandate `json:"mandate,omitempty"`
	Debug     *Debug   `json:"debug,omitempty"`
}

// Mandate names the home whose 👑 holds the mandate. Until is "" or YYYY-MM-DD.
type Mandate struct {
	Home  string `json:"home"`
	Until string `json:"until,omitempty"`
	Note  string `json:"note,omitempty"`
	Setter
}

// Debug names the categories shown, in canonical order, until Until.
type Debug struct {
	Categories []string  `json:"categories"`
	Until      time.Time `json:"until"`
	Setter
}

// Empty reports whether no setting is set.
func (a *Agents) Empty() bool {
	return a == nil || (a.AskMode == "" && a.Mandate == nil && a.Debug == nil)
}

// WithoutMandate is a with its mandate ended, nil when nothing else is set: a
// halt and a retirement end a home's mandate (ADR-023 point 6), and a lift
// does not bring it back.
func (a *Agents) WithoutMandate() *Agents {
	if a == nil || a.Mandate == nil {
		return a
	}
	out := *a
	out.Mandate = nil
	if out.Empty() {
		return nil
	}
	return &out
}

// ValidAskMode reports whether s is an ask mode a record holds.
func ValidAskMode(s string) bool { return slices.Contains(AskModes, s) }

// ValidNote reports whether s is a mandate's note: at most MaxNote runes,
// no control character.
func ValidNote(s string) bool {
	return utf8.RuneCountInString(s) <= MaxNote && !slices.ContainsFunc([]rune(s), unicode.IsControl)
}

// UntilInRange reports whether the day s (YYYY-MM-DD, valid) lies from
// today to MandateMaxDays after it, in UTC.
func UntilInRange(s string, now time.Time) bool {
	day, err := time.Parse("2006-01-02", s)
	if err != nil {
		return false
	}
	today := now.UTC().Truncate(24 * time.Hour)
	return !day.Before(today) && !day.After(today.AddDate(0, 0, MandateMaxDays))
}

// ValidUntilDay reports whether s is "" or a day as YYYY-MM-DD.
func ValidUntilDay(s string) bool {
	if s == "" {
		return true
	}
	t, err := time.Parse("2006-01-02", s)
	return err == nil && t.Format("2006-01-02") == s
}

// CanonicalCategories returns cats in canonical order, or false when it is
// empty, names a word that is no category (also "full") or names one twice.
func CanonicalCategories(cats []string) ([]string, bool) {
	if len(cats) == 0 {
		return nil, false
	}
	var out []string
	for _, c := range DebugCategories {
		if n := countOf(cats, c); n > 1 {
			return nil, false
		} else if n == 1 {
			out = append(out, c)
		}
	}
	return out, len(out) == len(cats)
}

func countOf(s []string, v string) int {
	n := 0
	for _, x := range s {
		if x == v {
			n++
		}
	}
	return n
}
