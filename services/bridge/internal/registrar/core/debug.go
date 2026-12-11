package core

import (
	"crypto/ed25519"
	"errors"
	"time"
)

// The debug record's claims and signatures (ADR-010): which categories of its
// own decisions each agent's MCP server shows in the home, and until when. The
// bridge's records package (services/bridge/internal/commands) signs it from
// the agent settings a home's owner sets in the console (ADR-029). The bus
// trusts the record, never the endpoint that serves it, and counts it only
// when set_by_id is one of its own trusted humans.
const (
	debugTyp = "mm-agent-debug+jwt"
	// DebugTTL is the lifetime of a debug record's signature. Records are
	// signed fresh for each request, so this only bounds how long a copy stays
	// valid; the setting's own end is until_ms.
	DebugTTL = time.Hour
)

// DebugCategories are the debug categories in their canonical (wire) order.
var DebugCategories = []string{"wake", "identity", "sig", "asks", "calls", "props", "crown"}

// DebugClaims is the payload of a debug record. Field order is the wire order.
type DebugClaims struct {
	ChannelID  string   `json:"channel_id"`
	Categories []string `json:"categories"` // never empty, canonical order, no "full"
	SetBy      string   `json:"set_by"`     // handle of whoever gave the last command, lower case, without "@"
	SetByID    string   `json:"set_by_id"`  // their provider user id
	SetAtMs    int64    `json:"set_at_ms"`  // when the last command was given, unix milliseconds
	UntilMs    int64    `json:"until_ms"`   // when the setting ends, unix milliseconds
	Iat        int64    `json:"iat"`
	Exp        int64    `json:"exp"`
}

// SignDebug stamps iat (now) and exp (now + DebugTTL) on c and returns the
// compact JWS. exp is the signature's freshness, not the setting's end.
func (a *Attestor) SignDebug(c DebugClaims, now time.Time) (string, error) {
	c.Iat = now.Unix()
	c.Exp = now.Add(DebugTTL).Unix()
	return a.SignDebugExact(c)
}

// SignDebugExact signs c as it is.
func (a *Attestor) SignDebugExact(c DebugClaims) (string, error) {
	return a.signJWS(debugTyp, c)
}

// VerifyDebug checks the signature, header (typ mm-agent-debug+jwt) and
// expiry (at now) of a debug record against pub and returns its claims. It
// does not check until_ms: whether the setting still holds is the reader's.
func VerifyDebug(token string, pub ed25519.PublicKey, now time.Time) (DebugClaims, error) {
	var c DebugClaims
	if err := verifyJWS(token, debugTyp, pub, &c); err != nil {
		return c, err
	}
	if now.Unix() >= c.Exp {
		return c, errors.New("expired")
	}
	return c, nil
}
