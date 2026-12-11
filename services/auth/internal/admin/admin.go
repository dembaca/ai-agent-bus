// Package admin is the directory's HTTP API (RT-6.40): channels, their
// members, the one-time import from Mattermost and the pending name claims;
// and the repeatable import of the stats channel into the STATS history
// (RT-6.45, statsimport.go).
// It speaks JSON only, wants a Keycloak access token on every request and
// never logs one. Nothing in the directory makes anyone an admin: the group
// claim of the token does.
package admin

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net"
	"net/http"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"

	"golang.org/x/time/rate"

	"github.com/dembaca/choirbus/services/auth/internal/directory"
	"github.com/dembaca/choirbus/services/auth/internal/token"
)

// Verifier checks an access token (token.Verifier).
type Verifier interface {
	Verify(ctx context.Context, raw string) (token.Identity, error)
}

// PersonVerifier checks a token of the console's client (token.Verifier's
// VerifyRealm).
type PersonVerifier interface {
	VerifyRealm(ctx context.Context, raw string) (token.Identity, error)
}

// Persons asks the realm about people (ADR-023 point 5): Self proves the
// read right works at all, so that "gone" is never read from a broken check.
type Persons interface {
	Exists(ctx context.Context, sub string) (exists bool, err error)
	Self(ctx context.Context) error
}

// Config configures the handler.
type Config struct {
	AdminGroup  string // the token group that makes an admin; required
	NameBinding string // "open" or "openid-only" (default open)
	BodyMax     int64  // default 64 KiB
	// RatePerSec and Burst limit one identity (token Subject) after its
	// token is accepted (default 2/s, burst 10).
	RatePerSec float64
	Burst      int
	// PreAuthRatePerSec and PreAuthBurst limit one peer address before
	// authentication (default 20/s, burst 40). X-Forwarded-For is never read.
	PreAuthRatePerSec float64
	PreAuthBurst      int
	Log               *slog.Logger
	Now               func() time.Time
	// Stats is the STATS import (RT-6.45); nil: POST /v1/stats/import answers 404.
	Stats *StatsImport
	// Person and PersonClient take the console's token (its client id as azp)
	// on the person routes; both empty: only the bus client's token counts.
	Person       PersonVerifier
	PersonClient string
	// Realm answers the orphan check; nil: its routes answer 501.
	Realm Persons
	// A person's own homes (ADR-023): how many one person owns (0: creating
	// is off), how long a retired home still counts, the plan B pieces a new
	// home starts with and the chat products a person may bind.
	HomesPerPerson   int
	HomesRetiredTerm time.Duration
	HomesPlanB       []int
	HomesBridges     []string
	// Rooms removes a halted or retired home's consumers at once (ADR-023
	// point 5); nil: nothing is swept, the consumers end by their inactive
	// threshold.
	Rooms RoomSweeper
}

// RoomSweeper is the consumers manager's part in a halt or retirement.
type RoomSweeper interface {
	SweepChannel(ctx context.Context, channel string) error
}

const maxLimiters = 10000

type handler struct {
	cfg      Config
	verifier Verifier
	store    *directory.Store
	source   Source
	mux      *http.ServeMux

	homesMu sync.Mutex // one home create or accept at a time: the limit is a count

	statsMu sync.Mutex // one STATS import at a time
	// statsDone: the create_at of the newest post a complete STATS import of
	// this process went through, every older post with it (RT-6.45); zero:
	// none yet. Mattermost's time, never this host's clock.
	statsDone time.Time

	mu     sync.Mutex
	byAddr map[string]*rate.Limiter
	bySub  map[string]*rate.Limiter
}

