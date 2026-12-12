// Package callout answers the NATS server's auth callout (ADR-014, points 5
// to 7): it checks the Keycloak token a host presents, that the host holds
// the nkey it names, which of the asked-for channels the human may use, and
// issues a user JWT for the agent, named by this service and valid 15 min.
//
// Nothing here logs a token, a seed or a password.
package callout

import (
	"cmp"
	"context"
	"crypto/sha256"
	"encoding/base32"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"regexp"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/nats-io/jwt/v2"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nkeys"

	"github.com/dembaca/choirbus/services/auth/internal/consumers"
	"github.com/dembaca/choirbus/services/auth/internal/directory"
	"github.com/dembaca/choirbus/services/auth/internal/theft"
	"github.com/dembaca/choirbus/services/auth/internal/token"
)

// Lifetime of an issued user JWT, counted from the check (ADR-014, point 7):
// every issue checks the Keycloak token again, and without the host's nkey
// seed nothing issued can be used by anyone else. A Keycloak session that
// ends therefore takes effect within this time.
const Lifetime = 15 * time.Minute

// Bounds of one request and of the work in flight.
const (
	MaxGuests  = 16 // guest channels asked for beyond this are refused
	MaxPending = 32 // requests answered at once
	// The limits in every user JWT.
	maxSubs    = 64
	maxPayload = 1 << 20
	// What is left of the server's request lifetime for sending the answer.
	answerMargin = 100 * time.Millisecond
)

// The audience of a server's auth request.
const requestAudience = "nats-authorization-request"

// Verifier is the token check (token.Verifier).
type Verifier interface {
	Verify(ctx context.Context, raw string) (token.Identity, error)
}

// Channels says of which of the given channels a human is a member
// (directory.Channels). An error means the answer is unknown, not "no".
type Channels interface {
	Memberships(ctx context.Context, username string, channels []string) (map[string]bool, error)
}

// IdentityChannels is a Channels that can also answer for the Keycloak
// identity, by `sub` (directory.Channels, ADR-016 point 2). The service uses
// it when the Channels it was given offers it.
type IdentityChannels interface {
	MembershipsFor(ctx context.Context, username, sub string, channels []string) (map[string]bool, error)
}

// Anchors gives each identity its fixed anchor (directory.Anchors, RT-6.39, ADR-016
// decisions 7 and 9): what an agent's name hashes and its presence subject
// names as owner, so neither changes when the name in Keycloak does.
type Anchors interface {
	Anchor(ctx context.Context, sub, display string) (string, error)
}

// AccountIndex is an optional part of what SetAnchors is given
// (directory.Anchors has it): it keeps the account index (a person's chat
// name beside their `sub`) current from a login, by the token's
// `preferred_username`; a name now carried by another `sub` is refused until
// it is confirmed (ADR-032 point 3). The service checks for it by type
// assertion and calls it for a login whose token names an owner; an error
// refuses the login.
type AccountIndex interface {
	Account(ctx context.Context, sub, name string) error
}

// NameHolder is an optional part of what SetAnchors is given: whether a chat
// name is held in the account index by an identity (directory.Anchors has
// it). The readable name of an agent is refused while it is (alias.go).
type NameHolder interface {
	NameHeld(ctx context.Context, name string) (bool, error)
}

// Hello is what a host sends as `auth_token` in its CONNECT, as JSON: the
// Keycloak access token and the channels it asks for. The channels are a
// wish; only those the human is a member of are granted.
type Hello struct {
	Token  string   `json:"token"`
	Home   string   `json:"home,omitempty"`
	Guests []string `json:"guests,omitempty"`
	Lobby  bool     `json:"lobby,omitempty"`
	// LobbyName is the channel the session calls its lobby (#428): CB_MM_CHANNEL on its side.
	// It only names a mismatch with this service's CB_AUTH_LOBBY in the log; what is granted
	// stays this service's channel.
	LobbyName string `json:"lobby_name,omitempty"`
	// Since asks, per channel, for history: the stream sequence the host
	// saw last. It counts only for a granted channel; the key "@dm" is the
	// direct-message consumer (consumers.SinceDM), and "@presence" asks for the
	// presence consumer to be made anew (consumers.SincePresence: a new session
	// that has not read the presence stream yet).
	Since map[string]uint64 `json:"since,omitempty"`
	// Session is the session's own part of the agent name (#163): 26 characters
	// of lower-case base32, sent only while the host key is shared. Absent is
	// valid; a present one that does not fit refuses the login, since ignoring
	// it would put two sessions back on one name.
	Session string `json:"session,omitempty"`
	// Project is the host's project word of its readable name (#413): one
	// lower-case word, at most 24 characters, dropped when it does not fit —
	// it names a repository and proves nothing (the alias counts only from
	// the service's record, the owner's decision 6).
	Project string `json:"project,omitempty"`
	// Trusted are the host's MM_TRUSTED_HUMANS names; the attestation
	// vouches for them (attest.go).
	Trusted []string `json:"trusted,omitempty"`
	// TrustedCut says the host itself dropped invalid names or truncated
	// its list before sending; the attestation's cut is then true.
	TrustedCut bool `json:"trusted_cut,omitempty"`
}

