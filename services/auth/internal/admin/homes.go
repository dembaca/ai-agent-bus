package admin

import (
	"bytes"
	"context"
	"errors"
	"io"
	"net/http"
	"slices"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/dembaca/choirbus/services/auth/internal/directory"
	"github.com/dembaca/choirbus/services/auth/internal/token"
)

// A person's own homes (ADR-023 points 2, 3 and 5; RT-6.50). The owner is always the
// token's `sub`, never a field of a body; every write is a read-modify-write
// over the record's revision, tried again when someone was faster.

const (
	maxWhy       = 200 // characters of a halt's reason
	writeRetries = 3
)

// deny is a refusal a step decides on: the status and the message.
type deny struct {
	code int
	msg  string
}

// homeStep changes c, which is the record as read (exists: it was found).
// It does the role check too. nil, nil: go on and write.
type homeStep func(ctx context.Context, c *directory.Channel, exists bool) (*deny, error)

func (h *handler) homeRoutes(mux *http.ServeMux) {
	mux.HandleFunc("POST /v1/homes", h.auth(anyPerson, h.createHome))
	mux.HandleFunc("GET /v1/homes", h.auth(anyPerson, h.listHomes))
	mux.HandleFunc("PUT /v1/homes/{name}/bridges", h.auth(anyPerson, h.homeBridges))
	mux.HandleFunc("PUT /v1/homes/{name}/agents", h.auth(anyPerson, h.homeAgents))
	mux.HandleFunc("PUT /v1/homes/{name}/purpose", h.auth(anyPerson, h.homePurpose))
	mux.HandleFunc("POST /v1/homes/{name}/halt", h.auth(anyPerson, h.haltHome))
	mux.HandleFunc("DELETE /v1/homes/{name}/halt", h.auth(anyPerson, h.liftHalt))
	mux.HandleFunc("POST /v1/homes/{name}/retire", h.auth(anyPerson, h.retireHome))
	mux.HandleFunc("POST /v1/homes/{name}/handover", h.auth(anyPerson, h.handOver))
	mux.HandleFunc("DELETE /v1/homes/{name}/handover", h.auth(anyPerson, h.withdrawHandover))
	mux.HandleFunc("POST /v1/homes/{name}/accept", h.auth(anyPerson, h.acceptHome))
	mux.HandleFunc("DELETE /v1/homes/{name}/offer", h.auth(anyPerson, h.declineHome))
	h.adminHomeRoutes(mux)
}

// writeHome runs step over the record of name and writes the result,
// trying again on a lost race up to writeRetries times, then 409.
func (h *handler) writeHome(w http.ResponseWriter, r *http.Request, id token.Identity, name, event string, change any, step homeStep) {
	h.writeHomeSweeping(w, r, id, name, event, change, step, false)
}

// writeHomeSweeping is writeHome that, when sweep is set and the write
// went through, has the home's consumers removed at once (ADR-023 point 5,
// RT-6.50 step 8): a halt or a retirement must not wait for the consumers'
// inactive threshold. Never set for a lifted halt.
func (h *handler) writeHomeSweeping(w http.ResponseWriter, r *http.Request, id token.Identity, name, event string, change any, step homeStep, sweep bool) {
	ctx := r.Context()
	for range writeRetries {
		c, rev, found, err := h.store.Channel(ctx, name)
		if err != nil {
			h.storeError(w, err)
			return
		}
		if !found {
			c = directory.Channel{Name: name}
		}
		if d, err := step(ctx, &c, found); err != nil {
			h.storeError(w, err)
			return
		} else if d != nil {
			h.denied(w, r, id, d)
			return
		}
		n, err := h.store.PutChannel(ctx, c, rev)
		if errors.Is(err, directory.ErrConflict) {
			continue
		}
		if err != nil {
			h.storeError(w, err)
			return
		}
		h.logWrite(id, event, name, change)
		if sweep {
			h.sweepHome(r, name)
		}
		w.Header().Set("ETag", etag(n))
		code := http.StatusOK
		if !found {
			code = http.StatusCreated
		}
		reply(w, code, c)
		return
	}
	fail(w, http.StatusConflict, "changed meanwhile; read again")
}

