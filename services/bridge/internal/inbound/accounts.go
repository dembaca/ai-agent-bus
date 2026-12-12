package inbound

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"maps"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/dembaca/choirbus/services/bridge/internal/mm"
)

// IdentityConsumer is the bridge's own consumer of the login service's identity
// records (RT-6.42 step 3, ADR-032), made by the bridge at every start.
const IdentityConsumer = "bridge_identity"

// IdentityFilter is the consumer's filter: each person's identity record
// (presence.identity.<token>.v1, the token the anchor with "." as "~"). The
// bridge's create right names the consumer and the filter
// ($JS.API.CONSUMER.CREATE.PRESENCE.bridge_identity.presence.identity.*.v1): it
// can make or change no other consumer, and read nothing but what the login
// service alone writes.
const IdentityFilter = "presence.identity.*.v1"

// The bridge's own consumer: an idle heartbeat says nothing is pending, and a
// consumer nobody listens to is gone after the threshold, before the next.
const (
	accountsHeartbeat = 5 * time.Second
	accountsInactive  = 30 * time.Second
)

// The binding sweep's defaults: at most one sweep a minute after the identity
// set changed, and one every 15 minutes whatever happened; users per page.
const (
	sweepDebounce = time.Minute
	sweepEvery    = 15 * time.Minute
	sweepPage     = 200
	sweepPages    = 5000 // a bound against a server that never ends a listing
)

func (a *Accounts) beats() (heartbeat, inactive time.Duration) {
	heartbeat, inactive = a.Heartbeat, a.Inactive
	if heartbeat == 0 {
		heartbeat = accountsHeartbeat
	}
	if inactive == 0 {
		inactive = accountsInactive
	}
	return heartbeat, inactive
}

// UserLister reads the accounts page by page with the bridge's admin token
// (mm.Client.ListUsers): only that token sees how an account logs in.
type UserLister interface {
	ListUsers(ctx context.Context, page, perPage int) ([]mm.User, error)
}

// binding is one Mattermost account proven to be a person's, as the sweep found it.
type binding struct {
	anchor, username, authService, authData string
}

// Accounts maps a Mattermost account to the person's anchor (ADR-032). The
// login service writes one identity record per person on
// `presence.identity.<token>.v1` (Keycloak sub, optional LDAP id, anchor, the
// approver mark and times) and knows no Mattermost account; the bridge proves
// the binding itself: an account is a person's when it logs in as openid with
// auth_data equal to the record's sub, or as ldap with auth_data equal to its
// ldap_id (Bound), never by name. The bridge's binding sweep (Sweep) reads all
// accounts with its admin token and keeps the ones that prove out; Anchor,
// Record and Owner answer nothing until its first sweep finished. The record's
// `exp` and `approver` are the reader's to judge: a record past its exp still
// names the person, it only approves nothing (point 8). Two records that claim
// one sub or ldap_id bind nobody.
//
// At every start the bridge makes its consumer bridge_identity with a fresh
// delivery subject (deliver.bridge.identity.<nonce>): deliver last per
// subject, ack none, an idle heartbeat, gone 30 s after nobody listens. It
// holds no delete right. A consumer of that name that is still there (a
// restart within the threshold) refuses the new config, or would hand out
// nothing again: the bridge then stays unsubscribed for the threshold, so the
// old one goes, and creates again. The map is caught up at the
// first delivery with nothing pending, or at the first idle heartbeat (sent
// only when nothing is); until then no home carries or signals. A consumer
// that goes silent (NATS was away past the threshold) is replaced by a new one.
type Accounts struct {
	Log     *slog.Logger
	Deliver string        // deliver.bridge.identity: the stem of the delivery subject
	Stream  string        // "PRESENCE"
	Ready   chan struct{} // closed once the first consumer is made (tests wait on it)
	// Heartbeat and Inactive set the consumer's idle heartbeat (5 s) and its
	// inactive threshold (30 s); the tests shorten them.
	Heartbeat, Inactive time.Duration
	// Users lists the accounts for the sweep; nil without an admin token: no
	// account binds then. Debounce (1 min) and Every (15 min) set the sweep's
	// pace; the tests shorten them.
	Users           UserLister
	Debounce, Every time.Duration

	mu       sync.Mutex
	ids      map[string]Identity // every person's newest record, by anchor
	staging  map[string]Identity // a new consumer's records until it caught up
	bySub    map[string][]string // anchors by sub
	byLdap   map[string][]string // anchors by ldap_id
	bindings map[string]binding  // Mattermost user id -> the proven binding
	swept    bool                // a sweep finished since the start
	caughtUp bool
	read     bool // caught up once since the start (caughtUp goes false at each new consumer)
	watch    []chan struct{}
	kick     chan struct{}
	// fresh are the anchors whose first record came after the last sweep began
	// (#856): their binding is pending until the next sweep ends, and their
	// arrival asks for that sweep at once (urgent), not after the debounce.
	fresh  map[string]bool
	urgent bool
}