// Consumers makes the push consumers an agent reads from (consumers.Manager).
// The service calls it after it built a credential and before it answers:
// an error refuses the login, since a credential without its consumers would
// look whole. It also removes the consumers of channels no longer in the
// credential.
type Consumers interface {
	// ReconcileGoals also says whether this login made or checked the agent's
	// goals consumer for its home: only then may the credential read
	// deliver.<agent>.goals (RT-6.46 step 4).
	// The consumers carry the identity in their metadata, for the brake's sweep (#336).
	ReconcileGoals(ctx context.Context, agent, owner string, id consumers.Identity, channels []string, home string,
		since map[string]uint64) (goals bool, err error)
}

// AnchorReader is an optional part of what SetAnchors is given (directory.Anchors has it): the
// anchor the directory holds for a `sub`, read without writing, so the emergency brake holds a
// known identity by its anchor before the login writes anything (#336).
type AnchorReader interface {
	Known(ctx context.Context, sub string) (anchor string, ok bool, err error)
}

// anchorOf is the identity's anchor: the owner's name without a directory,
// else the one the directory holds or gives a new identity (RT-6.39 step 2).
// A new identity's first anchor, just written, is refused when a brake line
// names it (#336); the anchor comes back with the error for the log.
func (s *Service) anchorOf(ctx context.Context, id token.Identity) (string, error) {
	anchor := id.Owner
	if ah := s.anchorHook(); ah != nil {
		var err error
		if anchor, err = ah.Anchor(ctx, id.Subject, id.Owner); err != nil {
			return "", fmt.Errorf("%w: anchor: %v", token.ErrDirectory, err)
		}
	}
	if by := s.brake.Holds("", anchor); by != "" {
		s.logHold(by, id, anchor)
		return anchor, ErrStopped
	}
	return anchor, nil
}

// admitted refuses a token outside the bus's member group (ErrNotMember, ADR-032 point 3), then an
// identity the emergency brake holds (braked).
func (s *Service) admitted(ctx context.Context, id token.Identity) error {
	if !token.InGroup(id.Groups, s.cfg.MemberGroup) {
		return ErrNotMember
	}
	return s.braked(ctx, id)
}

// braked refuses an identity the emergency brake holds (RT-6.39 step 4): by its `sub` and by the
// anchor the directory holds for it (without a directory its username, as before ADR-016). Since
// 0.113.0 today's username alone holds nothing (#336): a new identity is held once its first anchor
// is written. It reads the directory only when the brake has a line, and a read that fails refuses
// the login.
func (s *Service) braked(ctx context.Context, id token.Identity) error {
	if !s.brake.Keyed() {
		return nil
	}
	known := id.Owner
	if ah := s.anchorHook(); ah != nil {
		known = ""
		if ar, ok := ah.(AnchorReader); ok {
			a, ok, err := ar.Known(ctx, id.Subject)
			if err != nil {
				return fmt.Errorf("%w: anchor: %v", token.ErrDirectory, err)
			}
			if ok {
				known = a
			}
		}
	}
	by := s.brake.Holds(id.Subject, known)
	if by == "" {
		return nil
	}
	s.logHold(by, id, known)
	return ErrStopped
}

// logHold logs a hold of the brake with the key that matched. Agent and console
// logins alike (#336).
func (s *Service) logHold(by string, id token.Identity, anchor string) {
	s.log.Warn("emergency brake", "event", "held", "by", by, "owner", id.Owner, "sub", id.Subject, "anchor", anchor)
}