// sweepHome removes the home's consumers in the background: the record is
// written, so the request neither fails nor waits for it, and the sweep
// outlives the request's context. A failure is logged; the consumers then
// end by their inactive threshold and are not made again, since the
// credential grants nothing in the home.
func (h *handler) sweepHome(r *http.Request, name string) {
	if h.cfg.Rooms == nil {
		return
	}
	ctx, cancel := context.WithTimeout(context.WithoutCancel(r.Context()), 10*time.Second)
	go func() {
		defer cancel()
		if err := h.cfg.Rooms.SweepChannel(ctx, name); err != nil {
			h.cfg.Log.Warn("home's consumers not swept", "channel", name, "reason", err.Error())
		}
	}()
}

func (h *handler) denied(w http.ResponseWriter, r *http.Request, id token.Identity, d *deny) {
	if d.code == http.StatusForbidden {
		h.refuse(w, r, d.code, d.msg, d.msg, &id)
		return
	}
	fail(w, d.code, d.msg)
}

// ownerStep is the owner's role check before a write: 404 to whoever does
// not see the home, 403 to whoever sees it but does not own it, 409 over a
// retired one.
func (h *handler) ownerStep(id token.Identity, edit homeStep) homeStep {
	return func(ctx context.Context, c *directory.Channel, exists bool) (*deny, error) {
		switch {
		case !exists || !h.sees(id, *c):
			return &deny{http.StatusNotFound, "no such channel"}, nil
		case c.Owner == "" || c.Owner != id.Subject:
			return &deny{http.StatusForbidden, "only the home's owner may do this"}, nil
		case c.Retired != nil:
			return &deny{http.StatusConflict, "retired"}, nil
		}
		return edit(ctx, c, exists)
	}
}

// receiverStep is the role check of the one an offer is for.
func (h *handler) receiverStep(id token.Identity, edit homeStep) homeStep {
	return func(ctx context.Context, c *directory.Channel, exists bool) (*deny, error) {
		switch {
		case !exists || !h.sees(id, *c):
			return &deny{http.StatusNotFound, "no such channel"}, nil
		case c.Offer == nil || c.Offer.To != id.Subject:
			return &deny{http.StatusForbidden, "the home is not offered to you"}, nil
		case c.Retired != nil:
			return &deny{http.StatusConflict, "retired"}, nil
		}
		return edit(ctx, c, exists)
	}
}

// homesHeld counts what a person's limit counts: the homes they own that are
// not retired, and the retired ones whose retirement is within the term. An
// offer to them counts only once accepted.
func (h *handler) homesHeld(chs []directory.Channel, sub string) int {
	now, n := h.cfg.Now(), 0
	for _, c := range chs {
		switch {
		case c.Owner != sub:
		case c.Retired == nil, now.Sub(c.Retired.At) < h.cfg.HomesRetiredTerm:
			n++
		}
	}
	return n
}

// underLimit is nil when sub may hold one more home.
func (h *handler) underLimit(ctx context.Context, sub string) (*deny, error) {
	chs, err := h.store.ListChannels(ctx)
	if err != nil {
		return nil, err
	}
	if h.homesHeld(chs, sub) >= h.cfg.HomesPerPerson {
		return &deny{http.StatusForbidden, "home limit reached"}, nil
	}
	return nil, nil
}

// afterImport is nil once the import has run: before it membership comes
// from Mattermost (RT-6.39), so a home written into the directory would grant
// nothing, and the import would later meet a record it did not make.
func (h *handler) afterImport(ctx context.Context) (*deny, error) {
	imported, err := h.store.Imported(ctx)
	if err != nil || imported {
		return nil, err
	}
	return &deny{http.StatusConflict, "the directory is not imported yet"}, nil
}

// checkBridges is nil when each product is offered and none is named twice.
func (h *handler) checkBridges(bridges []string) *deny {
	for i, p := range bridges {
		if !slices.Contains(h.cfg.HomesBridges, p) || slices.Contains(bridges[:i], p) {
			return &deny{http.StatusBadRequest, "bridges: each product at most once, and only one the service offers"}
		}
	}
	return nil
}

type homeBody struct {
	Name    string   `json:"name"`
	Bridges []string `json:"bridges"`
	Purpose string   `json:"purpose"`
}

// purposeWhy is the refusal of a purpose that is not ValidPurpose.
const purposeWhy = "purpose: at most 200 characters, no control characters"