// Watch is told when an account may have become bound anew: a sweep that
// found a binding new or changed, or the first one. A sweep that finds
// everything as it was tells nothing. The home keeper adds a person to their
// homes' channels then, not only every 15 minutes (#318).
func (a *Accounts) Watch() <-chan struct{} {
	c := make(chan struct{}, 1)
	a.mu.Lock()
	a.watch = append(a.watch, c)
	a.mu.Unlock()
	return c
}

// changed tells every watcher, without waiting; a.mu is held.
func (a *Accounts) changed() {
	for _, c := range a.watch {
		select {
		case c <- struct{}{}:
		default:
		}
	}
}

// kicks returns the channel that asks for a sweep; a.mu is held.
func (a *Accounts) kicks() chan struct{} {
	if a.kick == nil {
		a.kick = make(chan struct{}, 1)
	}
	return a.kick
}

// wake asks for a sweep, without waiting; a.mu is held.
func (a *Accounts) wake() {
	select {
	case a.kicks() <- struct{}{}:
	default:
	}
}

// anchorOfLocked is the anchor the identity records give a login, "" when no
// record or more than one claims it; a.mu is held.
func (a *Accounts) anchorOfLocked(authService, authData string) string {
	if authData == "" {
		return ""
	}
	var anchors []string
	switch authService {
	case "openid":
		anchors = a.bySub[authData]
	case "ldap":
		anchors = a.byLdap[authData]
	}
	if len(anchors) != 1 {
		return ""
	}
	return anchors[0]
}

// Bound is the anchor a post of the Mattermost account userID goes out
// under (RT-6.42 step 3): the anchor of the identity whose sub equals
// authData when authService is "openid", or whose ldap_id does when it is
// "ldap", as Mattermost shows them now; "" for an empty authData, another
// way of logging in, no identity, and two identities claiming the same value.
// Names prove nothing; userID takes no part.
func (a *Accounts) Bound(userID, authService, authData string) string {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.anchorOfLocked(authService, authData)
}

// bindingOf is an account's binding with the anchor the records give it now;
// a.mu is held.
func (a *Accounts) bindingOf(userID string) (binding, bool) {
	b, ok := a.bindings[userID]
	if !a.swept || !ok {
		return binding{}, false
	}
	b.anchor = a.anchorOfLocked(b.authService, b.authData)
	return b, b.anchor != ""
}

// Anchor is the anchor bound to a Mattermost user id, "" when unbound or
// before the first sweep finished.
func (a *Accounts) Anchor(userID string) string {
	a.mu.Lock()
	defer a.mu.Unlock()
	b, _ := a.bindingOf(userID)
	return b.anchor
}