// reconcile makes the agent's consumers and, when this login did not make or check its goals
// consumer (a goals consumer it could not remove or update may still carry another home's
// record), denies the credential deliver.<agent>.goals (RT-6.46 step 4).
func (s *Service) reconcile(ctx context.Context, uc *jwt.UserClaims, agent, owner string, id consumers.Identity,
	channels []string, home string, since map[string]uint64) error {
	goals := false
	if c := s.consumerHook(); c != nil {
		var err error
		if goals, err = c.ReconcileGoals(ctx, agent, owner, id, channels, home, since); err != nil {
			return fmt.Errorf("consumers could not be made: %w", err)
		}
	}
	if !goals {
		denyGoals(&uc.Permissions, agent)
	}
	return nil
}

// Reasons a connection is refused, besides those of the token check. The
// text goes back to the NATS server, which logs it.
var (
	ErrRequest = errors.New("malformed auth request")
	ErrNoNkey  = errors.New("the host's nkey is missing or did not sign the nonce")
)

// Service answers auth callout requests.
type Service struct {
	bg       background // the requests in work and what runs after an answer (plan B's records)
	cfg      Config
	issuer   nkeys.KeyPair // signs responses and user JWTs: the account's key
	xkey     nkeys.KeyPair // decrypts requests, encrypts responses; nil: plain
	verifier Verifier
	channels Channels
	brake    *Brake
	log      *slog.Logger
	now      func() time.Time
	pending  chan struct{}
	limit    *sources // the requests per source (#652, limit.go)

	subMu    sync.Mutex          // guards subLocks
	subLocks map[string]*subLock // one lock per identity while its account record is written

	cmu sync.RWMutex
	// aliasMu makes the readable name's scan-and-publish one critical section
	// (#413, #523's read 2): two concurrent logins cannot take one name; a
	// channel so the wait hears the context and never gates a login.
	aliasMu    chan struct{}
	consumers  Consumers            // nil: none are made
	anchors    Anchors              // nil: the anchor is the owner's name, as before ADR-016
	attester   Attester             // nil: no attestation is published
	trust      Trust                // nil: a trusted name is its own anchor
	trustIndex TrustIndex           // nil: no trust index is written (RT-6.43 step 3)
	watcher    Watcher              // nil: no theft detection (#154 step 3)
	noticer    Noticer              // nil: no owner's notice is published (#154 step 3)
	store      NoticeStore          // nil: no notice is kept for the console (RT-6.34)
	nmu        sync.Mutex           // guards notices
	notices    map[string]time.Time // notice key -> when it was published
	persons    personHooks          // the console's path (person.go); unset: none issued
	planb      planBHook            // plan B's switches (planb.go); unset: no record is written
}

// SetAnchors sets where anchors come from. nil (the default) takes the
// owner's preferred_username, which is what the directory gives every
// identity known before the import: names and presence tokens are the same.
func (s *Service) SetAnchors(a Anchors) {
	s.cmu.Lock()
	defer s.cmu.Unlock()
	s.anchors = a
}

func (s *Service) anchorHook() Anchors {
	s.cmu.RLock()
	defer s.cmu.RUnlock()
	return s.anchors
}

// SetConsumers sets the consumer management. nil (the default) makes none and
// is for unit tests of this package only: the service's wiring (app.RunCallout)
// always sets it, since a credential without consumer management is not
// reconciled or braked.
func (s *Service) SetConsumers(c Consumers) {
	s.cmu.Lock()
	defer s.cmu.Unlock()
	s.consumers = c
}

func (s *Service) consumerHook() Consumers {
	s.cmu.RLock()
	defer s.cmu.RUnlock()
	return s.consumers
}

// New returns a service. issuer is the account's signing key pair (its
// public key is the auth_callout issuer in the server's configuration); xkey
// may be nil only when the server sends requests unencrypted, which the
// caller allows explicitly; brake may be nil.
func New(cfg Config, issuer, xkey nkeys.KeyPair, v Verifier, ch Channels, brake *Brake, log *slog.Logger) (*Service, error) {
	if err := cmp.Or(cfg.check(), cfg.Limit.check()); err != nil {
		return nil, err
	}
	if pub, err := issuer.PublicKey(); err != nil || !nkeys.IsValidPublicAccountKey(pub) {
		return nil, errors.New("callout: the issuer must be an account key pair")
	}
	if xkey != nil {
		if pub, err := xkey.PublicKey(); err != nil || !nkeys.IsValidPublicCurveKey(pub) {
			return nil, errors.New("callout: the xkey must be a curve key pair")
		}
	}
	if v == nil || ch == nil || log == nil {
		return nil, errors.New("callout: verifier, channels and logger must be set")
	}
	if strings.Trim(cfg.MemberGroup, "/ ") == "" {
		return nil, errors.New("callout: the bus's member group must be set (CB_AUTH_MEMBER_GROUP)")
	}
	if cfg.Limit.Off {
		log.Warn("auth callout", "event", "no limit per source",
			"reason", "CB_AUTH_CALLOUT_RATE=0: every request reaches the token check (#652)")
	}
	return &Service{cfg: cfg, issuer: issuer, xkey: xkey, verifier: v, channels: ch, brake: brake,
		log: log, now: time.Now, pending: make(chan struct{}, MaxPending),
		limit: newSources(cfg.Limit, log), aliasMu: make(chan struct{}, 1)}, nil
}