func (h *handler) createHome(w http.ResponseWriter, r *http.Request, id token.Identity) {
	if h.cfg.HomesPerPerson == 0 {
		h.refuse(w, r, http.StatusForbidden, "creating homes is off", "creating homes is off", &id)
		return
	}
	var b homeBody
	if !h.decode(w, r, &b) {
		return
	}
	if !directory.ValidChannel(b.Name) {
		fail(w, http.StatusBadRequest, "not a valid name")
		return
	}
	if d := h.checkBridges(b.Bridges); d != nil {
		fail(w, d.code, d.msg)
		return
	}
	if b.Purpose = strings.TrimSpace(b.Purpose); !directory.ValidPurpose(b.Purpose) {
		fail(w, http.StatusBadRequest, purposeWhy)
		return
	}
	// The count and the write go together under the lock: two creates of one
	// person cannot both pass the limit.
	h.homesMu.Lock()
	defer h.homesMu.Unlock()
	h.writeHome(w, r, id, b.Name, "home created", map[string]any{"bridges": b.Bridges}, h.newHome(id, b))
}

func (h *handler) newHome(id token.Identity, b homeBody) homeStep {
	return func(ctx context.Context, c *directory.Channel, exists bool) (*deny, error) {
		if exists { // retired or not: the name stays taken
			return &deny{http.StatusConflict, "name taken"}, nil
		}
		if d, err := h.afterImport(ctx); d != nil || err != nil {
			return d, err
		}
		if d, err := h.underLimit(ctx, id.Subject); d != nil || err != nil {
			return d, err
		}
		*c = directory.Channel{Name: b.Name, Owner: id.Subject, Members: []string{id.Subject},
			PlanB: slices.Clone(h.cfg.HomesPlanB), Purpose: b.Purpose}
		for _, p := range b.Bridges {
			if c.Bindings == nil {
				c.Bindings = map[string]string{}
			}
			c.Bindings[p] = b.Name
		}
		return nil, nil
	}
}

func (h *handler) listHomes(w http.ResponseWriter, r *http.Request, id token.Identity) {
	chs, err := h.store.ListChannels(r.Context())
	if err != nil {
		h.storeError(w, err)
		return
	}
	owned, offered := []directory.Channel{}, []directory.Channel{}
	for _, c := range chs {
		switch {
		case c.Owner == id.Subject:
			owned = append(owned, c)
		case c.Offer != nil && c.Offer.To == id.Subject:
			offered = append(offered, c)
		}
	}
	names, err := h.namesOf(r.Context(), slices.Concat(owned, offered))
	if err != nil {
		h.storeError(w, err)
		return
	}
	// limit and held let a page say "3 of 5"; limit 0: creating homes is off
	reply(w, http.StatusOK, map[string]any{"owned": owned, "offered": offered, "names": names,
		"limit": h.cfg.HomesPerPerson, "held": h.homesHeld(chs, id.Subject)})
}

// namesOf maps every `sub` the records name (owner, members, the halt's,
// the retirement's and the offer's people) to the name its identity last
// logged in with, so a page shows people, not subs (ADR-023 point 2: the
// owner beside the home's name). The caller may read these records' members
// already (RT-6.40 step 3, the receiver of an offer by ADR-023's exception);
// a `sub` the directory does not know is left out.
func (h *handler) namesOf(ctx context.Context, chs []directory.Channel) (map[string]string, error) {
	out := map[string]string{}
	for _, c := range chs {
		subs := slices.Concat([]string{c.Owner}, c.Members)
		if c.Halt != nil {
			subs = append(subs, c.Halt.By)
		}
		if c.Retired != nil {
			subs = append(subs, c.Retired.By)
		}
		if c.Offer != nil {
			subs = append(subs, c.Offer.To, c.Offer.By)
		}
		for _, sub := range subs {
			if _, done := out[sub]; done || sub == "" {
				continue
			}
			p, _, ok, err := h.store.Identity(ctx, sub)
			if errors.Is(err, directory.ErrBadKey) {
				continue
			} else if err != nil {
				return nil, err
			}
			if ok && p.Display != "" {
				out[sub] = p.Display
			}
		}
	}
	return out, nil
}

type bridgesBody struct {
	Bridges []string `json:"bridges"`
}

type purposeBody struct {
	Purpose *string `json:"purpose"`
}

