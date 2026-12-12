package callout

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strings"
	"time"

	"github.com/nats-io/jwt/v2"

	"github.com/dembaca/choirbus/services/auth/internal/consumers"
	"github.com/dembaca/choirbus/services/auth/internal/notices"
	"github.com/dembaca/choirbus/services/auth/internal/token"
)

// The operator console's path (RT-6.43, the addition of 2026-11-25 to
// ADR-015, points 1 to 6): the console's server connects to NATS with its own
// key pair for one operator's login and the operator's Keycloak access token,
// bare, as the connect token (no JSON hello). A token whose `azp` is the
// console's client takes this path; every other connect token the agents'
// path, which refuses a console token, as this one refuses the bus's.
//
// The credential: named <CB_AUTH_PERSON_PREFIX><anchor> (the anchor the
// directory holds for the token's `sub`, "." written as "~"), 15 minutes,
// subscribe only on deliver.person.<login>.>, where <login> is the login's
// whole public key, lower-cased, and publish only on
// notice.confirm.<anchor>.<login>: the owner's "Seen" on their own theft
// notice, which the login service checks and keeps (RT-6.34, notices.Store;
// the owner's go of 2026-11-29), and on <bus>.ans.<home>.<anchor>, an answer
// to an ask, for each home where an agent that is the person's or trusts the
// person directly asks (issue 285, the owner's go of 2026-11-29, ask
// n1:ai-agent-bus-dev:2341; Persons.Answerable), but only from a Keycloak
// login of the last AnswerLoginWindow, and such a credential ends when the
// window does (#628, answerRight). The asking agent's MCP server
// checks the answer (RT-6.11, the MCP side in PR #392). No JetStream API, no inbox: what the
// person reads comes from three push consumers the login service makes for
// that login (consumers.EnsurePerson), so whoever takes over the console's
// server can read what the person reads, mark that person's own notices seen
// and, for people who signed in again within the window, answer, as that
// person, the asks of agents that trust them, and do nothing else (RISK-12,
// RISK-14). The console never derives the person's name: at each issue
// the service writes the login's own record (PersonRecord) on
// consumers.PersonRecordSubject, which only that login's consumer delivers.

// DefaultPersonPrefix starts a person's NATS name.
const DefaultPersonPrefix = "person-"

// DefaultMaxLogins: logins one person may hold at once (browsers, tabs of
// separate sessions); each holds two consumers until 15 minutes after it ends.
const DefaultMaxLogins = 8

// maxPersonSubs: the three deliver subjects, with room for a reconnect.
const maxPersonSubs = 8

// Console is the console's path in the configuration.
type Console struct {
	// ClientID is the console's Keycloak client (CB_AUTH_CONSOLE_CLIENT_ID): a
	// token's `azp` must be it and its `aud` must name it. Empty: the path
	// is off and no person's credential is issued.
	ClientID string
	// OperatorGroup must be in the token's group claim at every issue
	// (CB_AUTH_OPERATOR_GROUP), compared exactly as the group mapper writes it.
	OperatorGroup string
	// PersonPrefix starts a person's name (CB_AUTH_PERSON_PREFIX).
	PersonPrefix string
	// MaxLogins bounds the logins one person holds consumers for at once
	// (CB_AUTH_PERSON_MAX_LOGINS); a new login above it is refused.
	MaxLogins int
	// Metrics turns the console's unattended metrics page on
	// (CB_AUTH_CONSOLE_METRICS, default off): the service's two consumers are
	// made at the start and kept (consumers.EnsureMetrics, #158). Nothing
	// else: the account that reads them is a static nkey of the NATS
	// configuration, subscribe-only.
	Metrics bool
}

func (c Console) withDefaults() Console {
	if c.PersonPrefix == "" {
		c.PersonPrefix = DefaultPersonPrefix
	}
	if c.MaxLogins == 0 {
		c.MaxLogins = DefaultMaxLogins
	}
	return c
}

