// Package token checks the Keycloak access token an agent presents when it
// connects (ADR-014, point 6): signature and lifetime against the realm's
// JWKS, `aud` and `azp` for the bus's client, the owner from
// `preferred_username` bound to `sub`, that owner checked against the chat
// (and the chat account proven to be the token's identity, over OpenID Connect
// or LDAP, RT-6.42 step 3), and membership in the approvers' group.
//
// The package never logs; errors carry only the reason, never the token, a
// key id from it or the chat's own error text. Failed JWKS fetches go to
// Config.KeyFetchError.
package token

import (
	"context"
	"errors"
	"slices"
	"strings"
	"time"

	"github.com/MicahParks/keyfunc/v3"
	"github.com/golang-jwt/jwt/v5"
)

// MaxTokenBytes bounds a token before it is parsed. Keycloak's access tokens
// are a few KiB; group lists make them grow, not to this.
const MaxTokenBytes = 16 << 10

// Why a token was refused. Verify returns exactly one of them.
var (
	// ErrInvalid: too long, malformed, unsigned, a refused signing method, a
	// bad signature, no or an unknown key id, or not yet valid.
	ErrInvalid = errors.New("token invalid")
	// ErrExpired: `exp` has passed (beyond the leeway) or is missing.
	ErrExpired = errors.New("token expired")
	// ErrIssuer: `iss` is not the realm, or missing.
	ErrIssuer = errors.New("token from another issuer")
	// ErrAudience: `aud` lacks the bus's audience, or `azp` is another client.
	ErrAudience = errors.New("token for another client")
	// ErrTokenType: not an access token (`typ` is not "Bearer").
	ErrTokenType = errors.New("not an access token")
	// ErrIdentity: `sub` or `preferred_username` is missing.
	ErrIdentity = errors.New("token without an identity")
	// ErrDirectory: the directory (the channel record, the anchor, the account
	// index) could not be read or written; try again later.
	ErrDirectory = errors.New("directory lookup failed")
)

// Identity is the human a valid token stands for.
type Identity struct {
	// Owner is `preferred_username`, which is the chat username.
	Owner string
	// Subject is the token's `sub`.
	Subject string
	// ID is the token's `jti`, for the audit log; empty when it has none.
	ID string
	// SID is the token's `sid`, the Keycloak session it belongs to (RT-6.34, #154
	// step 3): the login service watches where it is used from and refuses a
	// concurrent use; it ends no session (no Keycloak admin right). Empty when the
	// token names none.
	SID string
	// Approver is true when the token lists the approvers' group. It is the
	// upper bound only: the session's trusted list selects within it.
	Approver bool
	// ApproverKnown is true when Approver says something: the verifier has an
	// approvers' group (Config.ApproverGroup) and the token carries the group
	// claim (Config.ApproverClaim) as a list. A token without it says nothing
	// about the group, so a login must not lower a stored flag by it (#266).
	ApproverKnown bool
	// Groups are all strings of the group claim (Config.ApproverClaim).
	Groups []string
	// Expires is the token's `exp`. This service checks a token only up to
	// then; it learns of no revocation before it.
	Expires time.Time
	// LDAPID is the token's LDAP id claim (Config.LDAPIDClaim), "" when it has
	// none: the bridge proves a Mattermost account that logs in over LDAP by it
	// (ADR-032 point 4, RT-6.42 step 3).
	LDAPID string
	// IssuedAt is the token's `iat` (zero when it has none): the identity
	// record carries it, and never goes back to an older one (RT-6.42).
	IssuedAt time.Time
	// AuthTime is the token's `auth_time`, when the person last signed in at
	// Keycloak (a refresh keeps it); zero when the token has none, or none as
	// a positive number. Set by VerifyRealm only: a person's credential carries
	// the answer right only within callout.AnswerLoginWindow of it (RT-6.43
	// step 2, #628), and a zero one never does.
	AuthTime time.Time
	// OfflineAccess is, from VerifyRealm only, whether the token's
	// `realm_access.roles` lists the realm role `offline_access`, which the
	// agents' device flow asks for (RT-6.34): the admin API's person routes
	// refuse a console token without it (RT-6.50 step 1). Keycloak writes the
	// claim only through the client's `roles` scope, so a console client
	// without that scope reads as no role: refused, never passed.
	OfflineAccess bool
}