// homePurpose sets what the owner's home is for (#771); "" clears it. Also
// while the home is halted: it names the home, it lets nothing through.
func (h *handler) homePurpose(w http.ResponseWriter, r *http.Request, id token.Identity) {
	var b purposeBody
	if !h.decode(w, r, &b) {
		return
	}
	if b.Purpose == nil {
		fail(w, http.StatusBadRequest, "purpose: a string, \"\" clears it")
		return
	}
	purpose := strings.TrimSpace(*b.Purpose)
	if !directory.ValidPurpose(purpose) {
		fail(w, http.StatusBadRequest, purposeWhy)
		return
	}
	h.writeHome(w, r, id, r.PathValue("name"), "home purpose set", map[string]any{"purpose": purpose},
		h.ownerStep(id, func(_ context.Context, c *directory.Channel, _ bool) (*deny, error) {
			c.Purpose = purpose
			return nil, nil
		}))
}

func (h *handler) homeBridges(w http.ResponseWriter, r *http.Request, id token.Identity) {
	var b bridgesBody
	if !h.decode(w, r, &b) {
		return
	}
	if d := h.checkBridges(b.Bridges); d != nil {
		fail(w, d.code, d.msg)
		return
	}
	name := r.PathValue("name")
	h.writeHome(w, r, id, name, "home bridges set", b.Bridges, h.ownerStep(id, func(_ context.Context, c *directory.Channel, _ bool) (*deny, error) {
		had := c.Bindings["mattermost"] != ""
		c.Bindings, c.ChatIDs = h.bridged(*c, b.Bridges)
		if had && c.Bindings["mattermost"] == "" {
			c.Agents = c.Agents.WithoutMandate() // an unbound home's mandate ends (ADR-023 point 6)
		}
		return nil, nil
	}))
}

// bridged is the record's bindings and chat ids with exactly the listed
// products among those the service manages: a kept product keeps its
// binding, a new one is bound to the home's name, a dropped one loses its
// binding and its chat id. Products the service does not manage (an
// administrator's) stay as they are.
func (h *handler) bridged(c directory.Channel, bridges []string) (map[string]string, map[string]string) {
	binds, ids := map[string]string{}, map[string]string{}
	for p, v := range c.Bindings {
		if !slices.Contains(h.cfg.HomesBridges, p) {
			binds[p] = v
		}
	}
	for p, v := range c.ChatIDs {
		if !slices.Contains(h.cfg.HomesBridges, p) || slices.Contains(bridges, p) {
			ids[p] = v
		}
	}
	for _, p := range bridges {
		binds[p] = c.Name
		if v, ok := c.Bindings[p]; ok {
			binds[p] = v
		}
	}
	return nilIfEmpty(binds), nilIfEmpty(ids)
}

func nilIfEmpty(m map[string]string) map[string]string {
	if len(m) == 0 {
		return nil
	}
	return m
}

type whyBody struct {
	Why string `json:"why"`
}

// decodeWhy reads an optional body {"why": ...}; an empty body is no reason.
func (h *handler) decodeWhy(w http.ResponseWriter, r *http.Request) (string, bool) {
	var b whyBody
	if r.ContentLength != 0 {
		raw, err := io.ReadAll(http.MaxBytesReader(w, r.Body, h.cfg.BodyMax))
		if err != nil {
			fail(w, http.StatusRequestEntityTooLarge, "body too large")
			return "", false
		}
		if len(bytes.TrimSpace(raw)) > 0 {
			r.Body = io.NopCloser(bytes.NewReader(raw))
			r.ContentLength = int64(len(raw))
			if !h.decode(w, r, &b) {
				return "", false
			}
		}
	}
	if utf8.RuneCountInString(b.Why) > maxWhy {
		fail(w, http.StatusBadRequest, "why: at most 200 characters")
		return "", false
	}
	return b.Why, true
}

func (h *handler) haltHome(w http.ResponseWriter, r *http.Request, id token.Identity) {
	why, ok := h.decodeWhy(w, r)
	if !ok {
		return
	}
	h.writeHomeSweeping(w, r, id, r.PathValue("name"), "home halted", map[string]any{"why": why}, h.ownerStep(id, func(_ context.Context, c *directory.Channel, _ bool) (*deny, error) {
		if c.Halt != nil {
			return &deny{http.StatusConflict, "already halted"}, nil
		}
		c.Halt = &directory.Halt{By: id.Subject, At: h.cfg.Now(), Why: why}
		c.Agents = c.Agents.WithoutMandate() // a halt ends the mandate (ADR-023 point 6)
		return nil, nil
	}), true)
}