// Record is the identity record of the person an account is bound to, with the
// account's username as Name: false before the first sweep and the records are
// read, and for an unbound account. The record's `exp` and `approver` are the
// reader's to judge: the history read answers it beside each post, and the
// session applies RT-6.42's freshness rule as it does to a live person's event.
func (a *Accounts) Record(userID string) (Account, bool) {
	a.mu.Lock()
	defer a.mu.Unlock()
	b, ok := a.bindingOf(userID)
	if !a.caughtUp || !ok {
		return Account{}, false
	}
	id := a.ids[b.anchor]
	return Account{Account: userID, Anchor: b.anchor, Name: b.username, Approver: id.Approver,
		TokenIat: id.TokenIat, Iat: id.Iat, Exp: id.Exp}, true
}

// Owner is the Mattermost user id bound to anchor, the other way round from
// Anchor (RT-6.44: an agent bot's owner). "" until the records are read and a
// sweep finished, for an anchor no account is bound to, and for one that more
// than one account is bound to: never a guess.
func (a *Accounts) Owner(anchor string) string {
	if anchor == "" {
		return ""
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	if !a.caughtUp || !a.swept {
		return ""
	}
	owner := ""
	for uid := range a.bindings {
		if b, ok := a.bindingOf(uid); !ok || b.anchor != anchor {
			continue
		}
		if owner != "" {
			return ""
		}
		owner = uid
	}
	return owner
}

// Pending says whether the binding of anchor may still come (#856): the
// records are not read or not swept yet, or the anchor's first record came
// after the last sweep began. False without an admin token (nothing binds) and
// for an anchor the last sweep saw: unbound then is final.
func (a *Accounts) Pending(anchor string) bool {
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.Users == nil {
		return false
	}
	return !a.caughtUp || !a.swept || a.fresh[anchor]
}

// CaughtUp says the consumer has handed out every record it holds and, with an
// admin token, that the first sweep finished.
func (a *Accounts) CaughtUp() bool {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.caughtUp && (a.Users == nil || a.swept)
}

// Sweep proves the bindings: at the start (once the identities are read), then
// whenever the identity set changed, at most once a Debounce, and every Every,
// until ctx ends. Without Users it does nothing.
func (a *Accounts) Sweep(ctx context.Context) {
	if a.Users == nil {
		return
	}
	debounce, every := a.Debounce, a.Every
	if debounce == 0 {
		debounce = sweepDebounce
	}
	if every == 0 {
		every = sweepEvery
	}
	tick := time.NewTicker(every)
	defer tick.Stop()
	a.mu.Lock()
	a.wake()
	kick := a.kicks()
	a.mu.Unlock()
	var last time.Time
	for {
		select {
		case <-ctx.Done():
			return
		case <-kick:
		case <-tick.C:
		}
		if wait := a.debounceWait(debounce, last); wait > 0 {
			select {
			case <-ctx.Done():
				return
			case <-time.After(wait):
			}
		}
		a.mu.Lock()
		read := a.read
		a.mu.Unlock()
		if !read {
			continue // the first catch-up wakes the sweep
		}
		last = time.Now()
		if err := a.sweep(ctx); err != nil && ctx.Err() == nil {
			a.Log.Warn("accounts: the sweep of the accounts failed; trying again", "error", err)
			time.AfterFunc(debounce, func() {
				a.mu.Lock()
				a.wake()
				a.mu.Unlock()
			})
		}
	}
}

// debounceWait is how long the sweep waits before it runs: the rest of the
// debounce since the last one, none for the first and none when a new person
// asked for it (urgent, #856), which it clears.
func (a *Accounts) debounceWait(debounce time.Duration, last time.Time) time.Duration {
	a.mu.Lock()
	urgent := a.urgent
	a.urgent = false
	a.mu.Unlock()
	if urgent || last.IsZero() {
		return 0
	}
	return debounce - time.Since(last)
}

// listAll pages through every account.
func (a *Accounts) listAll(ctx context.Context) ([]mm.User, error) {
	var all []mm.User
	for page := 0; page < sweepPages; page++ {
		users, err := a.Users.ListUsers(ctx, page, sweepPage)
		if err != nil {
			return nil, err
		}
		all = append(all, users...)
		if len(users) < sweepPage {
			return all, nil
		}
	}
	return nil, errors.New("accounts: the listing of the accounts does not end")
}

// sweep reads all accounts and keeps the bindings they prove; an account that
// is a bot, deactivated or a guest binds nothing. A failed read keeps the
// bindings as they were.
func (a *Accounts) sweep(ctx context.Context) error {
	// The people fresh when this sweep begins are the ones it settles: one that
	// arrives while it lists stays pending, for the sweep it asked for (#856).
	a.mu.Lock()
	settles := maps.Clone(a.fresh)
	a.mu.Unlock()
	users, err := a.listAll(ctx)
	if err != nil {
		return err
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	next := map[string]binding{}
	for _, u := range users {
		if u.IsBot || u.Deactivated || u.Guest {
			continue
		}
		if anchor := a.anchorOfLocked(u.AuthService, u.AuthData); anchor != "" {
			next[u.ID] = binding{anchor: anchor, username: u.Username, authService: u.AuthService, authData: u.AuthData}
		}
	}
	anew := !a.swept
	for uid, b := range next {
		if o, ok := a.bindings[uid]; !ok || o != b {
			anew = true
		}
	}
	a.bindings, a.swept = next, true
	for anchor := range settles {
		delete(a.fresh, anchor)
	}
	a.Log.Info("accounts: the accounts are swept", "accounts", len(users), "bound", len(next))
	if anew {
		a.changed()
	}
	return nil
}

// Run makes consumers and reads them until ctx ends.
func (a *Accounts) Run(ctx context.Context, nc *nats.Conn) error {
	for ctx.Err() == nil {
		err := a.consume(ctx, nc)
		if err == nil || ctx.Err() != nil {
			continue
		}
		wait := time.Second
		if errors.Is(err, errStale) {
			// unsubscribed now: the old consumer goes after its threshold
			heartbeat, inactive := a.beats()
			wait = inactive + heartbeat
			a.Log.Warn("accounts: the consumer of an earlier start is still there; waiting for it to go",
				"wait", wait.String(), "error", err)
		} else {
			a.Log.Error("accounts: the identity records cannot be read; trying again", "error", err)
		}
		select {
		case <-ctx.Done():
		case <-time.After(wait):
		}
	}
	return nil
}

// consume makes one consumer and reads it until it goes silent or ctx ends.
func (a *Accounts) consume(ctx context.Context, nc *nats.Conn) error {
	nonce := make([]byte, 8)
	if _, err := rand.Read(nonce); err != nil {
		return err
	}
	name := IdentityConsumer
	deliver := a.Deliver + "." + hex.EncodeToString(nonce)
	ch := make(chan *nats.Msg, 256)
	// the subscription first: a push consumer delivers to whom listens
	sub, err := nc.ChanSubscribe(deliver, ch)
	if err != nil {
		return fmt.Errorf("accounts: subscribe %s: %w", deliver, err)
	}
	defer func() { _ = sub.Unsubscribe() }()
	if err := nc.Flush(); err != nil {
		return fmt.Errorf("accounts: subscribe %s: %w", deliver, err)
	}
	// A new consumer reads every record afresh into a map of its own, which
	// replaces the old one once caught up: an account unbound while NATS was
	// away must not keep its old anchor. Until then no home carries.
	a.mu.Lock()
	a.staging, a.caughtUp = map[string]Identity{}, false
	a.mu.Unlock()
	if err := a.create(ctx, nc, name, deliver); err != nil {
		return err // errStale: Run waits the threshold, unsubscribed
	}
	if a.Ready != nil {
		select {
		case <-a.Ready:
		default:
			close(a.Ready)
		}
	}
	prefix := "$JS.ACK." + a.Stream + "." + name + "."
	heartbeat, _ := a.beats()
	// no message for three heartbeats: the consumer is gone, a new one
	silence := time.NewTimer(3 * heartbeat)
	defer silence.Stop()
	// Ack none: a delivery lost on the way shows only as a gap in the
	// consumer's sequence, in a delivery's or in the heartbeat's
	// Nats-Last-Consumer; a gap starts over with a new consumer.
	var last uint64
	for {
		select {
		case <-ctx.Done():
			return nil
		case <-silence.C:
			a.Log.Warn("accounts: the consumer went silent; making a new one", "consumer", name)
			return nil
		case m := <-ch:
			silence.Reset(3 * heartbeat)
			if m.Header.Get("Status") == "100" && strings.Contains(m.Header.Get("Description"), "Idle") {
				// the server's idle heartbeat: nothing is pending
				if seen, err := strconv.ParseUint(m.Header.Get("Nats-Last-Consumer"), 10, 64); err == nil && seen != last {
					a.Log.Warn("accounts: a record was lost on the way; making a new consumer",
						"consumer", name, "delivered", seen, "received", last)
					return nil
				}
				a.caught()
				continue
			}
			// Only a delivery of this consumer counts; what may be stored on a
			// record's subject at all is the login service's alone, and one
			// checks the subject.
			if m.Header.Get("Status") != "" || !strings.HasPrefix(m.Reply, prefix) {
				a.Log.Warn("accounts: not a delivery, dropped", "subject", m.Subject)
				continue
			}
			md, err := m.Metadata()
			if err != nil {
				a.Log.Warn("accounts: not a delivery, dropped", "subject", m.Subject)
				continue
			}
			if md.Sequence.Consumer != last+1 {
				a.Log.Warn("accounts: a record was lost on the way; making a new consumer",
					"consumer", name, "delivered", md.Sequence.Consumer, "received", last)
				return nil
			}
			last = md.Sequence.Consumer
			a.one(m.Subject, m.Data)
			if md.NumPending == 0 {
				a.caught()
			}
		}
	}
}

// create makes the consumer through the create API with the filter in the
// subject, the form the bridge's right names.
func (a *Accounts) create(ctx context.Context, nc *nats.Conn, name, deliver string) error {
	heartbeat, inactive := a.beats()
	body, err := json.Marshal(map[string]any{"stream_name": a.Stream, "action": "create", "config": map[string]any{
		"name": name, "filter_subject": IdentityFilter, "deliver_subject": deliver,
		"deliver_policy": "last_per_subject", "ack_policy": "none",
		"idle_heartbeat": int64(heartbeat), "inactive_threshold": int64(inactive),
	}})
	if err != nil {
		return err
	}
	rctx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	m, err := nc.RequestWithContext(rctx, "$JS.API.CONSUMER.CREATE."+a.Stream+"."+name+"."+IdentityFilter, body)
	if err != nil {
		return fmt.Errorf("accounts: create %s: %w", name, err)
	}
	var resp struct {
		Config *struct {
			DeliverSubject string `json:"deliver_subject"`
		} `json:"config"`
		Delivered struct {
			Consumer uint64 `json:"consumer_seq"`
		} `json:"delivered"`
		Error *struct {
			Code    int    `json:"code"`
			ErrCode int    `json:"err_code"`
			Desc    string `json:"description"`
		} `json:"error"`
	}
	if err := json.Unmarshal(m.Data, &resp); err != nil {
		return fmt.Errorf("accounts: create %s: %w", name, err)
	}
	switch {
	case resp.Error != nil && resp.Error.ErrCode == errConsumerExists:
		return fmt.Errorf("%w: %s", errStale, resp.Error.Desc)
	case resp.Error != nil:
		return fmt.Errorf("accounts: create %s: %d %s", name, resp.Error.Code, resp.Error.Desc)
	case resp.Delivered.Consumer > 0 || resp.Config == nil || resp.Config.DeliverSubject != deliver:
		// the create returned a consumer that already handed out records
		return fmt.Errorf("%w: it delivered %d before", errStale, resp.Delivered.Consumer)
	}
	return nil
}

// errConsumerExists is JetStream's "consumer already exists" (another config).
const errConsumerExists = 10148

// errStale: a consumer of the bridge's name from an earlier start is there.
var errStale = errors.New("accounts: a consumer of an earlier start")

// caught commits the new consumer's records over the old ones, once it caught
// up. The first catch-up, and a later one (a new consumer, as after a
// reconnect) that differs from the records held, wake the sweep.
func (a *Accounts) caught() {
	a.mu.Lock()
	defer a.mu.Unlock()
	anew := !a.read
	if a.staging != nil {
		anew = anew || !maps.EqualFunc(a.ids, a.staging, sameBinding)
		a.ids, a.staging = a.staging, nil
		a.reindex()
		a.Log.Info("accounts: the identity records are read", "identities", len(a.ids))
	}
	a.caughtUp, a.read = true, true
	if anew {
		a.wake()
	}
}

// sameBinding says whether two records of one person bind the same accounts:
// the anchor, the sub and the ldap_id. A login writes the record again with a
// new iat and exp, which changes no binding and wakes no sweep.
func sameBinding(a, b Identity) bool {
	return a.Anchor == b.Anchor && a.Sub == b.Sub && a.LdapID == b.LdapID
}

// reindex rebuilds the indexes by sub and by ldap_id; a.mu is held.
func (a *Accounts) reindex() {
	a.bySub, a.byLdap = map[string][]string{}, map[string][]string{}
	for anchor, id := range a.ids {
		a.bySub[id.Sub] = append(a.bySub[id.Sub], anchor)
		if id.LdapID != "" {
			a.byLdap[id.LdapID] = append(a.byLdap[id.LdapID], anchor)
		}
	}
}

func (a *Accounts) one(subject string, data []byte) {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.take(subject, data)
}

// take records one identity record; one that does not decode names nobody (the
// person it was for, by the subject's token, is unbound). a.mu is held.
func (a *Accounts) take(subject string, data []byte) {
	token, ok := identitySubject(subject)
	if !ok {
		a.Log.Warn("accounts: unexpected subject", "subject", subject)
		return
	}
	id, err := DecodeIdentity(subject, data)
	if err != nil {
		id = Identity{}
		a.Log.Warn("accounts: an identity record that does not decode; the person is unbound",
			"subject", subject, "error", err)
	}
	if a.staging != nil {
		if err != nil {
			delete(a.staging, strings.ReplaceAll(token, "~", "."))
			return
		}
		a.staging[id.Anchor] = id
		return
	}
	if a.ids == nil {
		a.ids = map[string]Identity{}
	}
	key := id.Anchor
	if err != nil {
		key = strings.ReplaceAll(token, "~", ".")
	}
	old, had := a.ids[key]
	if err != nil {
		delete(a.ids, key)
	} else {
		a.ids[key] = id
	}
	a.reindex()
	a.noteNew(key, had, err)
	if a.caughtUp && (err == nil && (!had || !sameBinding(old, id)) || err != nil && had) {
		a.wake()
	}
}

// noteNew marks a person the bridge did not know (#856): their binding is
// pending, and the sweep that proves it runs at once; a.mu is held.
func (a *Accounts) noteNew(key string, had bool, err error) {
	if !a.caughtUp || err != nil || had {
		return
	}
	if a.fresh == nil {
		a.fresh = map[string]bool{}
	}
	a.fresh[key], a.urgent = true, true
}

// identitySubject is the token of presence.identity.<token>.v1.
func identitySubject(subject string) (string, bool) {
	parts := strings.Split(subject, ".")
	if len(parts) != 4 || parts[0] != "presence" || parts[1] != "identity" || parts[3] != "v1" || parts[2] == "" {
		return "", false
	}
	return parts[2], true
}

// Identity is a decoded identity record (format v1).
type Identity struct {
	Sub      string // the Keycloak sub
	Anchor   string
	LdapID   string // "" when the person has none
	Approver bool
	TokenIat int64
	Iat      int64
	Exp      int64
}

// Account is what the history read and the permission DMs know of an
// account bound to a person: the person's record beside the account.
type Account struct {
	Account  string
	Anchor   string
	Name     string // the account's username
	Approver bool
	TokenIat int64
	Iat      int64
	Exp      int64
}

// anchorRE is the login service's anchor (services/auth directory.anchorRE).
var anchorRE = regexp.MustCompile(`^[a-z0-9][a-z0-9._-]{0,63}$`)

// identityFields are the record's fields; ldap_id alone is optional.
var (
	identityFields   = []string{"v", "sub", "anchor", "ldap_id", "approver", "token_iat", "iat", "exp"}
	identityRequired = []string{"v", "sub", "anchor", "approver", "token_iat", "iat", "exp"}
)

// DecodeIdentity decodes the record stored on subject strictly (RT-6.42 step
// 3, ADR-032): format v1, its fields and no other (ldap_id may be left out),
// no unknown or duplicate key, an anchor that fits anchorRE, and a subject
// whose token is that anchor with "." as "~". An empty message is refused; a
// JSON answer that landed on the subject (step 10) is never one.
func DecodeIdentity(subject string, data []byte) (Identity, error) {
	token, ok := identitySubject(subject)
	if !ok {
		return Identity{}, fmt.Errorf("subject %q is no identity subject", subject)
	}
	fields, err := strictObject(data, identityFields, identityRequired)
	if err != nil {
		return Identity{}, err
	}
	var rec Identity
	var v int
	for key, dst := range map[string]any{"v": &v, "sub": &rec.Sub, "anchor": &rec.Anchor,
		"ldap_id": &rec.LdapID, "approver": &rec.Approver, "token_iat": &rec.TokenIat,
		"iat": &rec.Iat, "exp": &rec.Exp} {
		raw, has := fields[key]
		if !has {
			continue
		}
		if string(raw) == "null" {
			return Identity{}, fmt.Errorf("%s is null", key)
		}
		if err := json.Unmarshal(raw, dst); err != nil {
			return Identity{}, fmt.Errorf("%s: %w", key, err)
		}
	}
	switch {
	case v != 1:
		return Identity{}, fmt.Errorf("format %d, not 1", v)
	case rec.Sub == "":
		return Identity{}, errors.New("sub is empty")
	case !anchorRE.MatchString(rec.Anchor):
		return Identity{}, fmt.Errorf("anchor %q", rec.Anchor)
	case strings.ReplaceAll(rec.Anchor, ".", "~") != token:
		return Identity{}, fmt.Errorf("subject token %q is not anchor %q", token, rec.Anchor)
	}
	return rec, nil
}

// strictObject splits one JSON object into its raw fields: every key in
// allowed, none twice, each of required present, nothing after the object.
func strictObject(data []byte, allowed, required []string) (map[string]json.RawMessage, error) {
	if len(bytes.TrimSpace(data)) == 0 {
		return nil, errors.New("an empty message")
	}
	dec := json.NewDecoder(bytes.NewReader(data))
	tok, err := dec.Token()
	if err != nil {
		return nil, err
	}
	if d, ok := tok.(json.Delim); !ok || d != '{' {
		return nil, errors.New("not an object")
	}
	ok := map[string]bool{}
	for _, k := range allowed {
		ok[k] = true
	}
	out := map[string]json.RawMessage{}
	for dec.More() {
		tok, err := dec.Token()
		if err != nil {
			return nil, err
		}
		key, _ := tok.(string)
		if !ok[key] {
			return nil, fmt.Errorf("unknown key %q", key)
		}
		if _, dup := out[key]; dup {
			return nil, fmt.Errorf("duplicate key %q", key)
		}
		var raw json.RawMessage
		if err := dec.Decode(&raw); err != nil {
			return nil, err
		}
		out[key] = raw
	}
	if _, err := dec.Token(); err != nil {
		return nil, err
	}
	if _, err := dec.Token(); !errors.Is(err, io.EOF) {
		return nil, errors.New("data after the object")
	}
	for _, k := range required {
		if _, has := out[k]; !has {
			return nil, fmt.Errorf("no %q", k)
		}
	}
	return out, nil
}
