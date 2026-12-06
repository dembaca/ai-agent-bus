// Package notices keeps each owner's theft notices for the operator console
// (RT-6.34, the ADR-015 addition of 2026-11-29 "a theft notice stays until its
// owner confirms it"). The login service is the bucket's only writer: one
// record per notice under the owner's anchor, delivered to each console login
// of that person by a consumer of its own (consumers.EnsurePerson), and the
// owner's confirmation ("Seen") taken on notice.confirm.<anchor token>.<login>,
// the one subject a person's credential may publish on. NATS says who sent it;
// the record is looked up under that anchor alone, so nobody confirms another
// owner's notice.
//
// A copied notice stays open until its owner confirms it or it is 30 days old
// (the bucket's age); a moved one is a report: it lives 24 hours and needs no
// confirmation. At most PerAnchor records per owner; at the cap the oldest
// confirmed or past its life goes first, then the oldest open moved one, and
// an open copied one only when nothing else is left, so a thief's stream of
// moves cannot push out the copy. A refused confirmation is counted, never
// answered (the person's credential holds no inbox, and the console learns the
// outcome from the record itself), and logged; a refusal over the owner's rate
// at most once per owner in RateLogEvery, so a flood fills no disk.
//
// The cap, the owner's rate and that log mark hold per process: two login
// services each keep their own, so together they let through up to twice the
// rate, and two Adds of one owner in two processes may pass the cap by one.
package notices

import (
	"bytes"
	"cmp"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"regexp"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
	"golang.org/x/time/rate"

	"github.com/dembaca/choirbus/services/auth/internal/kvlist"
)

const (
	// Bucket is the notices' key-value bucket; Stream its stream.
	Bucket = "BUS_NOTICES"
	Stream = "KV_" + Bucket
	// ConfirmRoot is the first token of the confirmations' subjects; no
	// configured prefix may take it (callout.Config.Check).
	ConfirmRoot = "notice"
	// ConfirmPrefix starts each confirmation: notice.confirm.<anchor token>.<login>.
	ConfirmPrefix = ConfirmRoot + ".confirm"

	// CopiedLife is how long a copied notice stays open unconfirmed, and the
	// bucket's age: the owner's decision of 2026-11-29.
	CopiedLife = 30 * 24 * time.Hour
	// MovedLife is a moved notice's life: a report, no confirmation needed.
	MovedLife = 24 * time.Hour
	// PerAnchor is how many records one owner keeps (the console's 64).
	PerAnchor = 64
	// MaxValue bounds one record, MaxBytes the bucket.
	MaxValue       = 512
	MaxBytes int64 = 8 << 20
	// MaxRequest bounds a confirmation's body.
	MaxRequest = 128
	// ConfirmPerSec and ConfirmBurst limit the confirmations of one owner.
	ConfirmPerSec = 1.0
	ConfirmBurst  = 10
	// RateLogEvery is how often one owner's refusals over the rate are
	// logged; each one is counted.
	RateLogEvery = time.Minute

	// StateOpen and StateConfirmed are a record's states.
	StateOpen      = "open"
	StateConfirmed = "confirmed"

	queue       = "authd" // the service's queue group, as the callout's
	maxLimiters = 10000
	opTimeout   = 5 * time.Second
)