// checkConsole: with the path on, an operators' group, and a person prefix
// that no agent's name can share: it differs from the name prefix, neither
// starts the other, and it ends in "-", so no name it makes is another
// reader's deliver token (the bridge's "bridge").
func (c Config) checkConsole() error {
	con := c.Console
	if con.ClientID == "" {
		return nil
	}
	switch {
	case !strings.HasPrefix(con.OperatorGroup, "/") || len(strings.TrimSpace(con.OperatorGroup)) < 2:
		return errors.New("callout: the operators' group must be set with the console's client, as a full path (\"/group\", the group mapper's full path on)")
	case con.MaxLogins < 1 || con.MaxLogins > 64:
		return fmt.Errorf("callout: at most %d logins per person: from 1 to 64", con.MaxLogins)
	case !plain(con.PersonPrefix) || !strings.HasSuffix(con.PersonPrefix, "-"):
		return fmt.Errorf("callout: person prefix %q: letters, digits, - and _, ending in -", con.PersonPrefix)
	case c.NamePrefix != "" && (strings.HasPrefix(con.PersonPrefix, c.NamePrefix) || strings.HasPrefix(c.NamePrefix, con.PersonPrefix)):
		// Without a name prefix an agent's name is its hash, which holds no "-"
		// and so never starts with a person prefix (checkName refuses one anyway).
		return fmt.Errorf("callout: person prefix %q and name prefix %q: neither may start the other", con.PersonPrefix, c.NamePrefix)
	}
	return nil
}

// PersonVerifier checks a console token against the realm
// (token.Verifier.VerifyRealm, configured for the console's client).
type PersonVerifier interface {
	VerifyRealm(ctx context.Context, raw string) (token.Identity, error)
}

// Persons is the directory's part of the path (directory.Persons).
type Persons interface {
	// Anchor is the anchor held for `sub`; false: none, no credential.
	Anchor(ctx context.Context, sub string) (string, bool, error)
	// Visible are the channels the person may see.
	Visible(ctx context.Context, sub string) ([]string, error)
	// Readable are the channels whose goal records the person may read: their
	// memberships and the public channels, not those of agents that trust them.
	Readable(ctx context.Context, sub string) ([]string, error)
	// Answerable are the homes where the person may answer an ask from the
	// console: those of the agents that are theirs or trust them directly,
	// by the trust index, never a channel the person may only read.
	Answerable(ctx context.Context, sub string) ([]string, error)
}

// PersonConsumers makes a login's consumers (consumers.Manager). The
// service's Consumers must offer it for the path to issue anything.
type PersonConsumers interface {
	// id: the person's anchor, for its own theft notices (RT-6.34), and `sub`; both go into the
	// consumers' metadata for the brake's sweep (#336).
	EnsurePerson(ctx context.Context, person string, id consumers.Identity, login string, channels []string, maxLogins int) error
}

// PersonGoalsConsumers makes a login's goals consumer (RT-6.46 step 4) and says whether this
// login made or checked it. A Consumers that offers no such method gives no login the goals.
type PersonGoalsConsumers interface {
	EnsurePersonGoals(ctx context.Context, person string, id consumers.Identity, login string, channels []string) (bool, error)
}

// PersonAskCardsConsumers makes a login's askcards consumer (#667) and says whether this login
// made or checked it. A Consumers that offers no such method gives no login the ask cards.
type PersonAskCardsConsumers interface {
	EnsurePersonAskCards(ctx context.Context, person string, id consumers.Identity, login string, channels []string) (bool, error)
}

type personHooks struct {
	verifier PersonVerifier
	dir      Persons
}

// Reasons a person's connection is refused.
var (
	ErrPersonPath  = errors.New("the console's path is not set up")
	ErrNotOperator = errors.New("not in the operators' group")
	ErrUnbound     = errors.New("no anchor in the directory for this identity")
	// ErrNoOfflineAccess refuses a console token without the realm role the
	// agents' device flow needs: the console's path writes the directory as an
	// agent's login does (#856), so it admits no one the agents' path would not.
	ErrNoOfflineAccess = errors.New("the realm role offline_access is missing from the token (the console's client needs Keycloak's roles scope)")
)

// SetPersons wires the console's path: the console's token check and the
// directory. Without it a console token is refused.
func (s *Service) SetPersons(v PersonVerifier, d Persons) {
	s.cmu.Lock()
	defer s.cmu.Unlock()
	s.persons = personHooks{verifier: v, dir: d}
}

func (s *Service) personHooks() personHooks {
	s.cmu.RLock()
	defer s.cmu.RUnlock()
	return s.persons
}

