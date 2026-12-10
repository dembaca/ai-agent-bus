package admin

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"time"

	"github.com/dembaca/choirbus/services/auth/internal/directory"
	"github.com/dembaca/choirbus/services/auth/internal/token"
)

// A home's agent settings (ADR-029): the ask mode, the mandate and the debug
// categories. The home's owner sets them, also through the console's token;
// an administrator only through the bus client's token (ADR-023 point 8: the
// console's identity has no groups, so it is never an administrator here).

// agentsBody is PUT /v1/homes/{name}/agents. An absent field leaves the
// setting as it is; "ask_mode": "", "mandate": null and "debug": null clear.
type agentsBody struct {
	AskMode *string         `json:"ask_mode"`
	Mandate json.RawMessage `json:"mandate"`
	Debug   json.RawMessage `json:"debug"`
}

type mandateBody struct {
	Home  string `json:"home"`
	Until string `json:"until"`
	Note  string `json:"note"`
}

type debugBody struct {
	Categories []string `json:"categories"`
	ForSec     *int     `json:"for_sec"`
}

// agentsPlan is the validated body: each *Set says the setting is touched,
// a nil value then clears it.
type agentsPlan struct {
	askSet     bool
	ask        string
	mandateSet bool
	mandate    *mandateBody
	debugSet   bool
	debug      *debugBody
	debugFor   time.Duration
}

func (p agentsPlan) sets() bool {
	return (p.askSet && p.ask != "") || p.mandate != nil || p.debug != nil
}

// changed names what the act touched, for the log.
func (p agentsPlan) changed() map[string]string {
	out := map[string]string{}
	note := func(name string, touched, set bool) {
		switch {
		case touched && set:
			out[name] = "set"
		case touched:
			out[name] = "cleared"
		}
	}
	note("ask_mode", p.askSet, p.ask != "")
	note("mandate", p.mandateSet, p.mandate != nil)
	note("debug", p.debugSet, p.debug != nil)
	return out
}

// isNull: the field was given as JSON null (RawMessage keeps the literal).
func isNull(raw json.RawMessage) bool { return bytes.Equal(bytes.TrimSpace(raw), []byte("null")) }

// strictInto decodes raw into v, refusing unknown fields and trailing data.
func strictInto(raw json.RawMessage, v any) bool {
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	return dec.Decode(v) == nil && !dec.More()
}

// parseAgents validates b; the reason is never an echo of a value.
func parseAgents(b agentsBody) (agentsPlan, string) {
	var p agentsPlan
	if b.AskMode != nil {
		if *b.AskMode != "" && !directory.ValidAskMode(*b.AskMode) {
			return p, "ask_mode: direct, coordinator or an empty string"
		}
		p.askSet, p.ask = true, *b.AskMode
	}
	if reason := p.parseMandate(b.Mandate); reason != "" {
		return p, reason
	}
	if reason := p.parseDebug(b.Debug); reason != "" {
		return p, reason
	}
	if !p.askSet && !p.mandateSet && !p.debugSet {
		return p, "nothing to set"
	}
	return p, ""
}

func (p *agentsPlan) parseMandate(raw json.RawMessage) string {
	if len(raw) == 0 {
		return ""
	}
	p.mandateSet = true
	if isNull(raw) {
		return ""
	}
	var m mandateBody
	switch {
	case !strictInto(raw, &m):
		return "mandate: {home, until, note} or null"
	case !directory.ValidChannel(m.Home):
		return "mandate: home is not a valid channel name"
	case !directory.ValidUntilDay(m.Until):
		return "mandate: until is empty or a day as YYYY-MM-DD"
	case !directory.ValidNote(m.Note):
		return "mandate: note at most 200 characters, no control characters"
	}
	p.mandate = &m
	return ""
}

func (p *agentsPlan) parseDebug(raw json.RawMessage) string {
	if len(raw) == 0 {
		return ""
	}
	p.debugSet = true
	if isNull(raw) {
		return ""
	}
	var d debugBody
	if !strictInto(raw, &d) {
		return "debug: {categories, for_sec} or null"
	}
	cats, ok := directory.CanonicalCategories(d.Categories)
	if !ok {
		return "debug: categories must be one or more of the debug categories, each once (full is no category)"
	}
	d.Categories = cats
	p.debugFor = directory.DebugDefault
	if d.ForSec != nil {
		if *d.ForSec < int(directory.DebugMin/time.Second) || *d.ForSec > int(directory.DebugMax/time.Second) {
			return "debug: for_sec from 60 to 86400"
		}
		p.debugFor = time.Duration(*d.ForSec) * time.Second
	}
	p.debug = &d
	return ""
}

// apply writes the plan into c's settings as who, at now.
func (p agentsPlan) apply(c *directory.Channel, who directory.Setter) {
	a := c.Agents
	if a == nil {
		a = &directory.Agents{}
	}
	if p.askSet {
		a.AskMode, a.AskModeBy = p.ask, nil
		if p.ask != "" {
			s := who
			a.AskModeBy = &s
		}
	}
	if p.mandateSet {
		a.Mandate = nil
		if p.mandate != nil {
			a.Mandate = &directory.Mandate{Home: p.mandate.Home, Until: p.mandate.Until, Note: p.mandate.Note, Setter: who}
		}
	}
	if p.debugSet {
		a.Debug = nil
		if p.debug != nil {
			a.Debug = &directory.Debug{Categories: p.debug.Categories, Until: who.At.Add(p.debugFor), Setter: who}
		}
	}
	c.Agents = a
	if a.Empty() {
		c.Agents = nil
	}
}

func (h *handler) homeAgents(w http.ResponseWriter, r *http.Request, id token.Identity) {
	var b agentsBody
	if !h.decode(w, r, &b) {
		return
	}
	p, reason := parseAgents(b)
	if reason != "" {
		fail(w, http.StatusBadRequest, reason)
		return
	}
	h.writeHome(w, r, id, r.PathValue("name"), "home agents set", p.changed(), h.agentsRole(id, func(ctx context.Context, c *directory.Channel, _ bool) (*deny, error) {
		who := directory.Setter{By: id.Owner, At: h.cfg.Now()}
		if p.sets() {
			anchor, d, err := h.anchorOf(ctx, id)
			if d != nil || err != nil {
				return d, err
			}
			who.ByAnchor = anchor
		}
		p.apply(c, who)
		return nil, nil
	}))
}

// agentsRole is the role check: the home's owner, or for the bus client's
// token an administrator for any home (a console token has no groups, so it
// is always the owner's check); a retired home is 409, a halted one is set.
func (h *handler) agentsRole(id token.Identity, edit homeStep) homeStep {
	if h.isAdmin(id) {
		return adminStep(edit)
	}
	return h.ownerStep(id, edit)
}

// anchorOf is the setter's anchor, the one the identity record holds.
func (h *handler) anchorOf(ctx context.Context, id token.Identity) (string, *deny, error) {
	ident, _, ok, err := h.store.Identity(ctx, id.Subject)
	if err != nil {
		return "", nil, err
	}
	if !ok || ident.Anchor == "" {
		return "", &deny{http.StatusConflict, "your identity has no anchor yet; log in over the bus first"}, nil
	}
	return ident.Anchor, nil, nil
}
