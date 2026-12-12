package callout

// The identity record and the anchor record (RT-6.42 step 3, ADR-032 point 4):
// for each identity that logged in, what Keycloak says about it, on subjects
// only this service may publish on. No Mattermost in either.
//
// The identity record is the bridge's: `sub`, anchor, the LDAP id where the
// realm gives one, whether the token placed the identity in the approvers'
// group. The bridge proves a Mattermost account against it (OpenID `auth_data`
// equal to `sub`, LDAP `auth_data` equal to `ldap_id`) and keeps the binding
// itself. No agent's consumer delivers it: an agent has no business with
// another person's `sub` or LDAP id.
//
// The anchor record is the hosts': anchor and approver flag only, which is all
// a host needs of a person (who is an approver). Both decode strictly; an agent
// has no right to write either (perms.go gives an agent no four-token presence
// subject of these words).

import (
	"context"
	"encoding/json"
	"sync"

	"github.com/dembaca/choirbus/services/auth/internal/token"
)

// TokenGuard keeps, per identity, the issue time of the newest token whose
// record was written, and whether it had the approvers' group (directory.
// Anchors has it); at an equal issue time the token without the group wins.
// The service checks for it by type assertion on what SetAnchors is given;
// without it no identity record is written, since a record could then be
// replaced by one from an older token.
type TokenGuard interface {
	NewestToken(ctx context.Context, sub string, iat int64, approver bool) (bool, error)
	// TokenApprover is the approver flag kept with the newest token, false
	// when none is kept.
	TokenApprover(ctx context.Context, sub string) (bool, error)
}

// RecordPublisher is an Attester (NATSAttester) that takes a stored message
// other than its own bytes as proof of the write, for a subject several
// logins write.
type RecordPublisher interface {
	PublishRecord(ctx context.Context, subject string, body []byte, accept func(stored []byte) bool) error
}

// IdentityRecord is the body published for an identity (format v1).
type IdentityRecord struct {
	V        int    `json:"v"`
	Sub      string `json:"sub"`
	Anchor   string `json:"anchor"`
	LDAPID   string `json:"ldap_id,omitempty"` // the realm's LDAP id claim, when the token has one
	Approver bool   `json:"approver"`          // the token lists the approvers' group
	TokenIat int64  `json:"token_iat"`
	Iat      int64  `json:"iat"`
	Exp      int64  `json:"exp"` // the expiry of the NATS credential issued from the token
}

// AnchorRecord is the hosts' body for an anchor (format v1): no `sub`, no LDAP
// id.
type AnchorRecord struct {
	V        int    `json:"v"`
	Anchor   string `json:"anchor"`
	Approver bool   `json:"approver"`
	TokenIat int64  `json:"token_iat"`
	Iat      int64  `json:"iat"`
	Exp      int64  `json:"exp"`
}

// identitySubject and anchorSubject are where the two records of an anchor are
// published: the anchor as one token (ownerToken). "" for an anchor that is no
// token.
func (s *Service) identitySubject(anchor string) string { return s.recordSubject("identity", anchor) }
func (s *Service) anchorSubject(anchor string) string   { return s.recordSubject("anchor", anchor) }

func (s *Service) recordSubject(word, anchor string) string {
	tok := ownerToken(anchor)
	if tok == "-" {
		return ""
	}
	return s.cfg.Subjects.Presence + "." + word + "." + tok + ".v1"
}

// identityRecord publishes the record of the identity behind a verified
// login, unless the token is older than the newest the identity logged in
// with: then the stored record stays. skipped says why no record was written,
// "" when it was. An error refuses the login, as the attestation's does.
// approverOf nil keeps the flag of the newest token's record (a token that
// says nothing about the approvers' group must not lower it; none stored:
// false).
//
// The guard and the write are one step per identity (a lock per `sub`): else
// an older token could pass the guard, be overtaken by a newer one and write
// after it, leaving the older approver flag. The lock lives in this process:
// the login service runs as exactly one instance (the deployment view and the
// README); a second instance would need a compare-and-set spanning instances,
// on the guard's key-value revision or JetStream's expected last sequence.
// Not built. A stored record that is a newer one for the same identity counts
// as written, never as a refusal.
func (s *Service) identityRecord(ctx context.Context, a Attester, guard TokenGuard, id token.Identity, approverOf *bool, anchor string, iat, exp int64) (skipped string, err error) {
	subject := s.identitySubject(anchor)
	switch {
	case guard == nil:
		return "no directory, so no guard", nil
	case subject == "":
		return "the anchor is no subject token", nil
	case id.IssuedAt.IsZero():
		return "the token has no iat", nil
	}
	defer s.lockSub(id.Subject)()
	approver := false
	if approverOf != nil {
		approver = *approverOf
	} else if approver, err = guard.TokenApprover(ctx, id.Subject); err != nil {
		return "", err
	}
	fresh, err := guard.NewestToken(ctx, id.Subject, id.IssuedAt.Unix(), approver)
	if err != nil {
		return "", err
	}
	if !fresh {
		return "a newer token wrote it", nil
	}
	rec := IdentityRecord{V: 1, Sub: id.Subject, Anchor: anchor, LDAPID: id.LDAPID, Approver: approver,
		TokenIat: id.IssuedAt.Unix(), Iat: iat, Exp: exp}
	host, err := json.Marshal(AnchorRecord{V: 1, Anchor: anchor, Approver: approver,
		TokenIat: rec.TokenIat, Iat: iat, Exp: exp})
	if err != nil {
		return "", err
	}
	body, err := json.Marshal(rec)
	if err != nil {
		return "", err
	}
	// the hosts' record first, then the bridge's
	if err := s.publishNewest(ctx, a, s.anchorSubject(anchor), anchor, host, rec.TokenIat); err != nil {
		return "", err
	}
	return "", s.publishNewest(ctx, a, subject, anchor, body, rec.TokenIat)
}

// publishNewest publishes an identity or anchor record; a stored record of
// the same anchor from a newer token counts as written (both bodies carry the
// anchor and the token's issue time under the same keys).
func (s *Service) publishNewest(ctx context.Context, a Attester, subject, anchor string, body []byte, tokenIat int64) error {
	if rp, ok := a.(RecordPublisher); ok {
		return rp.PublishRecord(ctx, subject, body, func(stored []byte) bool {
			var got AnchorRecord
			return json.Unmarshal(stored, &got) == nil && got.V == 1 && got.Anchor == anchor && got.TokenIat > tokenIat
		})
	}
	return a.Publish(ctx, subject, body)
}

// lockSub takes the lock of one identity and returns its release. The map
// forgets an identity nobody holds or waits for.
func (s *Service) lockSub(sub string) func() {
	s.subMu.Lock()
	l := s.subLocks[sub]
	if l == nil {
		if s.subLocks == nil {
			s.subLocks = map[string]*subLock{}
		}
		l = &subLock{}
		s.subLocks[sub] = l
	}
	l.users++
	s.subMu.Unlock()
	l.mu.Lock()
	return func() {
		l.mu.Unlock()
		s.subMu.Lock()
		if l.users--; l.users == 0 {
			delete(s.subLocks, sub)
		}
		s.subMu.Unlock()
	}
}

type subLock struct {
	mu    sync.Mutex
	users int
}