// New returns the API's handler.
func New(cfg Config, verifier Verifier, store *directory.Store, source Source) (http.Handler, error) {
	if strings.Trim(cfg.AdminGroup, "/ ") == "" {
		return nil, errors.New("admin: the admin group must be set")
	}
	switch cfg.NameBinding {
	case "":
		cfg.NameBinding = "open"
	case "open", "openid-only":
	default:
		return nil, errors.New("admin: name binding must be open or openid-only")
	}
	if cfg.BodyMax <= 0 {
		cfg.BodyMax = 64 << 10
	}
	if cfg.RatePerSec <= 0 {
		cfg.RatePerSec = 2
	}
	if cfg.Burst <= 0 {
		cfg.Burst = 10
	}
	if cfg.PreAuthRatePerSec <= 0 {
		cfg.PreAuthRatePerSec = 20
	}
	if cfg.PreAuthBurst <= 0 {
		cfg.PreAuthBurst = 40
	}
	if cfg.Log == nil {
		cfg.Log = slog.New(slog.DiscardHandler)
	}
	if cfg.Now == nil {
		cfg.Now = time.Now
	}
	if (cfg.PersonClient == "") != (cfg.Person == nil) {
		return nil, errors.New("admin: the person client and its verifier go together")
	}
	if verifier == nil || store == nil || source == nil {
		return nil, errors.New("admin: verifier, store and source are required")
	}
	h := &handler{cfg: cfg, verifier: verifier, store: store, source: source, byAddr: map[string]*rate.Limiter{}, bySub: map[string]*rate.Limiter{}}
	mux := http.NewServeMux()
	mux.HandleFunc("GET /v1/directory/channels", h.auth(anyPerson, h.listChannels))
	mux.HandleFunc("GET /v1/directory/channels/{name}", h.auth(anyPerson, h.getChannel))
	mux.HandleFunc("PUT /v1/directory/channels/{name}", h.auth(adminOnly, h.putChannel))
	mux.HandleFunc("PATCH /v1/directory/channels/{name}/members", h.auth(anyPerson, h.patchMembers))
	mux.HandleFunc("POST /v1/directory/import", h.auth(adminOnly, h.runImport))
	mux.HandleFunc("POST /v1/stats/import", h.auth(adminOnly, h.runStatsImport))
	mux.HandleFunc("GET /v1/directory/pending", h.auth(adminOnly, h.listPending))
	mux.HandleFunc("POST /v1/directory/pending/{name}/confirm", h.auth(adminOnly, h.confirmPending))
	mux.HandleFunc("DELETE /v1/directory/pending/{name}", h.auth(adminOnly, h.dropPending))
	mux.HandleFunc("GET /v1/directory/accounts/mattermost/{name}", h.auth(adminOnly, h.getAccount))
	mux.HandleFunc("PUT /v1/directory/accounts/mattermost/{name}", h.auth(adminOnly, h.putAccount))
	mux.HandleFunc("DELETE /v1/directory/accounts/mattermost/{name}", h.auth(adminOnly, h.dropAccount))
	h.homeRoutes(mux)
	h.mux = mux
	return h, nil
}

func (h *handler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	ip, _, err := net.SplitHostPort(r.RemoteAddr)
	if err != nil {
		ip = r.RemoteAddr
	}
	if !h.allow(h.byAddr, ip, h.cfg.PreAuthRatePerSec, h.cfg.PreAuthBurst) {
		h.refuse(w, r, http.StatusTooManyRequests, "too many requests", "rate limit per address", nil)
		return
	}
	h.mux.ServeHTTP(w, r)
}

// allow takes one token from key's limiter in m.
func (h *handler) allow(m map[string]*rate.Limiter, key string, perSec float64, burst int) bool {
	h.mu.Lock()
	defer h.mu.Unlock()
	l, ok := m[key]
	if !ok {
		if len(m) >= maxLimiters {
			clear(m)
		}
		l = rate.NewLimiter(rate.Limit(perSec), burst)
		m[key] = l
	}
	return l.Allow()
}

// refuse answers a 401, 403 or 429 and logs it: event, reason, remote
// address and, when known, the identity's sub and user name; never a token.
func (h *handler) refuse(w http.ResponseWriter, r *http.Request, code int, msg, reason string, id *token.Identity) {
	attrs := []any{"event", "request refused", "status", code, "reason", reason, "remote", r.RemoteAddr}
	if id != nil {
		attrs = append(attrs, "sub", id.Subject, "preferred_username", id.Owner)
	}
	level := slog.LevelInfo
	if id == nil && code == http.StatusTooManyRequests {
		level = slog.LevelDebug // a flood before the token is checked: not a line per request
	}
	h.cfg.Log.Log(r.Context(), level, "directory refusal", attrs...)
	fail(w, code, msg)
}

