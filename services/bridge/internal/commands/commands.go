// Package commands serves the bridge's signed records on its main listener: a
// home's ask mode, mandate and debug setting, signed from the agent settings
// the login service writes into the home's record (ADR-029; RT-6.25, RT-6.26,
// RT-6.31), and the crown records (RT-6.26, RT-6.38). The slash commands that
// set them before are gone, and so is their listener: a home's owner sets
// them in the console, an administrator on `authd dir`.
//
// The HTTP behavior of the reads is the registrar's: the same routes, the same
// bodies, 120 reads a minute per read route and client.
package commands

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"net/netip"
	"strings"
	"sync"
	"time"

	"github.com/dembaca/choirbus/services/bridge/internal/homes"
	"github.com/dembaca/choirbus/services/bridge/internal/registrar/core"
)

// readRatePerMin is each read route's own bucket, so agents polling one
// record never starve another.
const readRatePerMin = 120

// Settings are the homes' agent settings (homes.Set): those of the carried
// home whose Mattermost channel is chatID, and a home's channel by its name
// (the mandate names the home whose 👑 holds it).
type Settings interface {
	AgentsOf(ctx context.Context, chatID string) (home string, a *homes.Agents, err error)
	KnownChannel(ctx context.Context, name string) (string, error)
	// Has says the bridge carries the home: a mandate names only such a one.
	Has(name string) bool
}

// Config is what the records need: the signing key and the homes' settings.
type Config struct {
	Attestor *core.Attestor
	// Homes are the settings the records are signed from; nil serves none.
	Homes Settings
	// TrustedProxies are the addresses (IPs or CIDRs) whose X-Forwarded-For is
	// read: only a request from one of them names a client there.
	TrustedProxies []string
	Log            *slog.Logger
	// Now is time.Now in production; the tests fix it.
	Now func() time.Time
}

// Server is the read records on the bridge's main listener.
type Server struct {
	att   *core.Attestor
	homes Settings
	log   *slog.Logger
	now   func() time.Time
	// trustedProxies are the configured proxies; the header counts only from
	// one of them.
	trustedProxies []netip.Prefix
	modeRate       *limiter
	mandateRate    *limiter
	debugRate      *limiter
	crownRate      *limiter
	// crowns is the bridge's view of its homes' crowns; nil serves none (404).
	crowns CrownSource
}

// New builds the records; it refuses a missing key, without which no record
// can be signed.
func New(cfg Config) (*Server, error) {
	if cfg.Attestor == nil {
		return nil, errors.New("commands: no signing key")
	}
	log := cfg.Log
	if log == nil {
		log = slog.Default()
	}
	now := cfg.Now
	if now == nil {
		now = time.Now
	}
	proxies, err := parseProxies(cfg.TrustedProxies)
	if err != nil {
		return nil, err
	}
	s := &Server{att: cfg.Attestor, homes: cfg.Homes, log: log, now: now, trustedProxies: proxies,
		modeRate: newLimiter(readRatePerMin), mandateRate: newLimiter(readRatePerMin),
		debugRate: newLimiter(readRatePerMin), crownRate: newLimiter(readRatePerMin)}
	for _, l := range []*limiter{s.modeRate, s.mandateRate, s.debugRate, s.crownRate} {
		l.now = now
	}
	return s, nil
}

// Reads adds the public record routes to the bridge's main listener: one record
// per channel, signed fresh for each request.
func (s *Server) Reads(mux *http.ServeMux) {
	mux.HandleFunc("GET /register/v1/modes/{channel_id}", s.handleMode)
	mux.HandleFunc("GET /register/v1/mandates/{channel_id}", s.handleMandate)
	mux.HandleFunc("GET /register/v1/debug/{channel_id}", s.handleDebug)
	mux.HandleFunc("GET /register/v1/crowns/{channel_id}", s.handleCrown)
}

// handleMode publishes a home's ask mode as a signed record.
func (s *Server) handleMode(w http.ResponseWriter, r *http.Request) {
	s.record(w, r, s.modeRate, s.ModeRecord, core.ErrNoMode, "no mode set", "sign mode record")
}

// handleMandate publishes a home's mandate as a signed record.
func (s *Server) handleMandate(w http.ResponseWriter, r *http.Request) {
	s.record(w, r, s.mandateRate, s.MandateRecord, core.ErrNoMandate, "no mandate set", "sign mandate record")
}

// handleDebug publishes a home's debug setting as a signed record; both no
// setting and an ended one are 404.
func (s *Server) handleDebug(w http.ResponseWriter, r *http.Request) {
	s.record(w, r, s.debugRate, s.DebugRecord, core.ErrNoDebug, "no debug set", "sign debug record")
}

