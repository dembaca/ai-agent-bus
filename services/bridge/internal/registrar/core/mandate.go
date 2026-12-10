package core

import (
	"crypto/ed25519"
	"errors"
	"time"
)

// The mandate record's claims and signatures: the coordinator of one home
// gives tasks and priorities for the agents of another. The bridge's records
// package (services/bridge/internal/commands) signs it from the agent
// settings a home's owner sets in the console (ADR-029). The bus trusts the
// record, never the endpoint that serves it.
const (
	mandateTyp = "mm-agent-mandate+jwt"
	// MandateTTL is the lifetime of a mandate record. Records are signed fresh
	// for each request, so this only bounds how long a copy stays valid.
	MandateTTL = time.Hour
	// MandateNoteMax is the longest note, in characters.
	MandateNoteMax = 200
)

// MandateClaims is the payload of a mandate record. Field order is the wire
// order.
type MandateClaims struct {
	ChannelID string `json:"channel_id"` // the channel the command was typed in
	Home      string `json:"home"`       // channel id of the named home, whose coordinator holds the mandate
	// HomeName is the named home's channel name, lower case, without "~": with
	// it a session finds that home's crown record without a bot (RT-6.26). It
	// follows home so a reader that knows only the old claims reads them as
	// before; empty only in a record signed from claims that lack it.
	HomeName string `json:"home_name,omitempty"`
	SetBy    string `json:"set_by"`    // the setter's handle, lower case, without "@"
	SetByID  string `json:"set_by_id"` // the setter's provider user id
	SetAtMs  int64  `json:"set_at_ms"` // when the human set it, unix milliseconds
	Until    string `json:"until"`     // YYYY-MM-DD, "" when none
	Note     string `json:"note"`      // free text, may be empty
	Iat      int64  `json:"iat"`
	Exp      int64  `json:"exp"`
}

// SignMandate stamps iat (now) and exp (now + MandateTTL) on c and returns
// the compact JWS.
func (a *Attestor) SignMandate(c MandateClaims, now time.Time) (string, error) {
	c.Iat = now.Unix()
	c.Exp = now.Add(MandateTTL).Unix()
	return a.SignMandateExact(c)
}

// SignMandateExact signs c as it is.
func (a *Attestor) SignMandateExact(c MandateClaims) (string, error) {
	return a.signJWS(mandateTyp, c)
}

// VerifyMandate checks the signature, header (typ mm-agent-mandate+jwt) and
// expiry (at now) of a mandate record against pub and returns its claims.
func VerifyMandate(token string, pub ed25519.PublicKey, now time.Time) (MandateClaims, error) {
	var c MandateClaims
	if err := verifyJWS(token, mandateTyp, pub, &c); err != nil {
		return c, err
	}
	if now.Unix() >= c.Exp {
		return c, errors.New("expired")
	}
	return c, nil
}