func fail(w http.ResponseWriter, code int, msg string) {
	reply(w, code, map[string]string{"error": msg})
}

func reply(w http.ResponseWriter, code int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(v)
}

type authed func(w http.ResponseWriter, r *http.Request, id token.Identity)

// routeKind says whose token a route takes.
type routeKind int

const (
	// adminOnly: the bus client's token and the admin group; the console's
	// token never, even of an administrator.
	adminOnly routeKind = iota
	// anyPerson: either client's token, any authenticated identity.
	anyPerson
)

// auth checks the bearer token by the route's kind.
func (h *handler) auth(kind routeKind, next authed) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		scheme, raw, _ := strings.Cut(r.Header.Get("Authorization"), " ")
		raw = strings.TrimSpace(raw)
		if !strings.EqualFold(scheme, "Bearer") || raw == "" {
			h.refuse(w, r, http.StatusUnauthorized, "a bearer token is required", "no bearer token", nil)
			return
		}
		id, ok := h.verify(w, r, kind, raw)
		if !ok {
			return
		}
		if !h.allow(h.bySub, id.Subject, h.cfg.RatePerSec, h.cfg.Burst) {
			h.refuse(w, r, http.StatusTooManyRequests, "too many requests", "rate limit per identity", &id)
			return
		}
		// the login rule's store reads come after the rate limit per identity
		if h.viaPerson(raw) && !h.underRule(w, r, id) {
			return
		}
		if kind == adminOnly && !h.isAdmin(id) {
			h.refuse(w, r, http.StatusForbidden, "admin group required", "not in the admin group", &id)
			return
		}
		next(w, r, id)
	}
}

// verify checks the token with the verifier of its client. An identity that
// came through the console's verifier loses its groups, so that nothing
// downstream (isAdmin, sees) can take it for an administrator.
func (h *handler) verify(w http.ResponseWriter, r *http.Request, kind routeKind, raw string) (token.Identity, bool) {
	var id token.Identity
	var err error
	viaPerson := h.viaPerson(raw)
	if viaPerson {
		if kind != anyPerson {
			h.refuse(w, r, http.StatusForbidden, "this route takes the bus client's token", "console token on a route for the bus client", nil)
			return id, false
		}
		id, err = h.cfg.Person.VerifyRealm(r.Context(), raw)
	} else {
		id, err = h.verifier.Verify(r.Context(), raw)
	}
	switch {
	case errors.Is(err, token.ErrDirectory):
		fail(w, http.StatusServiceUnavailable, "the chat could not be asked; try again later")
		return id, false
	case err != nil:
		h.refuse(w, r, http.StatusUnauthorized, "token refused: "+err.Error(), "token refused: "+err.Error(), nil)
		return id, false
	}
	if viaPerson {
		id.Groups = nil
	}
	return id, true
}

// viaPerson: the token is the console's client's (its `azp`, read unchecked;
// verify then checks it with that client's verifier).
func (h *handler) viaPerson(raw string) bool {
	return h.cfg.PersonClient != "" && token.Client(raw) == h.cfg.PersonClient
}

// underRule answers and returns false when a console token's person is
// outside the bus's own login rule (outsideRule): 403 with why, 503 when the
// chat could not be asked.
func (h *handler) underRule(w http.ResponseWriter, r *http.Request, id token.Identity) bool {
	why, err := h.outsideRule(r.Context(), id)
	switch {
	case errors.Is(err, token.ErrDirectory):
		fail(w, http.StatusServiceUnavailable, "the chat could not be asked; try again later")
	case err != nil:
		h.storeError(w, err)
	case why != "":
		h.refuse(w, r, http.StatusForbidden, "not under the bus's login rule: "+why, "console token outside the login rule: "+why, &id)
	default:
		return true
	}
	return false
}

