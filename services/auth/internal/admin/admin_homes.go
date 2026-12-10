package admin

import (
	"context"
	"net/http"

	"github.com/dembaca/choirbus/services/auth/internal/directory"
	"github.com/dembaca/choirbus/services/auth/internal/token"
)

// The administrator's routes over a person's own homes (ADR-023 point 5,
// RT-6.50 step 7):
// bus client and admin group only.

func (h *handler) adminHomeRoutes(mux *http.ServeMux) {
	mux.HandleFunc("POST /v1/admin/homes/{name}/halt", h.auth(adminOnly, h.adminHalt))
	mux.HandleFunc("DELETE /v1/admin/homes/{name}/halt", h.auth(adminOnly, h.adminLift))
	mux.HandleFunc("POST /v1/admin/homes/{name}/retire", h.auth(adminOnly, h.adminRetire))
	mux.HandleFunc("GET /v1/admin/homes/orphaned", h.auth(adminOnly, h.listOrphaned))
	mux.HandleFunc("POST /v1/admin/homes/{name}/offer", h.auth(adminOnly, h.adminOffer))
}

// adminStep is the role check of an administrator: the home must exist and
// not be retired.
func adminStep(edit homeStep) homeStep {
	return func(ctx context.Context, c *directory.Channel, exists bool) (*deny, error) {
		switch {
		case !exists:
			return &deny{http.StatusNotFound, "no such channel"}, nil
		case c.Retired != nil:
			return &deny{http.StatusConflict, "retired"}, nil
		}
		return edit(ctx, c, exists)
	}
}

func (h *handler) adminHalt(w http.ResponseWriter, r *http.Request, id token.Identity) {
	why, ok := h.decodeWhy(w, r)
	if !ok {
		return
	}
	h.writeHomeSweeping(w, r, id, r.PathValue("name"), "home halted by an administrator", map[string]any{"why": why}, adminStep(func(_ context.Context, c *directory.Channel, _ bool) (*deny, error) {
		c.Halt = &directory.Halt{By: id.Subject, Admin: true, At: h.cfg.Now(), Why: why} // replaces the owner's
		c.Agents = c.Agents.WithoutMandate()
		return nil, nil
	}), true)
}

func (h *handler) adminLift(w http.ResponseWriter, r *http.Request, id token.Identity) {
	h.writeHome(w, r, id, r.PathValue("name"), "home halt lifted by an administrator", nil, adminStep(func(_ context.Context, c *directory.Channel, _ bool) (*deny, error) {
		if c.Halt == nil {
			return &deny{http.StatusConflict, "not halted"}, nil
		}
		c.Halt = nil
		return nil, nil
	}))
}

func (h *handler) adminRetire(w http.ResponseWriter, r *http.Request, id token.Identity) {
	h.writeHomeSweeping(w, r, id, r.PathValue("name"), "home retired by an administrator", nil, adminStep(func(_ context.Context, c *directory.Channel, _ bool) (*deny, error) {
		c.Retired = &directory.Retired{By: id.Subject, Admin: true, At: h.cfg.Now()}
		c.Agents = c.Agents.WithoutMandate()
		c.Offer = nil
		return nil, nil
	}), true)
}

const noRealm = "the orphan check needs a Keycloak read right (not configured)"

// orphaned is true when the realm says the owner is gone: the read right
// proved itself by Self in this same check, and Exists answered (false, nil).
// An error never makes a home orphaned.
func (h *handler) orphaned(ctx context.Context, c directory.Channel) bool {
	if c.Owner == "" || c.Retired != nil {
		return false
	}
	exists, err := h.cfg.Realm.Exists(ctx, c.Owner)
	if err != nil {
		h.cfg.Log.Warn("orphan check: owner lookup failed", "channel", c.Name, "reason", err.Error())
		return false
	}
	return !exists
}

func (h *handler) listOrphaned(w http.ResponseWriter, r *http.Request, _ token.Identity) {
	if h.cfg.Realm == nil {
		fail(w, http.StatusNotImplemented, noRealm)
		return
	}
	ctx := r.Context()
	if err := h.cfg.Realm.Self(ctx); err != nil {
		h.cfg.Log.Error("orphan check failed", "reason", err.Error())
		fail(w, http.StatusBadGateway, "the realm could not be asked; try again later")
		return
	}
	chs, err := h.store.ListChannels(ctx)
	if err != nil {
		h.storeError(w, err)
		return
	}
	out := []directory.Channel{}
	for _, c := range chs {
		if h.orphaned(ctx, c) {
			out = append(out, c)
		}
	}
	reply(w, http.StatusOK, map[string]any{"orphaned": out})
}

func (h *handler) adminOffer(w http.ResponseWriter, r *http.Request, id token.Identity) {
	var b toBody
	if !h.decode(w, r, &b) {
		return
	}
	name := r.PathValue("name")
	if !directory.ValidChannel(name) {
		fail(w, http.StatusBadRequest, "not a valid name")
		return
	}
	to := ""
	h.writeHome(w, r, id, name, "home offered by an administrator", map[string]any{"to": b.To}, func(ctx context.Context, c *directory.Channel, exists bool) (*deny, error) {
		if d, err := h.mayOffer(ctx, *c, exists); d != nil || err != nil {
			return d, err
		}
		if to == "" {
			sub, d, err := h.resolvePerson(ctx, b.To)
			if d != nil || err != nil {
				return d, err
			}
			to = sub
		}
		if !exists {
			*c = directory.Channel{Name: name, PlanB: append([]int(nil), h.cfg.HomesPlanB...)}
		}
		c.Offer = &directory.Offer{To: to, By: id.Subject, At: h.cfg.Now()}
		return nil, nil
	})
}

// mayOffer: a home that does not exist yet (only after the import: before
// it membership is Mattermost's), one with no owner, or one whose owner the
// realm says is gone (asked again now; only that case needs the realm's read
// right).
func (h *handler) mayOffer(ctx context.Context, c directory.Channel, exists bool) (*deny, error) {
	switch {
	case !exists:
		return h.afterImport(ctx)
	case c.Retired != nil:
		return &deny{http.StatusConflict, "retired"}, nil
	case c.Owner == "":
		return nil, nil
	case h.cfg.Realm == nil:
		return &deny{http.StatusNotImplemented, noRealm}, nil
	}
	if err := h.cfg.Realm.Self(ctx); err != nil {
		h.cfg.Log.Error("orphan check failed", "reason", err.Error())
		return &deny{http.StatusBadGateway, "the realm could not be asked; try again later"}, nil
	}
	if !h.orphaned(ctx, c) {
		return &deny{http.StatusConflict, "the home has an owner; only its owner hands it over"}, nil
	}
	return nil, nil
}
