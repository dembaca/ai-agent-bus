package core

import (
	"crypto/ed25519"
	"errors"
	"time"
)

// The crown record (RT-6.26, RT-6.38): the bridge says, signed with its
// records key, who may hold the crown of a home it bridges over NATS by the
// claims: the ordered candidates, to which each reading session applies the
// home's own standing rule with its own trust list (the rule depends on it, so
// the bridge keeps no second copy of it; the owner's decision of 2026-11-29,
// ADR-014). So a session with a mandate for that home's coordinator can check
// who that is without a bot and without Mattermost. It is signed fresh for
// each request from the bridge's current view; the crown moves, so a copy
// lives only CrownTTL.
const (
	// crownTyp is versioned: the first form (mm-agent-crown+jwt) named one
	// holder; a reader of it refuses this list instead of misreading it.
	crownTyp = "mm-agent-crown2+jwt"
	// CrownTTL is the lifetime of a crown record.
	CrownTTL = 120 * time.Second
)

// MaxCrownCandidates caps a crown record's candidates: presence.MaxCandidates
// and the MCP server's attest.CROWN_MAX_CANDIDATES are the same number.
const MaxCrownCandidates = 16

// CrownCandidate is one candidate of a crown record. Field order is the wire order.
type CrownCandidate struct {
	Name    string `json:"name"`     // its NATS name
	Owner   string `json:"owner"`    // its owner anchor from its presence, "" for none provable
	SinceMs int64  `json:"since_ms"` // its claim time (its latest claim), unix ms
}

// CrownClaims is the payload of a crown record. Field order is the wire order.
type CrownClaims struct {
	ChannelID string `json:"channel_id"` // the home's Mattermost channel id
	Home      string `json:"home"`       // the home's channel name, lower case
	// Candidates are the qualified claimants in the RT-6.38 order (claim time,
	// stream sequence, name), at most MaxCrownCandidates; empty: nobody.
	Candidates []CrownCandidate `json:"candidates"`
	Truncated  bool             `json:"truncated"` // more than MaxCrownCandidates qualified
	Iat        int64            `json:"iat"`
	Exp        int64            `json:"exp"`
}

// SignCrown stamps iat (now) and exp (now + CrownTTL) on c and returns the
// compact JWS. No candidates are written as [], never null.
func (a *Attestor) SignCrown(c CrownClaims, now time.Time) (string, error) {
	if len(c.Candidates) > MaxCrownCandidates {
		return "", errors.New("too many crown candidates")
	}
	if c.Candidates == nil {
		c.Candidates = []CrownCandidate{}
	}
	c.Iat = now.Unix()
	c.Exp = now.Add(CrownTTL).Unix()
	return a.signJWS(crownTyp, c)
}

// VerifyCrown checks the signature, header (typ mm-agent-crown2+jwt) and expiry
// (at now) of a crown record against pub and returns its claims.
func VerifyCrown(token string, pub ed25519.PublicKey, now time.Time) (CrownClaims, error) {
	var c CrownClaims
	if err := verifyJWS(token, crownTyp, pub, &c); err != nil {
		return c, err
	}
	if now.Unix() >= c.Exp {
		return c, errors.New("expired")
	}
	return c, nil
}