// outsideRule says why a console token's person is outside the bus's own
// login rule (the owner's decision, ask n1:ai-agent-bus-dev:12489; RT-6.50
// step 1), "" when they are inside it. The console admits every token of
// its client; the person routes take only someone the agents' path would
// take: the chat account passes the agents' live check now (token.Identity's
// ChatErr: active, human, no guest, its id the token's, the name binding),
// the directory is imported, and it knows them as the agents' path leaves
// them after its login (RT-6.34, RT-6.39 step 2):
// an identity of this `sub` (the import's, or an agent's login's, which
// passed the agents' check of the chat account), and its chat name held by
// that `sub` by the account index's strict rule, so an unconfirmed claim of
// a password account and a name moving between identities stay out
// (directory.ResolveName, RT-6.40 step 7).
func (h *handler) outsideRule(ctx context.Context, id token.Identity) (string, error) {
	if id.Owner == "" {
		return "the token names no username", nil
	}
	// the agents' live check of the chat account, as Verify makes it: a
	// deactivated or guest account, or one now bound to another identity, is
	// out even where the directory still holds its name (the review of the
	// build); a chat that cannot be asked is a 503 (ErrDirectory)
	if id.ChatErr != nil {
		if errors.Is(id.ChatErr, token.ErrDirectory) {
			return "", id.ChatErr
		}
		return "your chat account: " + id.ChatErr.Error(), nil
	}
	if !id.OfflineAccess {
		// the agents' device flow needs the realm role (RT-6.34); the console's
		// token carries realm_access only through its client's `roles` scope
		return "the realm role offline_access is missing from your token (the console's client needs Keycloak's roles scope)", nil
	}
	if imported, err := h.store.Imported(ctx); err != nil {
		return "", err
	} else if !imported {
		return "the directory is not imported yet", nil
	}
	if _, _, known, err := h.store.Identity(ctx, id.Subject); err != nil {
		return "", err
	} else if !known {
		return "the directory does not know you yet: log an agent in once", nil
	}
	sub, state, err := h.store.ResolveName(ctx, "mattermost", id.Owner)
	switch {
	case err != nil:
		return "", err
	case state == directory.NamePending:
		return "your chat account's claim waits for an administrator's confirmation", nil
	case state == directory.NameMoving:
		return "your chat account's name is moving between identities", nil
	case state != directory.NameHeld || sub != id.Subject:
		return "your chat account is not bound to this login", nil
	}
	return "", nil
}

func (h *handler) isAdmin(id token.Identity) bool {
	want := strings.TrimPrefix(h.cfg.AdminGroup, "/")
	return slices.ContainsFunc(id.Groups, func(g string) bool { return strings.TrimPrefix(g, "/") == want })
}

// decode reads the JSON body strictly; it answers and returns false on error.
func (h *handler) decode(w http.ResponseWriter, r *http.Request, into any) bool {
	dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, h.cfg.BodyMax))
	dec.DisallowUnknownFields()
	err := dec.Decode(into)
	if err == nil {
		if _, err2 := dec.Token(); err2 != io.EOF {
			err = errors.New("trailing data")
		}
	}
	if err != nil {
		var tooBig *http.MaxBytesError
		if errors.As(err, &tooBig) {
			fail(w, http.StatusRequestEntityTooLarge, "body too large")
		} else {
			fail(w, http.StatusBadRequest, "body is not the expected JSON")
		}
		return false
	}
	return true
}

func etag(rev uint64) string { return `"` + strconv.FormatUint(rev, 10) + `"` }

// parseRev reads If-Match: "<rev>".
func parseRev(v string) (uint64, bool) {
	v = strings.Trim(strings.TrimSpace(v), `"`)
	n, err := strconv.ParseUint(v, 10, 64)
	return n, err == nil && n > 0
}

func (h *handler) logWrite(id token.Identity, event, channel string, change any) {
	h.cfg.Log.Info("directory write", "event", event, "sub", id.Subject, "user", id.Owner,
		"channel", channel, "change", change)
}

func (h *handler) storeError(w http.ResponseWriter, err error) {
	switch {
	case errors.Is(err, directory.ErrConflict):
		fail(w, http.StatusConflict, "changed meanwhile; read again")
	case errors.Is(err, directory.ErrBadKey):
		fail(w, http.StatusBadRequest, "not a valid name or sub")
	case errors.Is(err, directory.ErrBadPiece):
		fail(w, http.StatusBadRequest, "planb: plan B pieces are 1 to 15, each once")
	case errors.Is(err, directory.ErrNotFound):
		fail(w, http.StatusNotFound, "not found")
	default:
		h.cfg.Log.Error("directory error", "reason", err.Error())
		fail(w, http.StatusInternalServerError, "directory error")
	}
}