// Subject is where the NATS server sends auth callout requests.
const Subject = "$SYS.REQ.USER.AUTH"

// Serve subscribes on nc (a connection as one of the server's auth_users)
// until ctx ends. Requests are answered concurrently, at most MaxPending at
// a time; one that finds no free slot within its timeout is dropped and the
// server times it out.
func (s *Service) Serve(ctx context.Context, nc *nats.Conn) error {
	sub, err := nc.QueueSubscribe(Subject, "authd", func(m *nats.Msg) {
		// Counted before the answer can be sent, so whoever waits after a
		// login finds its request and what that leaves for later.
		s.bg.add()
		go func() {
			defer s.bg.done()
			select {
			case s.pending <- struct{}{}:
			case <-time.After(s.cfg.Timeout):
				s.log.Warn("auth callout", "event", "dropped", "reason", "too many requests at once")
				return
			case <-ctx.Done():
				return
			}
			defer func() { <-s.pending }()
			s.handle(ctx, m)
		}()
	})
	if err != nil {
		return err
	}
	<-ctx.Done()
	err = sub.Drain()
	// A plan B record still being written goes on for a moment (its own
	// context ends in planBWriteTimeout); one that does not finish heals at
	// the next credential.
	select {
	case <-s.bg.idle():
	case <-time.After(planBWriteTimeout + time.Second):
	}
	return err
}

func (s *Service) handle(ctx context.Context, m *nats.Msg) {
	now := s.now()
	data, serverXKey, err := s.open(m)
	if err != nil {
		s.log.Warn("auth callout", "event", "unanswered", "reason", err.Error())
		return // without a readable request there is nobody to answer
	}
	req, err := s.request(data, now)
	if err != nil {
		s.log.Warn("auth callout", "event", "unanswered", "reason", err.Error())
		return
	}
	who := []any{"server_id", req.Server.ID, "client_host", req.ClientInformation.Host, "user_nkey", req.UserNkey}

	serve := ctx
	later := &afterAnswer{}
	ctx, cancel := context.WithDeadline(context.WithValue(ctx, afterAnswerKey{}, later), deadline(now, s.cfg.Timeout, req.Expires))
	defer cancel()
	// What may follow the answer (plan B's records) runs with its own short
	// context once it is sent, whatever way handle ends.
	defer later.run(serve, &s.bg)
	userJWT, more, err := s.answer(ctx, req, now)
	who = append(who, more...)

	resp := jwt.NewAuthorizationResponseClaims(req.UserNkey)
	resp.Audience = req.Server.ID
	resp.IssuedAt = now.Unix()
	switch {
	case errors.Is(err, ErrTooMany):
		resp.Error = err.Error() // logged by the limit, not once per request
	case err != nil:
		resp.Error = err.Error()
		s.log.Info("auth callout", append([]any{"event", "refused"}, append(who, "reason", err.Error())...)...)
	default:
		resp.Jwt = userJWT
		s.log.Info("auth callout", append([]any{"event", "issued"}, who...)...)
	}
	out, err := resp.Encode(s.issuer)
	if err != nil {
		s.log.Error("auth callout", "event", "unanswered", "reason", "cannot sign the response: "+err.Error())
		return
	}
	if serverXKey != "" {
		sealed, err := s.xkey.Seal([]byte(out), serverXKey)
		if err != nil {
			s.log.Error("auth callout", "event", "unanswered", "reason", "cannot encrypt the response: "+err.Error())
			return
		}
		_ = m.Respond(sealed)
		return
	}
	_ = m.Respond([]byte(out))
}

// answer is authorize behind the limit per source (#652): a source over its
// limit is refused before the token is checked, and a refused login weighs
// FailureWeight requests, unless the service caused the refusal itself.
func (s *Service) answer(ctx context.Context, req *jwt.AuthorizationRequestClaims, now time.Time) (string, []any, error) {
	host := req.ClientInformation.Host
	if !s.limit.admit(host, now) {
		return "", nil, ErrTooMany
	}
	userJWT, more, err := s.authorize(ctx, req, now)
	if err != nil && !ownFault(err) {
		s.limit.failed(host, now)
	}
	return userJWT, more, err
}