// agents are the settings of the carried home whose channel is id; nil when
// it has none or no carried home has that channel, errNotYet while a home's
// channel cannot be checked.
func (s *Server) agents(ctx context.Context, id string) (*homes.Agents, error) {
	if !core.ValidChannelID(id) {
		return nil, fmt.Errorf("%w: invalid channel id", core.ErrBadRequest)
	}
	if s.homes == nil {
		return nil, nil
	}
	_, a, err := s.homes.AgentsOf(ctx, id)
	if err != nil {
		s.log.Warn("records: a home's channel is not checked yet", "channel", id, "error", err)
		return nil, errNotYet
	}
	return a, nil
}

// setBy and setByID name the setter as the hosts read them: the username in
// lower case, and the person over the bus by their anchor (`hu:<anchor>`,
// RT-6.42), whom a host follows only when it is one of its trusted humans.
func setBy(p homes.Setter) string   { return strings.ToLower(p.By) }
func setByID(p homes.Setter) string { return "hu:" + p.ByAnchor }

// ModeRecord is the signed record of the ask mode of the home whose channel
// is id: ErrBadRequest for an invalid id, ErrNoMode when none is set.
func (s *Server) ModeRecord(ctx context.Context, id string) (string, error) {
	a, err := s.agents(ctx, id)
	if err != nil {
		return "", err
	}
	if a == nil || a.AskMode == nil {
		return "", core.ErrNoMode
	}
	m := a.AskMode
	return s.att.SignMode(core.ModeClaims{ChannelID: id, Mode: m.Mode, SetBy: setBy(m.Setter),
		SetByID: setByID(m.Setter), SetAtMs: m.At}, s.now())
}

// MandateRecord is the signed record of the mandate of the home whose channel
// is id, naming the channel of the home whose 👑 holds it: ErrNoMandate when
// none is set, or that home is not carried (halted, retired, unbound, or
// none: the login service refuses such a name, a later act may make it so)
// or its channel is not known. The record never names a channel the bridge
// does not carry (RT-6.26 step 8).
func (s *Server) MandateRecord(ctx context.Context, id string) (string, error) {
	a, err := s.agents(ctx, id)
	if err != nil {
		return "", err
	}
	if a == nil || a.Mandate == nil {
		return "", core.ErrNoMandate
	}
	m := a.Mandate
	if !s.homes.Has(m.Home) {
		s.log.Warn("records: the mandate's home is not carried; no mandate is served", "channel", id, "home", m.Home)
		return "", core.ErrNoMandate
	}
	home, err := s.homes.KnownChannel(ctx, m.Home)
	if err != nil {
		s.log.Warn("records: the mandate's home is not checked yet", "home", m.Home, "error", err)
		return "", errNotYet
	}
	if home == "" {
		s.log.Warn("records: the mandate's home has no Mattermost channel the bridge knows; no mandate is served",
			"channel", id, "home", m.Home)
		return "", core.ErrNoMandate
	}
	return s.att.SignMandate(core.MandateClaims{ChannelID: id, Home: home, HomeName: m.Home,
		SetBy: setBy(m.Setter), SetByID: setByID(m.Setter), SetAtMs: m.At, Until: m.Until, Note: m.Note}, s.now())
}

// DebugRecord is the signed record of the debug setting of the home whose
// channel is id: ErrNoDebug when none is set or it ended.
func (s *Server) DebugRecord(ctx context.Context, id string) (string, error) {
	a, err := s.agents(ctx, id)
	if err != nil {
		return "", err
	}
	now := s.now()
	if a == nil || a.Debug == nil || now.UnixMilli() >= a.Debug.UntilMs {
		return "", core.ErrNoDebug
	}
	d := a.Debug
	return s.att.SignDebug(core.DebugClaims{ChannelID: id, Categories: d.Categories, SetBy: setBy(d.Setter),
		SetByID: setByID(d.Setter), SetAtMs: d.At, UntilMs: d.UntilMs}, now)
}

// record is one read route: its own bucket, its record, the registrar's exact
// bodies.
func (s *Server) record(w http.ResponseWriter, r *http.Request, rate *limiter,
	sign func(context.Context, string) (string, error), none error, noneMsg, logMsg string) {
	if !rate.allow(s.clientIP(r)) {
		http.Error(w, "rate limit", http.StatusTooManyRequests)
		return
	}
	rec, err := sign(r.Context(), r.PathValue("channel_id"))
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	switch {
	case errors.Is(err, core.ErrBadRequest):
		w.WriteHeader(http.StatusBadRequest)
		_ = json.NewEncoder(w).Encode(map[string]string{"error": "invalid channel id"})
	case errors.Is(err, none):
		w.WriteHeader(http.StatusNotFound)
		_ = json.NewEncoder(w).Encode(map[string]string{"error": noneMsg})
	case errors.Is(err, errNotYet):
		w.WriteHeader(http.StatusServiceUnavailable)
		_ = json.NewEncoder(w).Encode(map[string]string{"error": "not known yet"})
	case err != nil:
		s.log.Error(logMsg, "err", err)
		w.WriteHeader(http.StatusInternalServerError)
		_ = json.NewEncoder(w).Encode(map[string]string{"error": "internal error"})
	default:
		_ = json.NewEncoder(w).Encode(map[string]string{"record": rec})
	}
}