// personToken says whether the connect token takes the console's path: the
// path is on, the token is no JSON hello, and its unchecked `azp` is the
// console's client. Everything is checked after that.
func (s *Service) personToken(connect string) (string, bool) {
	if s.cfg.Console.ClientID == "" || strings.HasPrefix(strings.TrimSpace(connect), "{") {
		return "", false
	}
	return connect, token.Client(connect) == s.cfg.Console.ClientID
}

// loginOf is a login's token in names and subjects: its whole public key,
// lower-cased.
func loginOf(key string) string { return strings.ToLower(key) }

// AnswerToken is the second token of an answer's subject,
// <bus>.ans.<home>.<anchor> (issue 285): a subject of its own beside the
// bridge's people subject <bus>.hu, which stays the bridge's alone. The
// sender is the last token, the person's anchor, as on <bus>.hu.
const AnswerToken = "ans"

// RemarkToken is the second token of a person's remark in an ask's thread,
// <bus>.remark.<home>.<anchor> (#770, ADR-031 point 2): a subject of its own beside
// the answer's, so nothing on it is ever decoded as an answer, and on the same
// credential, for the same homes and within the same window. The sender is the
// last token, the person's anchor.
const RemarkToken = "remark"

// RelayToken is the second token of the DM relay's replies,
// <prefix>.relay.dm.<agent>.<user id> (#460, RT-6.47): the bridge's credential
// publishes them, and every agent's credential denies them.
const RelayToken = "relay"

// MaxAnswer is a person's payload limit: an answer is at most 1024 bytes
// (the MCP server's decode_console_answer refuses more, RT-6.11, PR #392),
// and a confirmation at most notices.MaxRequest (128), which the notices
// service checks itself. NATS holds one payload limit per connection, so it
// is the larger of the two, the smallest that covers both.
const MaxAnswer = 1024

// MaxPersonPayload is a person's payload limit since a remark (#770, ADR-031 point 2): a
// remark's body is at most 8 KiB, and NATS holds one payload limit per connection, so the
// answer's decoders keep MaxAnswer while a captured console can store answer and
// confirmation bodies of up to this size on the BUS stream (RISK-12, RISK-14). It is the
// limit that signed approvals plan for the answer's format v2 (ADR-022 point 4).
const MaxPersonPayload = 8 * 1024

// The answer right's window (RT-6.43 step 2, #628, the addition to ADR-015):
// a person's credential carries an answer subject only while the Keycloak
// login it comes from (the token's `auth_time`, which a refresh keeps) is
// less than AnswerLoginWindow old, or at most AnswerLoginSkew ahead of this
// service's clock, and it ends when the window does. The console's
// answers.LOGIN_FRESH_SEC and LOGIN_SKEW_SEC are the same numbers (a test
// reads both sides); the console's check is the friendlier first word, this
// one the gate.
const (
	AnswerLoginWindow = 600 * time.Second
	AnswerLoginSkew   = 60 * time.Second
)

// answerRight is what a person's credential may answer: the homes of the
// directory's answerable ones that are channel tokens, the credential's
// expiry and the right's end (Unix seconds). With a fresh login and at least
// one home, the expiry is capped at the window's end and the right ends with
// the credential; otherwise no home, the expiry Lifetime from now, and 0. A
// token without `auth_time` never answers (fail closed) and says so in the
// log, once per issue.
func (s *Service) answerRight(id token.Identity, homes []string, now time.Time) (granted []string, exp, until int64) {
	exp = now.Add(Lifetime).Unix()
	if id.AuthTime.IsZero() {
		s.log.Warn("auth callout", "event", "console token without auth_time: no answer right", "sub", id.Subject)
		return nil, exp, 0
	}
	end := id.AuthTime.Add(AnswerLoginWindow)
	if now.Sub(id.AuthTime) < -AnswerLoginSkew || !now.Before(end) {
		return nil, exp, 0
	}
	granted = slices.DeleteFunc(slices.Clone(homes), func(h string) bool { return checkToken(h) != nil })
	if len(granted) == 0 {
		return nil, exp, 0
	}
	exp = min(exp, end.Unix())
	return granted, exp, exp
}

// AnswerSubject is the subject a person with the anchor token tok answers on
// in home.
func AnswerSubject(bus, home, tok string) string {
	return bus + "." + AnswerToken + "." + home + "." + tok
}