// ownFault: the service's own deadline or the chat not answering, not the
// client's doing. Such a refusal weighs one request, so an honest team behind
// one address is not held after an outage. (A JWKS that cannot be fetched
// shows as an unknown key, which a bad token shows too: that one weighs ten.)
func ownFault(err error) bool {
	return errors.Is(err, context.DeadlineExceeded) || errors.Is(err, context.Canceled) ||
		errors.Is(err, token.ErrDirectory)
}

type afterAnswerKey struct{}

// planBWriteTimeout bounds the plan B records written after an answer.
const planBWriteTimeout = 3 * time.Second

// afterAnswer collects what authorize leaves until the answer is sent.
type afterAnswer struct{ fns []func(context.Context) }

func (a *afterAnswer) add(f func(context.Context)) { a.fns = append(a.fns, f) }

// run starts each in the background with a context of its own, so the
// credential waits for none of them.
func (a *afterAnswer) run(parent context.Context, bg *background) {
	for _, f := range a.fns {
		bg.add()
		go func() {
			defer bg.done()
			c, cancel := context.WithTimeout(context.WithoutCancel(parent), planBWriteTimeout)
			defer cancel()
			f(c)
		}()
	}
}

// background counts the requests in work and what they start after their
// answer. Unlike a sync.WaitGroup it may be waited on while work is still
// being added: a WaitGroup's Add from zero must not run beside a Wait, and
// Serve's end does just that, as does whoever waits after a login.
type background struct {
	mu   sync.Mutex
	n    int
	zero chan struct{} // closed when n falls back to 0
}

func (b *background) add() {
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.n == 0 {
		b.zero = make(chan struct{})
	}
	b.n++
}

func (b *background) done() {
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.n--; b.n == 0 {
		close(b.zero)
	}
}

// idle is closed once nothing is in work: at once when nothing is.
func (b *background) idle() <-chan struct{} {
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.n == 0 {
		c := make(chan struct{})
		close(c)
		return c
	}
	return b.zero
}

// deadline is the end of one request's work: the timeout, but never past the
// server's own request expiry, less the time to send the answer.
func deadline(now time.Time, timeout time.Duration, expires int64) time.Time {
	d := now.Add(timeout)
	if exp := time.Unix(expires, 0).Add(-answerMargin); exp.Before(d) {
		d = exp
	}
	return d
}

// open decrypts a request the server encrypted to this service's xkey. With
// an xkey configured, a plain request is refused: it would mean the server is
// configured otherwise than this service.
func (s *Service) open(m *nats.Msg) ([]byte, string, error) {
	serverXKey := m.Header.Get("Nats-Server-Xkey")
	switch {
	case s.xkey == nil && serverXKey == "":
		return m.Data, "", nil
	case s.xkey == nil:
		return nil, "", errors.New("encrypted request, but no xkey configured")
	case serverXKey == "":
		return nil, "", errors.New("plain request, but an xkey is configured")
	}
	data, err := s.xkey.Open(m.Data, serverXKey)
	return data, serverXKey, err
}

// request decodes a server's auth request and checks that a server signed it
// for itself, for the auth callout, and that it has not expired.
func (s *Service) request(data []byte, now time.Time) (*jwt.AuthorizationRequestClaims, error) {
	req, err := jwt.DecodeAuthorizationRequestClaims(string(data))
	switch {
	case err != nil:
		return nil, fmt.Errorf("request not signed: %w", err)
	case !nkeys.IsValidPublicServerKey(req.Issuer) || req.Issuer != req.Server.ID:
		return nil, errors.New("request not issued by the server it names")
	case req.Audience != requestAudience:
		return nil, errors.New("request for another audience")
	case req.Expires == 0 || now.Unix() >= req.Expires:
		return nil, errors.New("request expired or without expiry")
	}
	return req, nil
}