func (h *handler) liftHalt(w http.ResponseWriter, r *http.Request, id token.Identity) {
	h.writeHome(w, r, id, r.PathValue("name"), "home halt lifted", nil, h.ownerStep(id, func(_ context.Context, c *directory.Channel, _ bool) (*deny, error) {
		switch {
		case c.Halt == nil:
			return &deny{http.StatusConflict, "not halted"}, nil
		case c.Halt.Admin:
			return &deny{http.StatusForbidden, "an administrator's halt is lifted only by an administrator"}, nil
		}
		c.Halt = nil
		return nil, nil
	}))
}

func (h *handler) retireHome(w http.ResponseWriter, r *http.Request, id token.Identity) {
	h.writeHomeSweeping(w, r, id, r.PathValue("name"), "home retired", nil, h.ownerStep(id, func(_ context.Context, c *directory.Channel, _ bool) (*deny, error) {
		c.Retired = &directory.Retired{By: id.Subject, At: h.cfg.Now()}
		c.Agents = c.Agents.WithoutMandate()
		c.Offer = nil
		return nil, nil
	}), true)
}

type toBody struct {
	To string `json:"to"`
}

// resolvePerson turns a chat username into a `sub` as the members route
// does: a name no one holds is 404, one that is moving or unconfirmed 409.
func (h *handler) resolvePerson(ctx context.Context, name string) (string, *deny, error) {
	ns, no, err := h.resolveName(ctx, name, false, nil)
	switch {
	case err != nil:
		return "", nil, err
	case no == nil:
		return ns.Sub, nil, nil
	case no.Code == "moving" || no.Code == "pending":
		return "", &deny{http.StatusConflict, no.Reason}, nil
	}
	return "", &deny{http.StatusNotFound, "no such person"}, nil
}

func (h *handler) handOver(w http.ResponseWriter, r *http.Request, id token.Identity) {
	var b toBody
	if !h.decode(w, r, &b) {
		return
	}
	to := ""
	h.writeHome(w, r, id, r.PathValue("name"), "home handover offered", map[string]any{"to": b.To}, h.ownerStep(id, func(ctx context.Context, c *directory.Channel, _ bool) (*deny, error) {
		if to == "" { // once, not again on a retry
			sub, d, err := h.resolvePerson(ctx, b.To)
			if d != nil || err != nil {
				return d, err
			}
			to = sub
		}
		if to == c.Owner {
			return &deny{http.StatusBadRequest, "the home is yours already"}, nil
		}
		c.Offer = &directory.Offer{To: to, By: id.Subject, At: h.cfg.Now()}
		return nil, nil
	}))
}

func (h *handler) withdrawHandover(w http.ResponseWriter, r *http.Request, id token.Identity) {
	h.writeHome(w, r, id, r.PathValue("name"), "home handover withdrawn", nil, h.ownerStep(id, func(_ context.Context, c *directory.Channel, _ bool) (*deny, error) {
		if c.Offer == nil {
			return &deny{http.StatusConflict, "no offer"}, nil
		}
		c.Offer = nil
		return nil, nil
	}))
}

func (h *handler) acceptHome(w http.ResponseWriter, r *http.Request, id token.Identity) {
	// The home counts for the receiver once accepted: count and write under
	// the lock of the creates.
	h.homesMu.Lock()
	defer h.homesMu.Unlock()
	h.writeHome(w, r, id, r.PathValue("name"), "home accepted", nil, h.receiverStep(id, func(ctx context.Context, c *directory.Channel, _ bool) (*deny, error) {
		if h.cfg.HomesPerPerson != 0 { // 0 turns making homes off, not taking one over
			if d, err := h.underLimit(ctx, id.Subject); d != nil || err != nil {
				return d, err
			}
		}
		c.Owner, c.Offer = id.Subject, nil
		c.Agents = c.Agents.WithoutMandate() // a new owner's home holds no mandate of the old one (ADR-029)
		if !slices.Contains(c.Members, id.Subject) {
			c.Members = append(c.Members, id.Subject)
			slices.Sort(c.Members)
		}
		return nil, nil
	}))
}

func (h *handler) declineHome(w http.ResponseWriter, r *http.Request, id token.Identity) {
	h.writeHome(w, r, id, r.PathValue("name"), "home offer declined", nil, h.receiverStep(id, func(_ context.Context, c *directory.Channel, _ bool) (*deny, error) {
		c.Offer = nil
		return nil, nil
	}))
}