// clientIP is the address the read buckets count: the connection's peer, or,
// when that peer is a configured trusted proxy, the client it names in
// X-Forwarded-For. The header is walked from the right, past further trusted
// proxies, and the first address that is not one counts; an entry that is not
// an IP, or a chain of nothing but proxies, falls back to the peer (never to a
// header a stranger wrote).
func (s *Server) clientIP(r *http.Request) string {
	return clientIPOf(r, s.trustedProxies)
}

// ReadLimit wraps a public read route in a bucket of its own (120 a minute),
// keyed like the records' reads. It is for the release record, which the
// bridge serves beside the commands but does not own.
func ReadLimit(h http.Handler, proxies []string) (http.Handler, error) {
	p, err := parseProxies(proxies)
	if err != nil {
		return nil, err
	}
	rate := newLimiter(readRatePerMin)
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !rate.allow(clientIPOf(r, p)) {
			http.Error(w, "rate limit", http.StatusTooManyRequests)
			return
		}
		h.ServeHTTP(w, r)
	}), nil
}

// clientIPOf is clientIP over an explicit proxy list.
func clientIPOf(r *http.Request, proxies []netip.Prefix) string {
	peer := r.RemoteAddr
	if host, _, err := net.SplitHostPort(r.RemoteAddr); err == nil && host != "" {
		peer = host
	}
	ip, err := netip.ParseAddr(peer)
	if err != nil || !trusted(proxies, ip) {
		return peer
	}
	var entries []string
	for _, h := range r.Header.Values("X-Forwarded-For") {
		entries = append(entries, strings.Split(h, ",")...)
	}
	for i := len(entries) - 1; i >= 0; i-- {
		entry, err := netip.ParseAddr(strings.TrimSpace(entries[i]))
		if err != nil {
			return peer
		}
		if trusted(proxies, entry) {
			continue
		}
		return entry.String()
	}
	return peer
}

// trusted says whether addr is one of the configured proxies.
func trusted(proxies []netip.Prefix, addr netip.Addr) bool {
	for _, p := range proxies {
		if p.Contains(addr) {
			return true
		}
	}
	return false
}

// parseProxies reads the configured proxy addresses: an IP is a /32 or /128,
// anything else must be a CIDR. An empty list trusts nothing.
func parseProxies(list []string) ([]netip.Prefix, error) {
	var out []netip.Prefix
	for _, raw := range list {
		raw = strings.TrimSpace(raw)
		if raw == "" {
			continue
		}
		if ip, err := netip.ParseAddr(raw); err == nil {
			bits := 128
			if ip.Is4() {
				bits = 32
			}
			out = append(out, netip.PrefixFrom(ip, bits))
			continue
		}
		p, err := netip.ParsePrefix(raw)
		if err != nil {
			return nil, fmt.Errorf("commands: %q is no IP or CIDR of a trusted proxy", raw)
		}
		out = append(out, p.Masked())
	}
	return out, nil
}

// limiter is a sliding window of one minute over a key.
type limiter struct {
	perMin int
	// now is time.Now; a test fixes it.
	now  func() time.Time
	mu   sync.Mutex
	hits map[string][]time.Time
	// swept is when keys without a hit in the last minute were last dropped.
	swept time.Time
}

func newLimiter(perMin int) *limiter {
	return &limiter{perMin: perMin, now: time.Now, hits: map[string][]time.Time{}}
}

func (l *limiter) allow(ip string) bool {
	l.mu.Lock()
	defer l.mu.Unlock()
	now := l.now()
	cut := now.Add(-time.Minute)
	// A key that stays quiet for a minute holds nothing; without this sweep the
	// map would keep every address ever seen.
	if now.Sub(l.swept) >= time.Minute {
		// A new map, because a Go map keeps its table size after deletes: a
		// flood of distinct addresses would leave the memory at its peak.
		fresh := make(map[string][]time.Time, len(l.hits))
		for k, ts := range l.hits {
			if len(ts) > 0 && ts[len(ts)-1].After(cut) {
				fresh[k] = ts
			}
		}
		l.hits = fresh
		l.swept = now
	}
	var kept []time.Time
	for _, t := range l.hits[ip] {
		if t.After(cut) {
			kept = append(kept, t)
		}
	}
	if len(kept) >= l.perMin {
		l.hits[ip] = kept
		return false
	}
	l.hits[ip] = append(kept, now)
	return true
}