// authorize returns the user JWT for req, and log attributes without secrets.
func (s *Service) authorize(ctx context.Context, req *jwt.AuthorizationRequestClaims, now time.Time) (string, []any, error) {
	if userJWT, who, handled, err := s.otherPath(ctx, req, now); handled {
		return userJWT, who, err
	}
	opts := req.ConnectOptions
	var hello Hello
	if err := json.Unmarshal([]byte(opts.Token), &hello); err != nil || hello.Token == "" {
		return "", nil, ErrRequest
	}
	if hello.Session != "" && !sessionRE.MatchString(hello.Session) {
		return "", nil, ErrRequest
	}
	hello.Project = projectWord(hello.Project)
	host, err := hostKey(opts.Nkey, opts.SignedNonce, req.ClientInformation.Nonce)
	if err != nil {
		return "", nil, err
	}
	who := []any{"host_nkey", host}
	if err := s.brake.Stopped(); err != nil {
		return "", append(who, "brake", ByAll), err
	}
	id, err := s.verifier.Verify(ctx, hello.Token)
	if err != nil {
		return "", who, err
	}
	// Only the bus's members get a credential (CB_AUTH_MEMBER_GROUP) and the brake holds the identity
	// (#336), both before anything is read or written about it.
	if err := s.admitted(ctx, id); err != nil {
		return "", append(who, "owner", id.Owner, "sub", id.Subject), err
	}
	// A login is granted a home first (ADR-032 point 3): without one the directory is not written
	// (no identity, no anchor, no account index) and no name moves. Membership is the identity's
	// own (its `sub`), a read that needs no anchor.
	channels, refused, err := s.granted(ctx, id, hello)
	if err != nil {
		return "", append(who, "owner", id.Owner, "sub", id.Subject), err
	}
	anchor, err := s.anchorOf(ctx, id)
	if err != nil {
		return "", append(who, "owner", id.Owner, "sub", id.Subject, "anchor", anchor), err
	}
	agent := s.cfg.NamePrefix + name(anchor, host, hello.Session)
	who = append(who, "owner", id.Owner, "sub", id.Subject, "jti", id.ID, "agent", agent)
	if err := s.cfg.checkName(agent); err != nil {
		return "", who, err
	}
	if anchor != id.Owner {
		who = append(who, "anchor", anchor)
	}
	// The theft check needs the anchor (the notice's subject) and the agent
	// (its name): a copied session is refused, a copied host key reported, both
	// noticed for the owner (#154 step 3).
	w := s.watchTheft(host, id.SID, req.ClientInformation.Host)
	s.publishNotices(ctx, w, anchor, agent, host, id.SID, now)
	if w.session == theft.Copied {
		return "", append(who, "session", id.SID), ErrCopiedUse
	}
	// Only a credential that is issued writes the account index (ADR-032
	// point 3): a refused one leaves the directory as it is.
	if ai, ok := s.anchorHook().(AccountIndex); ok && id.Owner != "" {
		if err := ai.Account(ctx, id.Subject, id.Owner); err != nil {
			return "", append(who, "owner", id.Owner, "sub", id.Subject), accountIndexError(err)
		}
	}
	who = append(who, "channels", channels)
	// The hello's home as granted (RT-6.41): the record states the home the credential's crown
	// claim is for, and "" when the hello named none or the human is no member of it - the same
	// datum grant checked, never a claim of the agent beyond it.
	home := ""
	if hello.Home != "" && slices.Contains(channels, hello.Home) {
		home = hello.Home
	}

	uc := jwt.NewUserClaims(req.UserNkey)
	uc.Name = agent
	uc.Audience = s.cfg.Account
	uc.IssuedAt = now.Unix()
	uc.Expires = now.Add(Lifetime).Unix()
	uc.Permissions = s.cfg.Subjects.permissions(agent, anchor, hello.Home, channels)
	uc.Limits.Subs = maxSubs
	uc.Limits.Payload = maxPayload
	// A plain NATS connection or the server's WebSocket listener (wss:// through an
	// HTTPS gateway, #658): the rights above are the same on both, and the sender
	// suite runs over each (native_sender_test.go). No leafnode, MQTT or in-process.
	uc.AllowedConnectionTypes.Add(jwt.ConnectionTypeStandard, jwt.ConnectionTypeWebsocket)
	uc.Tags.Add("owner:"+id.Owner, "host-nkey:"+host)
	if id.Approver {
		uc.Tags.Add("approver")
	}
	vr := jwt.CreateValidationResults()
	uc.Validate(vr)
	if errs := vr.Errors(); len(errs) > 0 {
		return "", who, fmt.Errorf("user JWT invalid: %w", errs[0])
	}
	if err := s.reconcile(ctx, uc, agent, id.Owner, consumers.Identity{Anchor: anchor, Sub: id.Subject}, channels, home, hello.Since); err != nil {
		return "", who, err
	}
	// Encode stamps uc.IssuedAt anew from its own clock read, which can lie a
	// second after now; Expires stays now+Lifetime. What is attested and recorded
	// therefore takes the check time now, so exp-iat is exactly Lifetime.
	userJWT, err := uc.Encode(s.issuer)
	if err != nil {
		return "", who, err
	}
	if at, tr := s.attestHooks(); at != nil {
		att, err := s.issueAliasAndAttest(ctx, at, tr, agent, home,
			id.Owner, hello, anchor, now, uc.Expires)
		if err != nil {
			return "", who, fmt.Errorf("attestation: %w", err)
		}
		// The channels granted, with the chat's ids (RT-6.39 step 6).
		if err := s.channelRecord(ctx, at, agent, channels, now.Unix(), uc.Expires); err != nil {
			return "", who, fmt.Errorf("%w: channel record: %v", token.ErrDirectory, err)
		}
		// Beside it, after it: why an asked-for home was not granted, when it is
		// halted or retired (RT-6.50 step 8).
		s.homeStateRecord(ctx, at, agent, id.Subject, refused, now.Unix(), uc.Expires)
		// The trust index an operator's credential reads (RT-6.43 step 3).
		if ix := s.trustIndexHook(); ix != nil {
			if err := s.indexTrust(ctx, ix, att, channels); err != nil {
				return "", who, fmt.Errorf("%w: trust index: %v", token.ErrDirectory, err)
			}
		}
		// The record of the identity behind the login (RT-6.42 step 3, ADR-032 point 4).
		guard, _ := s.anchorHook().(TokenGuard)
		skipped, err := s.identityRecord(ctx, at, guard, id, &id.Approver, anchor, now.Unix(), uc.Expires)
		if err != nil {
			return "", who, fmt.Errorf("identity record: %w", err)
		}
		if skipped != "" {
			s.log.Info("auth callout", "event", "identity record kept", "sub", id.Subject, "reason", skipped)
		}
	}
	// Plan B's record for hosts before 0.118.0 (RT-6.39 step 5): written
	// beside the credential, never a reason to refuse it.
	// With the answer's own deadline, handle runs it after the answer is
	// sent; a direct caller gets it at once.
	if later, ok := ctx.Value(afterAnswerKey{}).(*afterAnswer); ok {
		later.add(func(c context.Context) { s.publishPlanB(c, agent, channels, now) })
	} else {
		s.publishPlanB(ctx, agent, channels, now)
	}
	return userJWT, who, nil
}

