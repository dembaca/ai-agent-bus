package presence

import (
	"bytes"
	"encoding/json"
	"errors"
	"regexp"
	"strings"
	"sync"
	"time"
)

// MaxTrusted is how many trusted humans an attestation holds.
const MaxTrusted = 32

var (
	// attestAnchorRE is the login service's anchor. It must stay equal to the
	// MCP server's natsbus.OWNER_RE and attest._ANCHOR, which parse the crown
	// record's candidate owners (the widest is in bridge-crown.jws).
	attestAnchorRE = regexp.MustCompile(`^[a-z0-9][a-z0-9._-]{0,63}$`)
	// attestNameRE is a human's name as the login service reads it.
	attestNameRE = regexp.MustCompile(`^[a-z][a-z0-9._-]{0,63}$`)
)

// Attestation is what the bridge keeps of the login service's attestation of
// one agent (presence.attest.<agent>.v1, written by services/auth
// internal/callout): whom it names as owner and as trusted humans, and the
// home it states.
type Attestation struct {
	Owner   string   // the owner's anchor
	Trusted []string // the trusted humans' anchors
	Home    string   // the home the login service stated
	HasHome bool     // false: an older login service stated none
	Exp     time.Time
}

// Names says whether anchor is the owner or one of the trusted humans.
func (a Attestation) Names(anchor string) bool {
	if anchor == a.Owner {
		return true
	}
	for _, t := range a.Trusted {
		if t == anchor {
			return true
		}
	}
	return false
}

type attestPerson struct {
	Anchor *string `json:"anchor"`
	Name   *string `json:"name"`
}

func (p *attestPerson) ok() bool {
	return p != nil && p.Anchor != nil && attestAnchorRE.MatchString(*p.Anchor) &&
		p.Name != nil && attestNameRE.MatchString(*p.Name)
}

// AttestAgent is the agent of presence.attest.<agent>.v1.
func AttestAgent(subject string) (agent string, ok bool) {
	parts := strings.Split(subject, ".")
	if len(parts) != 4 || parts[0] != "presence" || parts[1] != "attest" || parts[3] != "v1" ||
		!nameRE.MatchString(parts[2]) {
		return "", false
	}
	return parts[2], true
}

// DecodeAttestation reads an attestation body strictly (as the MCP's
// natsbus.decode_attestation): v 1, the agent of the subject, an owner and at
// most MaxTrusted trusted persons with well-formed anchors and names, cut a
// boolean, no other field, exp after iat. home may be absent.
func DecodeAttestation(agent string, body []byte) (Attestation, error) {
	var raw struct {
		V       *int            `json:"v"`
		Agent   *string         `json:"agent"`
		Home    *string         `json:"home"`
		Owner   *attestPerson   `json:"owner"`
		Trusted *[]attestPerson `json:"trusted"`
		Cut     *bool           `json:"cut"`
		Iat     *int64          `json:"iat"`
		Exp     *int64          `json:"exp"`
	}
	dec := json.NewDecoder(bytes.NewReader(body))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&raw); err != nil || dec.More() {
		return Attestation{}, errors.New("not an attestation v1")
	}
	switch {
	case raw.V == nil || *raw.V != 1:
		return Attestation{}, errors.New("v is not 1")
	case raw.Agent == nil || *raw.Agent != agent:
		return Attestation{}, errors.New("attestation of another agent")
	case !raw.Owner.ok():
		return Attestation{}, errors.New("owner has a bad anchor or name")
	case raw.Trusted == nil || len(*raw.Trusted) > MaxTrusted:
		return Attestation{}, errors.New("trusted is not a list of at most 32")
	case raw.Cut == nil:
		return Attestation{}, errors.New("cut is not a boolean")
	case raw.Home != nil && *raw.Home != "" && !channelRE.MatchString(*raw.Home):
		return Attestation{}, errors.New("home is no channel name")
	case raw.Iat == nil || raw.Exp == nil || *raw.Exp <= *raw.Iat:
		return Attestation{}, errors.New("exp is not after iat")
	}
	a := Attestation{Owner: *raw.Owner.Anchor, Trusted: []string{}, Exp: time.Unix(*raw.Exp, 0)}
	for i := range *raw.Trusted {
		t := &(*raw.Trusted)[i]
		if !t.ok() {
			return Attestation{}, errors.New("a trusted entry has a bad anchor or name")
		}
		a.Trusted = append(a.Trusted, *t.Anchor)
	}
	if raw.Home != nil {
		a.Home, a.HasHome = *raw.Home, true
	}
	return a, nil
}

// Attestations keeps, per agent, the newest attestation by stream sequence.
type Attestations struct {
	// Now is the server's time (Snapshot.ServerNow); a zero time (nothing seen
	// yet) makes every attestation stale.
	Now func() time.Time

	mu   sync.RWMutex
	m    map[string]attestEntry
	seen bool // a valid attestation was observed in this process
	read bool // the reader's first replay was read to its end
}

type attestEntry struct {
	a   Attestation
	seq uint64
}

// Observed keeps a for agent unless one of a later stream sequence is held.
func (s *Attestations) Observed(agent string, a Attestation, seq uint64) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.seen = true
	if s.m == nil {
		s.m = map[string]attestEntry{}
	}
	if old, ok := s.m[agent]; ok && old.seq >= seq {
		return
	}
	s.m[agent] = attestEntry{a, seq}
}

// Seen says whether a valid attestation was observed in this process: the
// login service writes records (the MCP server's natsbus.records_on). It never
// turns off again before a restart, so a missing or expired record never brings
// back the owner from the presence subject alone (fail closed, ADR-016).
func (s *Attestations) Seen() bool {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.seen
}

// CaughtUp marks the reader's first replay as read to its end.
func (s *Attestations) CaughtUp() {
	s.mu.Lock()
	s.read = true
	s.mu.Unlock()
}

// Unread marks the attestations unread, as Claims.Unread after a dropped
// connection: the crown records answer 503 until the reader's next caught-up
// point (an idle heartbeat with nothing lost, or a new consumer's replay), so a
// record first written during the outage is seen before the crown is named.
func (s *Attestations) Unread() {
	s.mu.Lock()
	s.read = false
	s.mu.Unlock()
}

// Read says whether the reader's replay was read to its end, and not marked
// unread since: before it, Seen may still turn true for the records the stream
// already holds.
func (s *Attestations) Read() bool {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.read
}

// Get is the agent's attestation, false when there is none or it expired
// by the server's time now (at its exp it is expired).
func (s *Attestations) Get(agent string) (Attestation, bool) {
	s.mu.RLock()
	e, ok := s.m[agent]
	s.mu.RUnlock()
	if !ok || s.Now == nil {
		return Attestation{}, false
	}
	now := s.Now()
	if now.IsZero() || !e.a.Exp.After(now) { // at exp it is expired, as natsbus.attestation_of
		return Attestation{}, false
	}
	return e.a, true
}