// RemarkSubject is the subject a person with the anchor token tok writes a remark on
// in home (#770): the answer's homes and window, its own token.
func RemarkSubject(bus, home, tok string) string {
	return bus + "." + RemarkToken + "." + home + "." + tok
}

// personPermissions: publish only the login's own confirmation subject
// (RT-6.34) and an answer under the person's own anchor in each of homes
// (issue 285; channel tokens, no wildcard); an allow list, so every other
// subject is refused, and no deny, which would win over it. Subscribe only on
// the login's deliver subjects.
func personPermissions(bus, tok, login string, homes []string) jwt.Permissions {
	var p jwt.Permissions
	p.Pub.Allow.Add(notices.ConfirmSubject(tok, login))
	for _, h := range homes {
		if checkToken(h) == nil {
			p.Pub.Allow.Add(AnswerSubject(bus, h, tok), RemarkSubject(bus, h, tok))
		}
	}
	p.Sub.Allow.Add(DeliverPrefix + "." + consumers.PersonDeliverToken + "." + login + ".>")
	return p
}

// PersonRecord is the login's own record: who the credential is for, as the
// console shows it and compares an ask's `human` with.
type PersonRecord struct {
	V int `json:"v"`
	// Name is the person's NATS name, <CB_AUTH_PERSON_PREFIX><anchor>.
	Name string `json:"name"`
	// Anchor is the anchor in its subject form ("." as "~").
	Anchor string `json:"anchor"`
	IAT    int64  `json:"iat"`
	Exp    int64  `json:"exp"`
	// AnswerUntil is when the credential's answer right ends (Unix seconds,
	// RT-6.43 step 2, #628): its Exp when it carries one, else 0. The console
	// refuses an answer from then on without publishing it.
	AnswerUntil int64 `json:"answer_until"`
}

// personConsumers makes the login's consumers and, when this login did not make or check its
// goals consumer (the GOALS rights lost, the goal records off, no channel, or a Consumers
// without it), denies the credential deliver.person.<login>.goals: a goals consumer it could
// not remove or update may still carry a home the person has left (RT-6.46 step 4). Its
// askcards consumer (#667), for the channels it sees, is denied alike as
// deliver.person.<login>.askcards. The denies are part of the credential, so this runs before
// it is encoded.
func (s *Service) personConsumers(ctx context.Context, uc *jwt.UserClaims, person string, id consumers.Identity, login string,
	channels, readable []string) error {
	goals, cards := false, false
	if c := s.consumerHook(); c != nil {
		pc, ok := c.(PersonConsumers)
		if !ok {
			return ErrPersonPath
		}
		if err := pc.EnsurePerson(ctx, person, id, login, channels, s.cfg.Console.MaxLogins); err != nil {
			return fmt.Errorf("consumers could not be made: %w", err)
		}
		var err error
		if goals, err = personGoals(ctx, c, person, id, login, readable); err != nil {
			return fmt.Errorf("consumers could not be made: %w", err)
		}
		if cards, err = personAskCards(ctx, c, person, id, login, channels); err != nil {
			return fmt.Errorf("consumers could not be made: %w", err)
		}
	}
	if !goals {
		uc.Permissions.Sub.Deny.Add(consumers.PersonDeliver(login, "goals"))
	}
	if !cards {
		uc.Permissions.Sub.Deny.Add(consumers.PersonDeliver(login, "askcards"))
	}
	return nil
}

// personGoals makes the login's goals consumer when c offers it (PersonGoalsConsumers).
func personGoals(ctx context.Context, c Consumers, person string, id consumers.Identity, login string, readable []string) (bool, error) {
	pg, ok := c.(PersonGoalsConsumers)
	if !ok {
		return false, nil
	}
	return pg.EnsurePersonGoals(ctx, person, id, login, readable)
}

// personAskCards makes the login's askcards consumer (#667) for the channels it sees when c
// offers it (PersonAskCardsConsumers).
func personAskCards(ctx context.Context, c Consumers, person string, id consumers.Identity, login string, channels []string) (bool, error) {
	pa, ok := c.(PersonAskCardsConsumers)
	if !ok {
		return false, nil
	}
	return pa.EnsurePersonAskCards(ctx, person, id, login, channels)
}