// ErrNoHome refuses a login that is granted no channel at all (ADR-032 point 3): nothing is
// written to the directory and no name moves. The lobby and a public home count as granted.
var ErrNoHome = errors.New("login: no home granted; ask the home's owner to add you, or make one on the console's Homes page")

// granted is grant, refusing a login that gets no channel (ErrNoHome).
func (s *Service) granted(ctx context.Context, id token.Identity, h Hello) (channels, refused []string, err error) {
	if channels, refused, err = s.grant(ctx, id.Owner, id.Subject, h); err == nil && len(channels) == 0 {
		err = ErrNoHome
	}
	return channels, refused, err
}

// grant keeps of the asked-for channels those the human is a member of. The
// lobby, asked for by the flag or by its name, is one of them: the same
// lookup, the same rule as a home or a guest (a channel the directory does not
// hold is no membership). A refused wish is logged with its reason and the
// others are granted; a lookup that fails refuses the whole request, since a
// partial credential would look whole. refused are the well-formed channels
// the lookup said no to, for the home state record (RT-6.50 step 8).
func (s *Service) grant(ctx context.Context, owner, sub string, h Hello) (granted, refused []string, err error) {
	refuse := func(ch, why string) {
		s.log.Info("auth callout", "event", "channel refused", "owner", owner,
			"channel", fmt.Sprintf("%.64q", ch), "reason", why)
	}
	guests := h.Guests
	if len(guests) > MaxGuests {
		for _, ch := range guests[MaxGuests:] {
			refuse(ch, "more than 16 guest channels")
		}
		guests = guests[:MaxGuests]
	}
	wish := append([]string{h.Home}, guests...)
	if h.Lobby {
		switch {
		case s.cfg.Lobby == "":
			s.log.Warn("auth callout", "event", "lobby not configured", "owner", owner,
				"asked", fmt.Sprintf("%.64q", h.LobbyName), "reason", "CB_AUTH_LOBBY is unset: no lobby is granted")
		case h.LobbyName != "" && h.LobbyName != s.cfg.Lobby:
			s.log.Warn("auth callout", "event", "lobby names another channel", "owner", owner,
				"asked", fmt.Sprintf("%.64q", h.LobbyName), "lobby", fmt.Sprintf("%.64q", s.cfg.Lobby),
				"reason", "the hello names another lobby than CB_AUTH_LOBBY: that channel is granted instead")
		}
		if s.cfg.Lobby != "" {
			wish = append(wish, s.cfg.Lobby)
		}
	}
	var ask []string
	seen := map[string]bool{}
	for _, ch := range wish {
		if ch == "" || seen[ch] {
			continue
		}
		seen[ch] = true
		if err := checkToken(ch); err != nil {
			refuse(ch, err.Error())
			continue
		}
		ask = append(ask, ch)
	}
	if len(ask) > 0 {
		var member map[string]bool
		if ic, ok := s.channels.(IdentityChannels); ok {
			member, err = ic.MembershipsFor(ctx, owner, sub, ask)
		} else {
			member, err = s.channels.Memberships(ctx, owner, ask)
		}
		if err != nil {
			return nil, nil, fmt.Errorf("%w: membership: %v", token.ErrDirectory, err)
		}
		for _, ch := range ask {
			if member[ch] {
				granted = append(granted, ch)
			} else {
				refuse(ch, "not a member")
				refused = append(refused, ch)
			}
		}
	}
	return granted, refused, nil
}

