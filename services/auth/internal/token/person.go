package token

import (
	"context"
	"errors"
	"slices"

	"github.com/golang-jwt/jwt/v5"
)

// The console's path (RT-6.43, the addition of 2026-11-25 to ADR-015): a
// person's access token from the console's own Keycloak client, checked
// against the realm like an agent's, but without the chat: a person's
// credential is named by the directory's anchor, never by a chat account.

// Client is the token's `azp`, read WITHOUT checking anything: it only
// chooses which path checks the token in full, an agent's or a person's.
// Malformed or without `azp`: "".
func Client(raw string) string {
	if len(raw) > MaxTokenBytes {
		return ""
	}
	claims := jwt.MapClaims{}
	if _, _, err := jwt.NewParser().ParseUnverified(raw, claims); err != nil {
		return ""
	}
	azp, _ := claims["azp"].(string)
	return azp
}

// VerifyRealm checks raw as Verify does (signature by the realm's JWKS,
// issuer, `exp`, `aud` naming Config.Audience, `azp` = Config.ClientID, an
// access token, no `aud` naming one of Config.OtherClients) and returns the identity
// with its `sub` and groups. The chat decides nothing here: Owner is the
// token's preferred_username, for the log, and only when the chat account of
// that name is proven to be the token's (OpenID or LDAP, as Verify proves
// it, RT-6.42 step 3) are ChatProven, ChatID and the proof set, so the login
// can store the binding; a lookup that fails, a mismatch or a name alone
// leave them unset and refuse nothing.
func (v *Verifier) VerifyRealm(ctx context.Context, raw string) (Identity, error) {
	if len(raw) > MaxTokenBytes {
		return Identity{}, ErrInvalid
	}
	claims := jwt.MapClaims{}
	if _, err := v.parser.ParseWithClaims(raw, claims, v.keyfunc(ctx)); err != nil {
		return Identity{}, classify(err, claims)
	}
	if typ, _ := claims["typ"].(string); typ != "Bearer" {
		return Identity{}, ErrTokenType
	}
	if azp, _ := claims["azp"].(string); azp != v.cfg.ClientID || v.namesOther(claims) {
		return Identity{}, ErrAudience
	}
	sub, _ := claims["sub"].(string)
	if sub == "" {
		return Identity{}, ErrIdentity
	}
	name, _ := claims["preferred_username"].(string)
	exp, _ := claims.GetExpirationTime() // required and checked by the parser
	id := Identity{Owner: name, Subject: sub, Groups: v.groups(claims), Expires: exp.Time, ID: jti(claims),
		Approver: v.inApproverGroup(claims), ApproverKnown: v.approverKnown(claims)}
	if t, _ := claims.GetIssuedAt(); t != nil {
		id.IssuedAt = t.Time
	}
	id.AuthTime = authTime(claims) // the answer right's window (RT-6.43 step 2, #628)
	id.OfflineAccess = hasRealmRole(claims, "offline_access")
	if name == "" {
		id.ChatErr = ErrIdentity
		return id, nil
	}
	u, err := v.chatAccount(ctx, name)
	if err != nil {
		id.ChatErr = err
		return id, nil
	}
	p, err := prove(u, sub, v.ldapID(claims))
	if err == nil && p.service != "" {
		id.ChatProven, id.ChatID, id.ChatAuthService, id.ChatAuthData = true, p.id, p.service, p.data
	}
	id.ChatErr = err
	if err == nil {
		id.ChatErr = v.bindingErr(ctx, sub, u)
	}
	return id, nil
}

// hasRealmRole: `realm_access.roles` is a list that holds role exactly; a
// missing or malformed claim holds nothing.
func hasRealmRole(claims jwt.MapClaims, role string) bool {
	access, _ := claims["realm_access"].(map[string]any)
	roles, _ := access["roles"].([]any)
	for _, r := range roles {
		if s, ok := r.(string); ok && s == role {
			return true
		}
	}
	return false
}

// bindingErr is the name binding's word on the pairing, as checkChat maps it.
func (v *Verifier) bindingErr(ctx context.Context, sub string, u User) error {
	err := v.cfg.Binding.Check(ctx, sub, u)
	switch {
	case err == nil:
		return nil
	case errors.Is(err, ErrBinding):
		return ErrBinding
	}
	return ErrDirectory
}

// namesOther: the token's `aud` names the other path's client.
func (v *Verifier) namesOther(claims jwt.MapClaims) bool {
	aud, _ := claims.GetAudience()
	for _, o := range v.cfg.OtherClients {
		if o != "" && slices.Contains(aud, o) {
			return true
		}
	}
	return false
}
