package callout

import (
	"cmp"
	"errors"
	"fmt"
	"log/slog"
	"net/netip"
	"slices"
	"strings"
	"sync"
	"time"

	"golang.org/x/time/rate"
)

// The auth callout's limit per source (#652). NATS faces the internet, and
// every connect that reaches it becomes a callout request, so a flood of bad
// connects could fill the callout's slots and keep real agents out. Each
// request is checked against a token bucket of its source before the token,
// the chat or the directory is touched: a refusal costs the request's
// decryption and its server signature only.
//
// The source is the client's address as NATS hands it (client_info.host): an
// IPv4 address alone, an IPv6 address by its /64, since one host there holds
// a whole /64. Behind an HTTPS gateway every WebSocket login has the
// gateway's address (the TCP peer, #661), so those share one bucket; the
// addresses in Limit.Gateways get GatewayFactor times the rate and burst, and
// the gateway's own limit per source is the real guard there (RISK-26).

const (
	// DefaultCalloutRate and DefaultCalloutBurst bound one source: a host
	// with a few dozen sessions renews each every 15 minutes, far below.
	DefaultCalloutRate  = 1.0
	DefaultCalloutBurst = 30
	// FailureWeight is what a refused login costs its source in all: its
	// request's one token and this many less one more, so a source that only
	// fails gets about one try per FailureWeight seconds once its burst is
	// spent.
	FailureWeight = 10
	// GatewayFactor multiplies rate and burst for a configured gateway.
	GatewayFactor = 20
	// maxSources bounds the buckets kept, as the admin API's maxLimiters;
	// evictBatch go at once when it is reached (evict).
	maxSources = 10000
	evictBatch = maxSources / 10
	// limitLogEvery: at most one info line per source and this interval.
	limitLogEvery = time.Minute
)

// ErrTooMany is the answer to a source over its limit.
var ErrTooMany = errors.New("too many logins from this address, try again later")

// Limit configures the callout's limit per source.
type Limit struct {
	// Rate is the tokens a source gains per second; 0 after Off.
	Rate float64
	// Burst is the most tokens a source holds.
	Burst int
	// Off turns the limit off (CB_AUTH_CALLOUT_RATE=0).
	Off bool
	// Gateways are the addresses that carry many clients (an HTTPS
	// gateway in front of the WebSocket listener, a known NAT).
	Gateways []netip.Prefix
}

func (l Limit) withDefaults() Limit {
	if l.Off {
		return l
	}
	if l.Rate == 0 {
		l.Rate = DefaultCalloutRate
	}
	if l.Burst == 0 {
		l.Burst = DefaultCalloutBurst
	}
	return l
}

func (l Limit) check() error {
	if l.Off {
		return nil
	}
	if l.Rate < 0 || l.Burst < 1 {
		return fmt.Errorf("callout: the limit per source needs a rate above 0 and a burst of at least 1, got %v and %d", l.Rate, l.Burst)
	}
	return nil
}

// ParseGateways reads CB_AUTH_CALLOUT_GATEWAYS: IP addresses and CIDR
// prefixes, comma-separated. Any other entry is an error, never skipped.
func ParseGateways(v string) ([]netip.Prefix, error) {
	var out []netip.Prefix
	for raw := range strings.SplitSeq(v, ",") {
		raw = strings.TrimSpace(raw)
		if raw == "" {
			continue
		}
		if p, err := netip.ParsePrefix(raw); err == nil {
			out = append(out, p.Masked())
			continue
		}
		a, err := netip.ParseAddr(raw)
		if err != nil {
			return nil, fmt.Errorf("%q is no IP address or CIDR prefix", raw)
		}
		a = a.Unmap()
		out = append(out, netip.PrefixFrom(a, a.BitLen()))
	}
	return out, nil
}

// sourceKey is the bucket a client address counts against: an IPv4 address
// alone, an IPv6 address by its /64; what is no address counts as itself.
func sourceKey(host string) (string, netip.Addr) {
	a, err := netip.ParseAddr(strings.Trim(strings.TrimSpace(host), "[]"))
	if err != nil {
		return host, netip.Addr{}
	}
	a = a.Unmap().WithZone("")
	if a.Is4() {
		return a.String(), a
	}
	return netip.PrefixFrom(a, 64).Masked().String(), a
}