var (
	// A notice's key: 16 of a-z0-9, from crypto/rand (the bridge's request id form).
	keyRE = regexp.MustCompile(`^[a-z0-9]{16}$`)
	// An anchor in its plain form (callout's ownerRE) and as a subject token.
	anchorRE = regexp.MustCompile(`^[a-z0-9][a-z0-9._-]{0,63}$`)
	// A login: its whole public key, lower-cased (consumers.personLoginRE).
	loginRE = regexp.MustCompile(`^u[a-z2-7]{55}$`)
	agentRE = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$`)
)

// Reasons a confirmation or a notice is refused.
var (
	ErrInvalid      = errors.New("notices: not a valid notice or confirmation")
	ErrUnknown      = errors.New("notices: no such notice of this owner")
	ErrConfirmed    = errors.New("notices: already confirmed")
	ErrExpired      = errors.New("notices: past its life")
	ErrChanged      = errors.New("notices: the record changed meanwhile")
	ErrUnsafeBucket = errors.New("notices: bucket configuration is unsafe")
	// ErrNotKept marks an Add that wrote nothing (Add).
	ErrNotKept = errors.New("notices: the notice was not kept")
)

// Record is one notice as the bucket keeps it and the console reads it. It
// names what was used (kind), how (verdict) and by which agent, never the
// session id, the host key or the network.
type Record struct {
	V           int    `json:"v"`
	Key         string `json:"key"`
	Kind        string `json:"kind"`    // session or host_key
	Verdict     string `json:"verdict"` // copied or moved
	Agent       string `json:"agent,omitempty"`
	Iat         int64  `json:"iat"`
	Exp         int64  `json:"exp"`
	State       string `json:"state"` // open or confirmed
	ConfirmedAt int64  `json:"confirmed_at,omitempty"`
	ConfirmedBy string `json:"confirmed_by,omitempty"` // the confirming login
}

// Config is the bucket's configuration: file storage, one revision per key,
// CopiedLife as its age, small records and a small bucket.
func Config() jetstream.KeyValueConfig {
	return jetstream.KeyValueConfig{
		Bucket:       Bucket,
		Description:  "Choirbus theft notices for the console (RT-6.34); written only by the login service",
		History:      1,
		TTL:          CopiedLife,
		Storage:      jetstream.FileStorage,
		MaxValueSize: MaxValue,
		MaxBytes:     MaxBytes,
	}
}

// AnchorKey is an anchor (plain form) in the bucket's keys: hex, as the
// directory keys anchors, since a key cannot hold the subject form's "~".
func AnchorKey(anchor string) string { return hex.EncodeToString([]byte(anchor)) }

// Filter is the subject of one owner's records: the filter of that person's
// notices consumer (consumers.EnsurePerson).
func Filter(anchor string) string { return "$KV." + Bucket + "." + AnchorKey(anchor) + ".*" }

// ConfirmSubject is the one subject a person's login may publish on: its
// anchor as a subject token and the login.
func ConfirmSubject(tok, login string) string { return ConfirmPrefix + "." + tok + "." + login }

// AnchorOf is the plain anchor of a subject token, false for none ("-").
func AnchorOf(tok string) (string, bool) {
	if strings.Contains(tok, ".") {
		return "", false
	}
	a := strings.ReplaceAll(tok, "~", ".")
	return a, anchorRE.MatchString(a)
}

// Store is the bucket with the service's confirmation handler.
type Store struct {
	kv  jetstream.KeyValue
	log *slog.Logger
	// Now is the clock (the owners' rate and its log too); time.Now unless a
	// test sets it.
	Now func() time.Time

	// add lets one Add at a time make room and write in this process, so the
	// cap holds; a channel, so an Add waiting for it gives up with its context.
	add     chan struct{}
	lmu     sync.Mutex
	owners  map[string]*owner // by anchor token
	refused atomic.Int64
}

// owner is one owner's rate and when a refusal over it was last logged.
type owner struct {
	rate   *rate.Limiter
	logged time.Time
	quiet  int64 // refusals over the rate not logged since
}

// Open returns the store over the bucket, making it when it is missing. js
// must be the login service's own JetStream connection, the only one with a
// right on it. An existing bucket is checked as the directory's is, and for
// its own limits.
func Open(ctx context.Context, js jetstream.JetStream, log *slog.Logger) (*Store, error) {
	cfg := Config()
	kv, err := js.KeyValue(ctx, cfg.Bucket)
	if errors.Is(err, jetstream.ErrBucketNotFound) {
		kv, err = js.CreateKeyValue(ctx, cfg)
	}
	if err != nil {
		return nil, fmt.Errorf("notices bucket %s: %w", cfg.Bucket, err)
	}
	st, err := kv.Status(ctx)
	if err != nil {
		return nil, fmt.Errorf("notices bucket %s: %w", cfg.Bucket, err)
	}
	b, ok := st.(*jetstream.KeyValueBucketStatus)
	if !ok {
		return nil, fmt.Errorf("%w: %s: its stream cannot be read", ErrUnsafeBucket, cfg.Bucket)
	}
	if err := checkBucket(b.StreamInfo()); err != nil {
		return nil, err
	}
	if log == nil {
		log = slog.Default()
	}
	return &Store{kv: kv, log: log, Now: time.Now, add: make(chan struct{}, 1), owners: map[string]*owner{}}, nil
}

func checkBucket(info *jetstream.StreamInfo) error {
	if info == nil {
		return fmt.Errorf("%w: %s: no stream info", ErrUnsafeBucket, Bucket)
	}
	c, bad := info.Config, []string{}
	if c.Mirror != nil || len(c.Sources) > 0 {
		bad = append(bad, "mirror or sources set")
	}
	if c.RePublish != nil {
		bad = append(bad, "republish set")
	}
	if c.Storage != jetstream.FileStorage {
		bad = append(bad, "not file storage")
	}
	if c.MaxBytes <= 0 || c.MaxBytes > MaxBytes {
		bad = append(bad, fmt.Sprintf("max_bytes not within 1 and %d", MaxBytes))
	}
	if c.MaxMsgSize <= 0 || c.MaxMsgSize > MaxValue {
		bad = append(bad, fmt.Sprintf("max_msg_size not within 1 and %d", MaxValue))
	}
	if c.MaxAge != CopiedLife {
		// shorter loses open copied notices before their 30 days, longer keeps
		// what the console no longer shows
		bad = append(bad, "max_age is not "+CopiedLife.String())
	}
	if c.Discard != jetstream.DiscardNew {
		// a full bucket must refuse the new record, never drop an open one
		bad = append(bad, "discard is not new")
	}
	if !c.AllowDirect {
		// the records are read by direct get, the service's one read right on them
		bad = append(bad, "allow_direct is off")
	}
	if c.MaxMsgsPerSubject != 1 {
		bad = append(bad, "history is not 1")
	}
	if len(c.Subjects) != 1 || c.Subjects[0] != "$KV."+Bucket+".>" {
		bad = append(bad, "subjects are not exactly $KV."+Bucket+".>")
	}
	if len(bad) > 0 {
		return fmt.Errorf("%w: %s: %s", ErrUnsafeBucket, Bucket, strings.Join(bad, ", "))
	}
	return nil
}

// Refused counts the refused confirmations of this process.
func (s *Store) Refused() int64 { return s.refused.Load() }

// Add keeps a new notice for the owner (anchor in its plain form) and returns
// its key: open, for CopiedLife when copied, MovedLife when moved. At the cap
// the oldest confirmed or past its life goes first, then the oldest open moved
// one, then the oldest open copied one. Waiting for another Add of this
// process ends with ctx.
//
// An error wraps ErrNotKept when nothing was written: refused before the
// write or answered by the server. Any other error (a deadline, a timeout, the
// connection lost while the record was on its way) may have kept it.
func (s *Store) Add(ctx context.Context, anchor, kind, verdict, agent string, at time.Time) (string, error) {
	key, inFlight, err := s.keep(ctx, anchor, kind, verdict, agent, at)
	if err != nil && !inFlight {
		return "", fmt.Errorf("%w: %w", ErrNotKept, err)
	}
	return key, err
}

// keep is Add; inFlight says that its error came while the record was on its
// way to the server, with no answer from it.
func (s *Store) keep(ctx context.Context, anchor, kind, verdict, agent string, at time.Time) (string, bool, error) {
	if !anchorRE.MatchString(anchor) || (kind != "session" && kind != "host_key") ||
		(verdict != "copied" && verdict != "moved") || (agent != "" && !agentRE.MatchString(agent)) {
		return "", false, ErrInvalid
	}
	life := CopiedLife
	if verdict == "moved" {
		life = MovedLife
	}
	select {
	case s.add <- struct{}{}:
	case <-ctx.Done():
		return "", false, fmt.Errorf("notices: waiting to add: %w", ctx.Err())
	}
	defer func() { <-s.add }()
	if err := s.trim(ctx, anchor, at); err != nil {
		return "", false, fmt.Errorf("notices: making room: %w", err)
	}
	for range 3 {
		key, err := newKey()
		if err != nil {
			return "", false, err
		}
		body, err := json.Marshal(Record{V: 1, Key: key, Kind: kind, Verdict: verdict, Agent: agent,
			Iat: at.Unix(), Exp: at.Add(life).Unix(), State: StateOpen})
		if err != nil {
			return "", false, err
		}
		_, err = s.kv.Create(ctx, AnchorKey(anchor)+"."+key, body)
		if errors.Is(err, jetstream.ErrKeyExists) {
			continue // a key drawn twice: draw again
		}
		if err != nil {
			// the server's own refusal, or no stream that heard it, wrote
			// nothing; anything else came while the record was on its way
			var api *jetstream.APIError
			answered := errors.As(err, &api) || errors.Is(err, jetstream.ErrNoStreamResponse)
			return "", !answered, err
		}
		return key, false, nil
	}
	return "", false, errors.New("notices: no free key")
}

// listWait bounds trim's listing of an owner's records, and so does half of
// the time the caller has left. A listing that stalls (#579: flow control the
// connection may not answer) ends there and counts as short, while the
// caller's context still has time to write the notice.
var listWait = 2 * time.Second

// listBound is the listing's context: listWait or half the caller's time
// left, whichever is shorter.
func listBound(ctx context.Context) (context.Context, context.CancelFunc) {
	wait := listWait
	if dl, ok := ctx.Deadline(); ok {
		wait = min(wait, time.Until(dl)/2)
	}
	return context.WithTimeout(ctx, wait)
}

// ownKeys lists the owner's records for trim; none (nil, nil) means no trim.
func (s *Store) ownKeys(ctx context.Context, anchor string) ([]string, error) {
	// a listing that stalls ends at its own deadline, before the caller's,
	// so the notice can still be written
	lc, cancel := listBound(ctx)
	defer cancel()
	keys, err := kvlist.Keys(lc, s.kv, AnchorKey(anchor)+".*")
	if errors.Is(err, jetstream.ErrNoKeysFound) {
		return nil, nil
	}
	if err != nil && ctx.Err() == nil {
		// a theft notice lost is worse than one over the cap: no trim, the
		// notice is written all the same (#579). Also when the listing failed
		// otherwise, as when its own bound ended while the watcher was still
		// being made: the caller's context has time left to write.
		event := "key listing failed"
		if errors.Is(err, kvlist.ErrShortListing) {
			event = "short key listing"
		}
		s.log.Warn("notices", "event", event, "anchor", strings.ReplaceAll(anchor, ".", "~"),
			"error", err.Error())
		return nil, nil
	}
	return keys, err
}

// trim makes room for one more record of the owner.
func (s *Store) trim(ctx context.Context, anchor string, at time.Time) error {
	keys, err := s.ownKeys(ctx, anchor)
	if err != nil {
		return err
	}
	type held struct {
		key  string
		rank int // the order they go in
		iat  int64
	}
	const (
		done   = iota // confirmed, past its life or unreadable
		moved         // open, a report
		copied        // open, the copy: the last to go
	)
	var all []held
	for _, k := range keys {
		e, err := s.kv.Get(ctx, k)
		if errors.Is(err, jetstream.ErrKeyNotFound) {
			continue
		}
		if err != nil {
			return err
		}
		var r Record
		if json.Unmarshal(e.Value(), &r) != nil {
			all = append(all, held{key: k, rank: done})
			continue
		}
		h := held{key: k, rank: copied, iat: r.Iat}
		switch {
		case r.State != StateOpen || r.Exp <= at.Unix():
			h.rank = done
		case r.Verdict != "copied":
			h.rank = moved
		}
		all = append(all, h)
	}
	if len(all) < PerAnchor {
		return nil
	}
	slices.SortFunc(all, func(a, b held) int {
		return cmp.Or(cmp.Compare(a.rank, b.rank), cmp.Compare(a.iat, b.iat))
	})
	for _, h := range all[:len(all)-PerAnchor+1] {
		if err := s.kv.Delete(ctx, h.key); err != nil {
			return err
		}
		s.log.Warn("notices", "event", "notice dropped at the cap", "anchor", strings.ReplaceAll(anchor, ".", "~"),
			"open", h.rank != done, "copied", h.rank == copied, "cap", PerAnchor)
	}
	return nil
}

const alphabet = "abcdefghijklmnopqrstuvwxyz0123456789"

// newKey draws a notice's key: 16 of a-z0-9 from crypto/rand, unbiased.
func newKey() (string, error) {
	out := make([]byte, 0, 16)
	buf := make([]byte, 32)
	for len(out) < 16 {
		if _, err := rand.Read(buf); err != nil {
			return "", err
		}
		for _, b := range buf {
			if b < 252 && len(out) < 16 { // 252 = 7 * 36
				out = append(out, alphabet[b%36])
			}
		}
	}
	return string(out), nil
}

// Confirm marks the owner's open notice as seen by login: its anchor is the
// subject token NATS let that login publish under, never a body field. An
// unknown key (another owner's included), a confirmed or a past one writes
// nothing; the write is against the revision read.
func (s *Store) Confirm(ctx context.Context, tok, login, key string, now time.Time) error {
	anchor, ok := AnchorOf(tok)
	if !ok || !loginRE.MatchString(login) || !keyRE.MatchString(key) {
		return ErrInvalid
	}
	k := AnchorKey(anchor) + "." + key
	e, err := s.kv.Get(ctx, k)
	if errors.Is(err, jetstream.ErrKeyNotFound) {
		return ErrUnknown
	}
	if err != nil {
		return err
	}
	var r Record
	if err := json.Unmarshal(e.Value(), &r); err != nil || r.Key != key {
		return ErrUnknown
	}
	switch {
	case r.State == StateConfirmed:
		return ErrConfirmed
	case r.State != StateOpen:
		return ErrUnknown
	case r.Exp <= now.Unix():
		return ErrExpired
	}
	r.State, r.ConfirmedAt, r.ConfirmedBy = StateConfirmed, now.Unix(), login
	body, err := json.Marshal(r)
	if err != nil {
		return err
	}
	if _, err := s.kv.Update(ctx, k, body, e.Revision()); err != nil {
		if errors.Is(err, jetstream.ErrKeyExists) {
			return ErrChanged
		}
		return err
	}
	return nil
}

// Serve takes the confirmations on notice.confirm.*.* in the service's queue
// group until ctx ends. It answers none. nc should be a connection of its own
// (the app's authd-notices), so a flood of confirmations queues there and not
// beside every login's consumers. A subscription the server refuses (the
// JetStream user without that subscribe right) is an error, as a failed Open
// is: no "Seen" would ever be taken.
func (s *Store) Serve(ctx context.Context, nc *nats.Conn) error {
	subject := ConfirmPrefix + ".*.*"
	before := nc.LastError()
	sub, err := nc.QueueSubscribe(subject, queue, func(m *nats.Msg) { s.take(ctx, m) })
	if err != nil {
		return fmt.Errorf("notices: confirmations: %w", err)
	}
	if err := nc.Flush(); err != nil {
		_ = sub.Unsubscribe()
		return fmt.Errorf("notices: confirmations: %w", err)
	}
	if err := refused(before, nc.LastError(), subject); err != nil {
		_ = sub.Unsubscribe()
		return fmt.Errorf("notices: confirmations: the server refused the subscription to %s, as when the JetStream user lacks that subscribe right: %w", subject, err)
	}
	go func() {
		<-ctx.Done()
		_ = sub.Unsubscribe()
	}()
	return nil
}

// refused is after when the server refused a subscription to subject since
// before was the connection's last error. The subscribe call does not fail on
// it: the server's refusal comes before its answer to the flush that follows,
// and the client keeps it as the connection's last error, a new value each
// time, so an older refusal of the same subject is told apart from it.
func refused(before, after error, subject string) error {
	if !errors.Is(after, nats.ErrPermissionViolation) ||
		!strings.Contains(after.Error(), fmt.Sprintf("Subscription to %q", subject)) || errors.Is(before, after) {
		return nil
	}
	return after
}

// take checks one confirmation: the subject (exactly the prefix, an anchor
// token that is no "-" and a login), the owner's rate, the body (strict, v 1,
// a key), then the record. Nothing is answered.
func (s *Store) take(ctx context.Context, m *nats.Msg) {
	t := strings.Split(m.Subject, ".")
	if len(t) != 4 || t[0] != ConfirmRoot || t[1] != "confirm" {
		s.refuse("subject", "", "", nil)
		return
	}
	tok, login := t[2], t[3]
	if _, ok := AnchorOf(tok); !ok || !loginRE.MatchString(login) {
		s.refuse("subject", tok, login, nil)
		return
	}
	if !s.allow(tok) {
		s.refuseRate(tok, login)
		return
	}
	key, err := decodeRequest(m.Data)
	if err != nil {
		s.refuse("body", tok, login, err)
		return
	}
	c, cancel := context.WithTimeout(ctx, opTimeout)
	defer cancel()
	switch err := s.Confirm(c, tok, login, key, s.Now()); {
	case err == nil:
		s.log.Info("notices", "event", "notice confirmed", "anchor", tok, "key", key, "login", login)
	case errors.Is(err, ErrUnknown):
		s.refuse("unknown key", tok, login, nil)
	case errors.Is(err, ErrConfirmed):
		s.refuse("already confirmed", tok, login, nil)
	case errors.Is(err, ErrExpired):
		s.refuse("past its life", tok, login, nil)
	default:
		s.refuse("store", tok, login, err)
	}
}

func (s *Store) refuse(reason, tok, login string, err error) {
	n := s.refused.Add(1)
	attrs := []any{"event", "confirmation refused", "reason", reason, "anchor", tok, "login", login, "refused", n}
	if err != nil {
		attrs = append(attrs, "err", err.Error())
	}
	s.log.Warn("notices", attrs...)
}

// refuseRate counts a confirmation over the owner's rate and logs it at most
// once per owner in RateLogEvery, with how many went unlogged since.
func (s *Store) refuseRate(tok, login string) {
	n, now := s.refused.Add(1), s.Now()
	s.lmu.Lock()
	o := s.owner(tok)
	if !o.logged.IsZero() && now.Sub(o.logged) < RateLogEvery {
		o.quiet++
		s.lmu.Unlock()
		return
	}
	quiet := o.quiet
	o.logged, o.quiet = now, 0
	s.lmu.Unlock()
	s.log.Warn("notices", "event", "confirmation refused", "reason", "rate", "anchor", tok, "login", login,
		"refused", n, "unlogged", quiet)
}

// allow spends one of the owner's confirmations.
func (s *Store) allow(tok string) bool {
	s.lmu.Lock()
	defer s.lmu.Unlock()
	return s.owner(tok).rate.AllowN(s.Now(), 1)
}

// owner is the owner's rate and log mark, made at their first confirmation;
// s.lmu held. The map is bounded: when full it starts over.
func (s *Store) owner(tok string) *owner {
	o, ok := s.owners[tok]
	if !ok {
		if len(s.owners) >= maxLimiters {
			clear(s.owners)
		}
		o = &owner{rate: rate.NewLimiter(rate.Limit(ConfirmPerSec), ConfirmBurst)}
		s.owners[tok] = o
	}
	return o
}

// decodeRequest reads a confirmation's body strictly: {"v":1,"key":"<key>"},
// nothing more, at most MaxRequest bytes.
func decodeRequest(data []byte) (string, error) {
	if len(data) > MaxRequest {
		return "", fmt.Errorf("body over %d bytes", MaxRequest)
	}
	var req struct {
		V   *int    `json:"v"`
		Key *string `json:"key"`
	}
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&req); err != nil {
		return "", err
	}
	if _, err := dec.Token(); err != io.EOF {
		return "", errors.New("data after the object")
	}
	if req.V == nil || *req.V != 1 || req.Key == nil || !keyRE.MatchString(*req.Key) {
		return "", errors.New("not v 1 with a key")
	}
	return *req.Key, nil
}