// visibleAndReadable reads the channels the person may see and, of them, those whose goal
// records it may read (memberships and public channels).
func visibleAndReadable(ctx context.Context, dir Persons, sub string) (channels, readable []string, err error) {
	if channels, err = dir.Visible(ctx, sub); err != nil {
		return nil, nil, fmt.Errorf("%w: channels: %v", token.ErrDirectory, err)
	}
	if readable, err = dir.Readable(ctx, sub); err != nil {
		return nil, nil, fmt.Errorf("%w: readable channels: %v", token.ErrDirectory, err)
	}
	return channels, readable, nil
}

// personAnchor is the anchor the directory holds for the person and its
// subject token; ErrUnbound without one. The brake holds a person as it holds
// their agents (RT-6.43 step 1, #336): by the `sub` and the anchor (a person
// here always has one); before anything is written.
func (s *Service) personAnchor(ctx context.Context, dir Persons, id token.Identity) (anchor, tok string, err error) {
	anchor, ok, err := dir.Anchor(ctx, id.Subject)
	if err != nil {
		return "", "", fmt.Errorf("%w: anchor: %v", token.ErrDirectory, err)
	}
	tok = ownerToken(anchor)
	if !ok || tok == "-" {
		return anchor, "", ErrUnbound
	}
	if by := s.brake.Holds(id.Subject, anchor); by != "" {
		s.logHold(by, id, anchor)
		return anchor, "", ErrStopped
	}
	return anchor, tok, nil
}

// enrolPerson is the person's anchor, written as an agent's login writes it
// (#856, RT-6.43 step 1): since ADR-032 no import makes a person known, so an
// operator who never logged an agent in is known from their first console
// login. The same checks as the agents' path: the realm role offline_access, a
// usable username, the brake by `sub` and then by the anchor, a pending claim
// redeemed by Anchors.Anchor, and the account index's held-name rule. Without a directory that writes
// (anchorHook nil, unit tests) it only reads, as before.
func (s *Service) enrolPerson(ctx context.Context, dir Persons, id token.Identity) (anchor, tok string, err error) {
	if s.anchorHook() == nil {
		return s.personAnchor(ctx, dir, id)
	}
	if !id.OfflineAccess {
		return "", "", ErrNoOfflineAccess
	}
	if id.Owner == "" {
		return "", "", ErrBadUsername
	}
	if err := s.braked(ctx, id); err != nil {
		return "", "", err
	}
	if anchor, err = s.anchorOf(ctx, id); err != nil {
		return anchor, "", err
	}
	if tok = ownerToken(anchor); tok == "-" {
		return anchor, "", ErrUnbound
	}
	// As on the agents' path, the account index from the token's
	// `preferred_username` (ADR-032 point 3): a name another identity holds
	// refuses the login until an administrator confirms the move.
	if ai, ok := s.anchorHook().(AccountIndex); ok {
		if err := ai.Account(ctx, id.Subject, id.Owner); err != nil {
			return anchor, "", accountIndexError(err)
		}
	}
	return anchor, tok, nil
}

// personAllowed: the operator group names the console's operators (ErrNotOperator), and an
// operator is first one of the bus's members (CB_AUTH_MEMBER_GROUP, ErrNotMember, ADR-032 point 3).
func (s *Service) personAllowed(id token.Identity) error {
	if !slices.Contains(id.Groups, s.cfg.Console.OperatorGroup) {
		return ErrNotOperator
	}
	if !token.InGroup(id.Groups, s.cfg.MemberGroup) {
		return ErrNotMember
	}
	return nil
}