type bucket struct {
	l       *rate.Limiter
	last    time.Time // the last request: the oldest is evicted first
	refused int       // refusals since the last info line
	logged  time.Time // the last info line
}

// sources holds one bucket per source. The configured gateways' buckets are
// kept apart and never evicted; the others are bounded by maxSources.
type sources struct {
	mu       sync.Mutex
	cfg      Limit
	log      *slog.Logger
	by       map[string]*bucket
	gateways map[string]*bucket
}

func newSources(cfg Limit, log *slog.Logger) *sources {
	return &sources{cfg: cfg, log: log, by: map[string]*bucket{}, gateways: map[string]*bucket{}}
}

func (s *sources) gateway(a netip.Addr) bool {
	if !a.IsValid() {
		return false
	}
	for _, p := range s.cfg.Gateways {
		if p.Contains(a) {
			return true
		}
	}
	return false
}

// get returns the bucket of key, made when missing. Under s.mu.
func (s *sources) get(key string, a netip.Addr, now time.Time) *bucket {
	// A gateway is its own address, never its /64. A gateway prefix wide
	// enough to hold maxSources addresses gets no more gateway buckets past
	// that: its further addresses count as ordinary sources, so the kept
	// buckets stay bounded whatever the operator lists.
	if gw := a.String(); s.gateway(a) && (s.gateways[gw] != nil || len(s.gateways) < maxSources) {
		key = gw
		if src, ok := s.gateways[key]; ok {
			return src
		}
		src := &bucket{l: rate.NewLimiter(rate.Limit(s.cfg.Rate*GatewayFactor), s.cfg.Burst*GatewayFactor)}
		s.gateways[key] = src
		return src
	}
	if src, ok := s.by[key]; ok {
		return src
	}
	if len(s.by) >= maxSources {
		s.evict(now)
	}
	src := &bucket{l: rate.NewLimiter(rate.Limit(s.cfg.Rate), s.cfg.Burst)}
	s.by[key] = src
	return src
}

// evict makes room for evictBatch buckets: those with the most tokens go
// first (a full one holds nothing a new one would not; ties: the one used
// longest ago), so a source in debt is the last to go and a spray of new
// addresses never wipes a flooder's debt. Never all at once; in batches, so a
// spray costs one sort per evictBatch new addresses.
func (s *sources) evict(now time.Time) {
	type entry struct {
		key    string
		tokens float64
		last   time.Time
	}
	all := make([]entry, 0, len(s.by))
	for k, src := range s.by {
		all = append(all, entry{k, src.l.TokensAt(now), src.last})
	}
	slices.SortFunc(all, func(a, b entry) int {
		if c := cmp.Compare(b.tokens, a.tokens); c != 0 {
			return c
		}
		return a.last.Compare(b.last)
	})
	for _, e := range all[:min(evictBatch, len(all))] {
		delete(s.by, e.key)
	}
}

// admit takes one token from host's bucket; false: refused, and logged once
// per source and limitLogEvery at info, else at debug.
func (s *sources) admit(host string, now time.Time) bool {
	if s.cfg.Off {
		return true
	}
	key, a := sourceKey(host)
	s.mu.Lock()
	defer s.mu.Unlock()
	src := s.get(key, a, now)
	src.last = now
	if src.l.AllowN(now, 1) {
		return true
	}
	src.refused++
	if now.Sub(src.logged) >= limitLogEvery {
		s.log.Info("auth callout", "event", "refused", "reason", "rate limit per source", "source", key,
			"refused", src.refused)
		src.refused, src.logged = 0, now
	} else {
		s.log.Debug("auth callout", "event", "refused", "reason", "rate limit per source", "source", key)
	}
	return false
}

// failed charges a refused login the rest of FailureWeight; the bucket may
// go below zero, so the source waits that much longer.
func (s *sources) failed(host string, now time.Time) {
	if s.cfg.Off {
		return
	}
	key, a := sourceKey(host)
	s.mu.Lock()
	defer s.mu.Unlock()
	src := s.get(key, a, now)
	n := min(FailureWeight-1, src.l.Burst())
	src.l.ReserveN(now, n) // not cancelled: the debt is the weight
}