// Verifier checks tokens. It is safe for concurrent use.
type Verifier struct {
	cfg    Config
	keys   keyfunc.Keyfunc
	parser *jwt.Parser
}

// New returns a verifier; ctx ends its JWKS refresh in the background.
func New(ctx context.Context, cfg Config) (*Verifier, error) {
	cfg, err := cfg.withDefaults()
	if err != nil {
		return nil, errors.Join(errors.New("token"), err)
	}
	keys, err := newKeys(ctx, cfg)
	if err != nil {
		return nil, errors.Join(errors.New("token: JWKS"), err)
	}
	parser := jwt.NewParser(
		jwt.WithValidMethods(cfg.Algorithms),
		jwt.WithIssuer(cfg.Issuer),
		jwt.WithAudience(cfg.Audience),
		jwt.WithExpirationRequired(),
		jwt.WithIssuedAt(),
		jwt.WithLeeway(cfg.Leeway),
	)
	return &Verifier{cfg: cfg, keys: keys, parser: parser}, nil
}

// Verify checks raw and returns the human it stands for.
func (v *Verifier) Verify(ctx context.Context, raw string) (Identity, error) {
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
	owner, _ := claims["preferred_username"].(string)
	if sub == "" || owner == "" {
		return Identity{}, ErrIdentity
	}
	exp, _ := claims.GetExpirationTime() // required and checked by the parser
	var iat time.Time
	if t, _ := claims.GetIssuedAt(); t != nil {
		iat = t.Time
	}
	return Identity{
		Owner:         owner,
		Subject:       sub,
		Approver:      v.inApproverGroup(claims),
		ApproverKnown: v.approverKnown(claims),
		Groups:        v.groups(claims),
		Expires:       exp.Time,
		ID:            jti(claims),
		SID:           sid(claims),
		LDAPID:        v.ldapID(claims),
		IssuedAt:      iat,
	}, nil
}

// maxLDAPID bounds the LDAP id claim: an LDAP entry's id is a UUID or a
// short string, and the record carries it on the bus.
const maxLDAPID = 256

// ldapID is the token's LDAP id claim, "" when it is missing, no string or
// longer than maxLDAPID: then there is no LDAP proof.
func (v *Verifier) ldapID(claims jwt.MapClaims) string {
	s, _ := claims[v.cfg.LDAPIDClaim].(string)
	if len(s) > maxLDAPID {
		return ""
	}
	return s
}

// keyfunc demands a key id: without one, the JWT library would try every key
// of the realm.
func (v *Verifier) keyfunc(ctx context.Context) jwt.Keyfunc {
	keys := v.keys.KeyfuncCtx(ctx)
	return func(t *jwt.Token) (any, error) {
		if kid, _ := t.Header["kid"].(string); kid == "" {
			return nil, ErrInvalid
		}
		return keys(t)
	}
}

// approverKnown: the token can say whether its identity is an approver (an
// approvers' group is set, and the group claim is a list).
func (v *Verifier) approverKnown(claims jwt.MapClaims) bool {
	_, ok := claims[v.cfg.ApproverClaim].([]any)
	return v.cfg.ApproverGroup != "" && ok
}

func (v *Verifier) inApproverGroup(claims jwt.MapClaims) bool {
	if v.cfg.ApproverGroup == "" {
		return false
	}
	groups, _ := claims[v.cfg.ApproverClaim].([]any)
	for _, g := range groups {
		if s, ok := g.(string); ok && sameApproverGroup(s, v.cfg.ApproverGroup) {
			return true
		}
	}
	return false
}