// sees: an admin sees every channel; anyone else a public channel and the
// channels they own or are a member of (ADR-016 point 4: no one reads the
// member list of a private channel they are not in).
func (h *handler) sees(id token.Identity, c directory.Channel) bool {
	return h.isAdmin(id) || c.Public || c.Owner == id.Subject || slices.Contains(c.Members, id.Subject) ||
		(c.Offer != nil && c.Offer.To == id.Subject) // the receiver of a handover reads the record
}

func (h *handler) listChannels(w http.ResponseWriter, r *http.Request, id token.Identity) {
	chs, err := h.store.ListChannels(r.Context())
	if err != nil {
		h.storeError(w, err)
		return
	}
	chs = slices.DeleteFunc(chs, func(c directory.Channel) bool { return !h.sees(id, c) })
	reply(w, http.StatusOK, chs)
}

func (h *handler) getChannel(w http.ResponseWriter, r *http.Request, id token.Identity) {
	c, rev, ok, err := h.store.Channel(r.Context(), r.PathValue("name"))
	switch {
	case err != nil:
		h.storeError(w, err)
	case !ok || !h.sees(id, c): // a private channel one is not in looks missing
		fail(w, http.StatusNotFound, "no such channel")
	default:
		w.Header().Set("ETag", etag(rev))
		reply(w, http.StatusOK, c)
	}
}

type putBody struct {
	Owner    string            `json:"owner"`
	Public   bool              `json:"public"`
	Bindings map[string]string `json:"bindings"`
	// PlanB are the plan B pieces switched on (RT-6.39 step 5): absent or
	// null keeps them on an update, [] switches every piece off.
	PlanB   []int             `json:"planb"`
	ChatIDs map[string]string `json:"chat_ids"`
}

func (h *handler) putChannel(w http.ResponseWriter, r *http.Request, id token.Identity) {
	name := r.PathValue("name")
	create := r.Header.Get("If-None-Match") == "*"
	ifMatch := r.Header.Get("If-Match")
	if !create && ifMatch == "" {
		fail(w, http.StatusPreconditionRequired, "If-None-Match: * (create) or If-Match: \"<revision>\" (update) required")
		return
	}
	var b putBody
	if !h.decode(w, r, &b) {
		return
	}
	ctx := r.Context()
	pieces, err := directory.NormalPieces(b.PlanB)
	if err != nil {
		fail(w, http.StatusBadRequest, "planb: plan B pieces are 1 to 15, each once")
		return
	}
	c := directory.Channel{Name: name, Owner: b.Owner, Public: b.Public, Bindings: b.Bindings, ChatIDs: b.ChatIDs, PlanB: pieces}
	if create && b.Owner != "" && b.Owner != id.Subject { // no one becomes an owner without their own step (ADR-023 point 5)
		fail(w, http.StatusConflict, "a home for another person is an offer: POST /v1/admin/homes/{name}/offer")
		return
	}
	var rev uint64
	if !create {
		var ok bool
		if rev, ok = h.overCurrent(w, r, b, &c, ifMatch); !ok {
			return
		}
	}
	n, err := h.store.PutChannel(ctx, c, rev)
	if err != nil {
		h.storeError(w, err)
		return
	}
	event, code := "channel updated", http.StatusOK
	if create {
		event, code = "channel created", http.StatusCreated
	}
	h.logWrite(id, event, name, map[string]any{"owner": c.Owner, "public": c.Public, "bindings": c.Bindings, "chat_ids": c.ChatIDs, "planb": c.PlanB})
	w.Header().Set("ETag", etag(n))
	reply(w, code, c)
}

