package core

import (
	"crypto/ed25519"
	"errors"
	"time"
)

// The crown record (RT-6.26, RT-6.38): the bridge says, signed with its
// records key, who holds the crown of a home it bridges over NATS by the
// claims, so a session with a mandate for that home's coordinator can check
// who that is without a bot and without Mattermost. It is signed fresh for
// each request from the bridge's current view; the crown moves, so a copy
// lives only CrownTTL.
const (
	crownTyp = "mm-agent-crown+jwt"
	// CrownTTL is the lifetime of a crown record.
	CrownTTL = 120 * time.Second
)

// CrownClaims is the payload of a crown record. Field order is the wire order.
type CrownClaims struct {
	ChannelID string `json:"channel_id"` // the home's Mattermost channel id
	Home      string `json:"home"`       // the home's channel name, lower case
	Holder    string `json:"holder"`     // the holder's NATS name, "" when nobody holds it
	Owner     string `json:"owner"`      // the holder's owner anchor from its presence, "" when nobody
	SinceMs   int64  `json:"since_ms"`   // the holder's claim time (its latest claim), unix ms; 0 when nobody
	Iat       int64  `json:"iat"`
	Exp       int64  `json:"exp"`
}

// SignCrown stamps iat (now) and exp (now + CrownTTL) on c and returns the
// compact JWS.
func (a *Attestor) SignCrown(c CrownClaims, now time.Time) (string, error) {
	c.Iat = now.Unix()
	c.Exp = now.Add(CrownTTL).Unix()
	return a.signJWS(crownTyp, c)
}

// VerifyCrown checks the signature, header (typ mm-agent-crown+jwt) and expiry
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