// sameApproverGroup compares a group claim with the configured approvers' group
// (RT-6.42 step 3). Keycloak's group mapper writes a top-level group as "X" or,
// with full paths on (the console's client), as "/X": for a top-level group the
// two forms are the same group. So exactly one leading "/" is dropped from each
// side when what is left is not empty and holds no further "/", and the rest is
// compared exactly. A subgroup's path ("/parent/X") never equals a short name,
// (that holds only for full-path claims: a short-name mapper writes a
// subgroup as its bare name, so there any group named X counts), and nothing
// else loosens: no case folding, no trimming, no prefix match, an
// empty string never matches. The operator group compares exactly (package
// callout, CB_AUTH_OPERATOR_GROUP).
func sameApproverGroup(claim, want string) bool {
	return claim != "" && want != "" && topLevelGroup(claim) == topLevelGroup(want)
}

// InGroup says whether one of groups (the token's group claim, Identity.Groups) is the group
// want, written as the group mapper writes it: with or without a leading "/" for a top-level
// group, a subgroup by its full path. An empty want is in no group: nobody is a member of "".
func InGroup(groups []string, want string) bool {
	return slices.ContainsFunc(groups, func(g string) bool { return sameApproverGroup(g, want) })
}

// topLevelGroup is a top-level group's short name for "/X"; any other string
// stays as it is.
func topLevelGroup(g string) string {
	if rest, ok := strings.CutPrefix(g, "/"); ok && rest != "" && !strings.Contains(rest, "/") {
		return rest
	}
	return g
}

// groups lists every string of the group claim.
func (v *Verifier) groups(claims jwt.MapClaims) []string {
	var out []string
	list, _ := claims[v.cfg.ApproverClaim].([]any)
	for _, g := range list {
		if s, ok := g.(string); ok {
			out = append(out, s)
		}
	}
	return out
}

// classify maps the JWT library's error onto this package's reasons. The
// library reports every missing required claim alike, so the claims it
// decoded tell which one.
func classify(err error, claims jwt.MapClaims) error {
	switch {
	case errors.Is(err, jwt.ErrTokenRequiredClaimMissing):
		switch {
		case empty(claims["exp"]):
			return ErrExpired
		case empty(claims["iss"]):
			return ErrIssuer
		case empty(claims["aud"]):
			return ErrAudience
		}
		return ErrInvalid
	case errors.Is(err, jwt.ErrTokenExpired):
		return ErrExpired
	case errors.Is(err, jwt.ErrTokenInvalidIssuer):
		return ErrIssuer
	case errors.Is(err, jwt.ErrTokenInvalidAudience):
		return ErrAudience
	default:
		return ErrInvalid
	}
}

// empty: a claim that is missing, null, "" or [] (the library takes each for
// missing).
func empty(v any) bool {
	switch x := v.(type) {
	case nil:
		return true
	case string:
		return x == ""
	case []any:
		return len(x) == 0
	}
	return false
}

// sid is the token's Keycloak session id, "" when it names none.
func sid(claims jwt.MapClaims) string {
	s, _ := claims["sid"].(string)
	return s
}

// maxAuthTime bounds `auth_time` before it becomes an int64: far beyond any
// real clock, so no float converts out of range.
const maxAuthTime = 1 << 40

// authTime is the token's `auth_time` (RT-6.43 step 2, #628): a number of
// seconds of at least 1, else the zero time.
func authTime(claims jwt.MapClaims) time.Time {
	v, ok := claims["auth_time"].(float64)
	if !ok || !(v >= 1 && v < maxAuthTime) {
		return time.Time{}
	}
	return time.Unix(int64(v), 0)
}

func jti(claims jwt.MapClaims) string {
	s, _ := claims["jti"].(string)
	return s
}
