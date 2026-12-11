package core

import (
	"crypto/ed25519"
	"errors"
	"regexp"
	"time"
)

// The ask mode record's claims and signatures (ADR-005). The bridge's records
// package (services/bridge/internal/commands) signs it from the agent
// settings a home's owner sets in the console (ADR-029). The bus trusts the
// record, never the endpoint that serves it.
const (
	modeTyp = "mm-agent-mode+jwt"
	// ModeDirect: agents ask humans directly.
	ModeDirect = "direct"
	// ModeCoordinator: agents ask the coordinator first; approvals still go
	// to a human.
	ModeCoordinator = "coordinator"
	// ModeTTL is the lifetime of a mode record. Records are signed fresh for
	// each request, so this only bounds how long a copy stays valid.
	ModeTTL = time.Hour
)

var channelIDRE = regexp.MustCompile(`^[a-z0-9]{26}$`)

// ValidChannelID says whether id looks like a provider channel id (26
// lowercase alphanumerics, as Mattermost ids are).
func ValidChannelID(id string) bool { return channelIDRE.MatchString(id) }

// ModeClaims is the payload of a mode record. Field order is the wire order.
type ModeClaims struct {
	ChannelID string `json:"channel_id"`
	Mode      string `json:"mode"`
	SetBy     string `json:"set_by"`    // the setter's handle, lower case, without "@"
	SetByID   string `json:"set_by_id"` // the setter's provider user id
	SetAtMs   int64  `json:"set_at_ms"` // when the human set it, unix milliseconds
	Iat       int64  `json:"iat"`
	Exp       int64  `json:"exp"`
}

// SignMode stamps iat (now) and exp (now + ModeTTL) on c and returns the
// compact JWS.
func (a *Attestor) SignMode(c ModeClaims, now time.Time) (string, error) {
	c.Iat = now.Unix()
	c.Exp = now.Add(ModeTTL).Unix()
	return a.SignModeExact(c)
}

// SignModeExact signs c as it is.
func (a *Attestor) SignModeExact(c ModeClaims) (string, error) {
	return a.signJWS(modeTyp, c)
}

// VerifyMode checks the signature, header (typ mm-agent-mode+jwt) and expiry
// (at now) of a mode record against pub and returns its claims.
func VerifyMode(token string, pub ed25519.PublicKey, now time.Time) (ModeClaims, error) {
	var c ModeClaims
	if err := verifyJWS(token, modeTyp, pub, &c); err != nil {
		return c, err
	}
	if now.Unix() >= c.Exp {
		return c, errors.New("expired")
	}
	return c, nil
}