// authorizePerson issues an operator's credential.
func (s *Service) authorizePerson(ctx context.Context, req *jwt.AuthorizationRequestClaims, raw string, now time.Time) (string, []any, error) {
	opts := req.ConnectOptions
	key, err := hostKey(opts.Nkey, opts.SignedNonce, req.ClientInformation.Nonce)
	if err != nil {
		return "", nil, err
	}
	who := []any{"path", "person", "login_nkey", key}
	if err := s.brake.Stopped(); err != nil {
		return "", append(who, "brake", ByAll), err
	}
	h := s.personHooks()
	if h.verifier == nil || h.dir == nil {
		return "", who, ErrPersonPath
	}
	id, err := h.verifier.VerifyRealm(ctx, raw)
	if err != nil {
		return "", who, err
	}
	who = append(who, "sub", id.Subject, "jti", id.ID)
	if err := s.personAllowed(id); err != nil {
		return "", who, err
	}
	anchor, tok, err := s.enrolPerson(ctx, h.dir, id)
	if err != nil {
		return "", append(who, "anchor", anchor), err
	}
	person, login := s.cfg.Console.PersonPrefix+tok, loginOf(key)
	who = append(who, "person", person, "login", login)
	channels, readable, err := visibleAndReadable(ctx, h.dir, id.Subject)
	if err != nil {
		return "", who, err
	}
	who = append(who, "channels", channels)
	// Read at every issue, so the right follows the trust index at each
	// renewal (15 minutes at most): a trust an agent's host dropped is gone
	// with the person's next credential.
	homes, err := h.dir.Answerable(ctx, id.Subject)
	if err != nil {
		return "", who, fmt.Errorf("%w: answerable homes: %v", token.ErrDirectory, err)
	}
	// Only from a fresh Keycloak login, and never past its window (#628).
	homes, exp, answerUntil := s.answerRight(id, homes, now)
	who = append(who, "answer_homes", homes, "answer_until", answerUntil)

	uc := jwt.NewUserClaims(req.UserNkey)
	uc.Name = person
	uc.Audience = s.cfg.Account
	uc.IssuedAt = now.Unix()
	uc.Expires = exp
	uc.Permissions = personPermissions(s.cfg.Subjects.Prefix, tok, login, homes)
	uc.Limits.Subs = maxPersonSubs
	// It publishes a confirmation of at most notices.MaxRequest bytes, an
	// answer of at most MaxAnswer or a remark of at most MaxPersonPayload
	// (#770), so MaxPersonPayload is its payload limit: the server closes a
	// login that publishes more. A captured console server sends the login
	// service small confirmations, which the notices service rate-limits,
	// answers and remarks, which only the console bounds (and the bridge's
	// copy of a remark): each reaches every agent whose people consumer reads
	// that channel, guests included, and is stored in BUS, as an agent's own
	// posts may be (RISK-12, RISK-14). NATS checks this limit on what the
	// client publishes only, never on what is delivered to it.
	uc.Limits.Payload = MaxPersonPayload
	uc.AllowedConnectionTypes.Add(jwt.ConnectionTypeStandard)
	uc.Tags.Add("person")
	if err := s.personConsumers(ctx, uc, person, consumers.Identity{Anchor: anchor, Sub: id.Subject}, login,
		channels, readable); err != nil {
		return "", who, err
	}
	vr := jwt.CreateValidationResults()
	uc.Validate(vr)
	if errs := vr.Errors(); len(errs) > 0 {
		return "", who, fmt.Errorf("user JWT invalid: %w", errs[0])
	}
	// Encode stamps uc.IssuedAt anew; the record takes the check time now.
	userJWT, err := uc.Encode(s.issuer)
	if err != nil {
		return "", who, err
	}
	if at, _ := s.attestHooks(); at != nil {
		body, _ := json.Marshal(PersonRecord{V: 1, Name: person, Anchor: tok, IAT: now.Unix(), Exp: uc.Expires,
			AnswerUntil: answerUntil})
		if err := at.Publish(ctx, consumers.PersonRecordSubject(s.cfg.Subjects.Presence, login), body); err != nil {
			return "", who, fmt.Errorf("the login's record: %w", err)
		}
		// A console login writes the identity record as an agent's login does
		// (RT-6.42 step 3, ADR-032 point 4), under the same guard. A console
		// token that says nothing about the approvers' group (no group set, no
		// group claim) keeps the flag of the newest token's record.
		guard, _ := s.anchorHook().(TokenGuard)
		var approver *bool
		if id.ApproverKnown {
			approver = &id.Approver
		}
		skipped, err := s.identityRecord(ctx, at, guard, id, approver, anchor, now.Unix(), uc.Expires)
		if err != nil {
			return "", who, fmt.Errorf("identity record: %w", err)
		}
		if skipped != "" {
			s.log.Info("auth callout", "event", "identity record kept", "sub", id.Subject, "reason", skipped)
		}
	}
	return userJWT, who, nil
}