// hostKey checks that the host holds the user nkey it names: its signature
// over the server's nonce. The server sends a nonce when it has an nkey user
// configured (the service's own).
func hostKey(pub, sig, nonce string) (string, error) {
	if !nkeys.IsValidPublicUserKey(pub) || sig == "" || nonce == "" {
		return "", ErrNoNkey
	}
	kp, err := nkeys.FromPublicKey(pub)
	if err != nil {
		return "", ErrNoNkey
	}
	raw, err := base64.RawURLEncoding.DecodeString(sig)
	if err != nil {
		if raw, err = base64.StdEncoding.DecodeString(sig); err != nil {
			return "", ErrNoNkey
		}
	}
	if kp.Verify([]byte(nonce), raw) != nil {
		return "", ErrNoNkey
	}
	return pub, nil
}

var lowerBase32 = base32.NewEncoding("abcdefghijklmnopqrstuvwxyz234567").WithPadding(base32.NoPadding)

// name is the agent's name: 128 bits of SHA-256 over owner and host nkey,
// 26 characters of base32 in lower case. Stable for one host process (its
// nkey) of one owner. 128 bits make finding a name for a given owner and key
// (a preimage) take 2^128 tries, but two names of an attacker's own choosing
// can collide in about 2^64, so the name never proves an owner: the owner is
// pinned in the presence subject (perms.go).
func name(owner, hostNkey, session string) string {
	b := owner + "\x00" + hostNkey
	if session != "" {
		// The session's own part (#163): two sessions of one owner on one shared
		// host key are two agents. Self-stated, so it separates honest sessions
		// only; the theft guard keys on the nkey and the Keycloak session, never
		// on this.
		b += "\x00" + session
	}
	h := sha256.Sum256([]byte(b))
	return lowerBase32.EncodeToString(h[:16])[:NameHashLen]
}

// sessionRE is the session part's form (#163): 26 characters of lower-case
// base32, the same alphabet and length as the name's digest.
var sessionRE = regexp.MustCompile(`^[a-z2-7]{26}$`)

// ErrNotMember refuses a token of a person outside the bus's group (CB_AUTH_MEMBER_GROUP).
var ErrNotMember = errors.New("login: not a member of the bus's group; ask an administrator to add you to it")

// ErrNameHeld refuses a login whose username another identity holds in the
// account index; an administrator confirms the move (`authd dir account set`).
var ErrNameHeld = errors.New("the chat name is held by another identity; an administrator must confirm the move")

// ErrBadUsername refuses a login whose `preferred_username` the bus cannot use
// as a name (RT-6.39: 1 to 64 characters).
var ErrBadUsername = errors.New("the token's preferred_username is no usable bus name (1 to 64 characters)")

// accountIndexError is the refusal for a failed account index step: a held
// name and an unusable one say so, anything else is the directory's fault.
func accountIndexError(err error) error {
	switch {
	case errors.Is(err, directory.ErrNameHeld):
		return ErrNameHeld
	case errors.Is(err, directory.ErrBadKey):
		return ErrBadUsername
	}
	return fmt.Errorf("%w: account index: %v", token.ErrDirectory, err)
}
