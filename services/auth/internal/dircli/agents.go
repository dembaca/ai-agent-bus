package dircli

import (
	"strings"
	"time"

	"github.com/dembaca/choirbus/services/auth/internal/directory"
)

// `authd dir agents <home> …` (ADR-029): a home's ask mode, mandate and debug
// categories, over PUT /v1/homes/{name}/agents with the bus client's token.

func (s settings) agentFlags() bool {
	return s.askMode != "" || s.mandate != "" || s.until != "" || s.note != "" || s.debug != "" ||
		s.forText != "" || s.mandateOff || s.debugOff
}

// agentsBody is the request's body from the flags, after the checks that
// need no server: at least one setting, and each flag with the setting it
// belongs to.
func (c *cli) agentsBody() (map[string]any, error) {
	s, body := c.s, map[string]any{}
	if err := s.agentsPairs(); err != nil {
		return nil, err
	}
	if s.askMode != "" {
		mode := s.askMode
		if mode == "none" {
			mode = ""
		} else if !directory.ValidAskMode(mode) {
			return nil, usageError("--ask-mode wants direct, coordinator or none")
		}
		body["ask_mode"] = mode
	}
	if s.mandateOff {
		body["mandate"] = nil
	} else if s.mandate != "" {
		if !directory.ValidChannel(s.mandate) {
			return nil, usageError("--mandate wants a channel name")
		}
		if !directory.ValidUntilDay(s.until) {
			return nil, usageError("--until wants a day as YYYY-MM-DD")
		}
		if !directory.ValidNote(s.note) {
			return nil, usageError("--note: at most 200 characters, no control characters")
		}
		body["mandate"] = map[string]string{"home": s.mandate, "until": s.until, "note": s.note}
	}
	if err := s.debugBody(body); err != nil {
		return nil, err
	}
	if len(body) == 0 {
		return nil, usageError("agents wants at least one setting")
	}
	return body, nil
}

// agentsPairs: --until and --note go with --mandate, --for with --debug, and
// a setting is set or cleared, never both.
func (s settings) agentsPairs() error {
	switch {
	case s.mandateOff && (s.mandate != "" || s.until != "" || s.note != ""):
		return usageError("--mandate-off takes no --mandate, --until or --note")
	case s.debugOff && (s.debug != "" || s.forText != ""):
		return usageError("--debug-off takes no --debug or --for")
	case (s.until != "" || s.note != "") && s.mandate == "" && !s.mandateOff:
		return usageError("--until and --note belong to --mandate")
	case s.forText != "" && s.debug == "" && !s.debugOff:
		return usageError("--for belongs to --debug")
	}
	return nil
}

func (s settings) debugBody(body map[string]any) error {
	if s.debugOff {
		body["debug"] = nil
		return nil
	}
	if s.debug == "" {
		return nil
	}
	cats, ok := directory.CanonicalCategories(strings.Split(s.debug, ","))
	if !ok {
		return usageError("--debug wants categories from " + strings.Join(directory.DebugCategories, ",") + ", each once (full is no category)")
	}
	d := map[string]any{"categories": cats}
	if s.forText != "" {
		dur, err := time.ParseDuration(s.forText)
		if err != nil || dur < directory.DebugMin || dur > directory.DebugMax {
			return usageError("--for wants a duration from 1m to 24h, such as 90m")
		}
		d["for_sec"] = int(dur / time.Second)
	}
	body["debug"] = d
	return nil
}

func (c *cli) agentsCall(pos []string) error {
	body, err := c.agentsBody()
	if err != nil {
		return err
	}
	r, err := c.call("PUT", "/v1/homes/"+esc(pos[1])+"/agents", nil, body)
	if err != nil {
		return err
	}
	return c.printChannel(r)
}