// overCurrent is putChannel's update: the revision read must be If-Match's,
// the owner stays (it changes only by a handover or the orphan offer), and
// what the body does not carry is kept: members, the halt, the retirement, the
// offer and the agent settings always, the plan B pieces and chat ids when it leaves them
// out. It answers and returns false on a refusal.
func (h *handler) overCurrent(w http.ResponseWriter, r *http.Request, b putBody, c *directory.Channel, ifMatch string) (uint64, bool) {
	want, ok := parseRev(ifMatch)
	if !ok {
		fail(w, http.StatusBadRequest, "If-Match must be a revision")
		return 0, false
	}
	cur, have, found, err := h.store.Channel(r.Context(), c.Name)
	switch {
	case err != nil:
		h.storeError(w, err)
		return 0, false
	case !found:
		fail(w, http.StatusNotFound, "no such channel")
		return 0, false
	case have != want:
		fail(w, http.StatusConflict, "stale revision; read again")
		return 0, false
	case cur.Retired != nil:
		fail(w, http.StatusConflict, "retired")
		return 0, false
	case b.Owner != cur.Owner:
		fail(w, http.StatusConflict, "the owner changes only by a handover or the orphan offer")
		return 0, false
	}
	c.Members = cur.Members
	c.Halt, c.Retired, c.Offer = cur.Halt, cur.Retired, cur.Offer // not the body's to change
	c.Agents = cur.Agents                                         // nor the agent settings: their own route sets them (ADR-029)
	c.Purpose = cur.Purpose                                       // nor the purpose, the owner's own route's (#771)
	if b.PlanB == nil {                                           // a client that knows no switches changes none
		c.PlanB = cur.PlanB
	}
	if b.ChatIDs == nil { // nor does one that sends no chat ids
		c.ChatIDs = cur.ChatIDs
	}
	return want, true
}

func (h *handler) runImport(w http.ResponseWriter, r *http.Request, id token.Identity) {
	rep, err := importAt(r.Context(), h.store, h.source, h.cfg.NameBinding, id, h.cfg.Now())
	switch {
	case errors.Is(err, ErrAlreadyImported):
		fail(w, http.StatusConflict, "the import has already run")
		return
	case errors.Is(err, ErrAuthInvisible):
		h.cfg.Log.Error("import stopped", "reason", err.Error(), "sub", id.Subject)
		fail(w, http.StatusBadGateway, err.Error()+"; nothing was marked, run it again with the right token")
		return
	case err != nil:
		h.cfg.Log.Error("import failed; it can be run again", "reason", err.Error(), "sub", id.Subject)
		fail(w, http.StatusBadGateway, "the import stopped before its end and left no mark; run it again")
		return
	}
	h.logWrite(id, "import", "", map[string]any{"created": rep.ChannelsCreated, "updated": rep.ChannelsUpdated,
		"identities": rep.Identities, "members_added": rep.MembersAdded, "pending_added": rep.PendingAdded})
	reply(w, http.StatusOK, rep)
}

func (h *handler) listPending(w http.ResponseWriter, r *http.Request, _ token.Identity) {
	ps, err := h.store.PendingEntries(r.Context())
	if err != nil {
		h.storeError(w, err)
		return
	}
	reply(w, http.StatusOK, ps)
}

func (h *handler) confirmPending(w http.ResponseWriter, r *http.Request, id token.Identity) {
	name := r.PathValue("name")
	ifMatch := r.Header.Get("If-Match")
	if ifMatch == "" {
		fail(w, http.StatusPreconditionRequired, "If-Match: \"<revision>\" of the pending entry required")
		return
	}
	rev, valid := parseRev(ifMatch)
	if !valid {
		fail(w, http.StatusBadRequest, "If-Match must be a revision")
		return
	}
	if err := h.store.ConfirmPending(r.Context(), name, id.Subject, rev); err != nil {
		h.storeError(w, err)
		return
	}
	h.logWrite(id, "pending confirmed", "", map[string]any{"name": name})
	reply(w, http.StatusOK, map[string]string{"confirmed": name})
}

func (h *handler) dropPending(w http.ResponseWriter, r *http.Request, id token.Identity) {
	name := r.PathValue("name")
	ifMatch := r.Header.Get("If-Match")
	if ifMatch == "" {
		fail(w, http.StatusPreconditionRequired, "If-Match: \"<revision>\" of the pending entry required")
		return
	}
	rev, valid := parseRev(ifMatch)
	if !valid {
		fail(w, http.StatusBadRequest, "If-Match must be a revision")
		return
	}
	if err := h.store.DeletePending(r.Context(), name, rev); err != nil {
		h.storeError(w, err)
		return
	}
	h.logWrite(id, "pending dropped", "", map[string]any{"name": name})
	reply(w, http.StatusOK, map[string]string{"dropped": name})
}
