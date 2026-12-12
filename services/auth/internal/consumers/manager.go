// Package consumers is the login service's consumer management (ADR-014
// point 16, RT-6.35): the streams with their safe settings, and the push
// consumers through which alone an agent reads, made, kept and removed in
// step with its credential.
package consumers

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"regexp"
	"slices"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/dembaca/choirbus/services/auth/internal/notices"
)

// Metadata keys of the consumers: agent and owner (the username of the login
// that made them) on all of them, and since 0.111.0 the identity, its anchor
// and its Keycloak `sub`, for the emergency brake's sweep (#336); on the
// presence consumer also the channels of the credential (comma separated)
// and the server's time of the last login.
const (
	metaAgent    = "agent"
	metaOwner    = "owner"
	metaAnchor   = "anchor"
	metaSub      = "sub"
	metaChannels = "channels"
	metaLogin    = "login"
)

// ExpiryTolerance is how much older than MaxHistory the stream's first
// message may be before a history start falls back to a start by time.
const ExpiryTolerance = time.Minute

// DeliverPrefix starts the subjects push consumers deliver to.
const DeliverPrefix = "deliver"

// Defaults of Config.
const (
	DefaultInactiveThreshold = time.Hour
	DefaultBrakeInterval     = 10 * time.Second
	byeTimeout               = 10 * time.Second
	sweepTimeout             = 30 * time.Second
	maxIgnoredLogged         = 16
	// maxScanned bounds the fallback that looks for an agent's consumers
	// by listing the names of a stream.
	maxScanned = 10000
)

// Config of a Manager.
type Config struct {
	Bus      string // subject prefix of channels and direct messages
	Presence string // subject prefix of presence and crown claims
	Stats    string // subject prefix of the STATS lines (RT-6.43); "": DefaultStatsPrefix
	Goals    string // subject prefix of the goal records (RT-6.46); "": DefaultGoalsPrefix
	AskCards string // subject prefix of the ask cards (#667); "": DefaultAskCardsPrefix
	Req      string // the request subjects' prefix (RT-6.46 checks the goals prefix against it); "": req
	// Sizes of the streams in bytes; 0 takes the defaults.
	BusMaxBytes, PresenceMaxBytes, StatsMaxBytes, GoalsMaxBytes, AskCardsMaxBytes int64
	// InactiveThreshold: JetStream removes a push consumer nobody listens
	// to after this long; 0 takes an hour.
	InactiveThreshold time.Duration
	// BrakeInterval is how often WatchBrake looks; 0 takes 10 s.
	BrakeInterval time.Duration
	Log           *slog.Logger
	Now           func() time.Time // the clock; nil: time.Now
	// BeforeBye is a hook for tests: WatchByes calls it with the agent after
	// it read a bye and before it removes anything.
	BeforeBye func(agent string)
	// BeforeRemove is a hook for tests: Reconcile calls it before it removes
	// a consumer that is no longer wanted; an error ends the reconcile there.
	BeforeRemove func(consumer string) error
	// BeforeRecord is a hook for tests: Reconcile calls it before it records
	// only the new channels; an error ends the reconcile there.
	BeforeRecord func(agent string) error
}

// SinceDM is the key of Reconcile's since map for the direct-message
// consumer. It cannot collide with a channel name (channelRE).
const SinceDM = "@dm"

// SincePresence is the key of Reconcile's since map (and of the hello's since)
// with which a NEW host session says it has not read the presence stream yet:
// the presence consumer is made anew, so the stored last message of every
// subject (presences, crown claims, memberships) is delivered again. A
// credential renewal of a running session leaves it out and keeps the position.
const SincePresence = "@presence"

var (
	agentRE   = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$`)
	channelRE = regexp.MustCompile(`^[a-z0-9][a-z0-9_-]{0,63}$`)
	prefixRE  = regexp.MustCompile(`^[A-Za-z0-9_-]+$`)
)

// Manager makes and removes the agents' consumers.
type Manager struct {
	nc    *nats.Conn
	js    nats.JetStreamContext
	cfg   Config
	log   *slog.Logger
	lmu   sync.Mutex
	locks map[string]*agentLock // only agents somebody holds or waits for

	// The persons' notices consumers (RT-6.34): not tried while the bucket is
	// not open (SetNoticesOpen), a failure logged at most every
	// notices.OffLogEvery with the number unlogged since.
	noNotices atomic.Bool
	nmu       sync.Mutex
	nlogged   time.Time
	nquiet    int64

	// The goal records (RT-6.46): off while a GoalsStarter has not made the
	// GOALS stream; an agent's goals consumer that fails is logged at most
	// every notices.OffLogEvery with the number unlogged since.
	noGoals  atomic.Bool
	goalsLog softLog

	// The ask cards (#667): off while an AskCardsStarter has not made the
	// ASKCARDS stream; a person's askcards consumer that fails is logged like a
	// goals consumer.
	noAskCards  atomic.Bool
	askCardsLog softLog
}

type agentLock struct {
	mu   sync.Mutex
	refs int
}

// New returns a Manager on nc, a connection in the tenant account with
// JetStream API rights.
func New(nc *nats.Conn, cfg Config) (*Manager, error) {
	cfg.defaults()
	if err := cfg.checkPrefixes(); err != nil {
		return nil, err
	}
	log := cfg.Log
	if log == nil {
		log = slog.New(slog.DiscardHandler)
	}
	js, err := nc.JetStream()
	if err != nil {
		return nil, fmt.Errorf("consumers: %w", err)
	}
	return &Manager{nc: nc, js: js, cfg: cfg, log: log, locks: map[string]*agentLock{}}, nil
}

// defaults fills what the operator left out.
func (cfg *Config) defaults() {
	if cfg.Stats == "" {
		cfg.Stats = DefaultStatsPrefix
	}
	if cfg.Goals == "" {
		cfg.Goals = DefaultGoalsPrefix
	}
	if cfg.AskCards == "" {
		cfg.AskCards = DefaultAskCardsPrefix
	}
	if cfg.Req == "" {
		cfg.Req = DefaultReqPrefix
	}
	if cfg.InactiveThreshold <= 0 {
		cfg.InactiveThreshold = DefaultInactiveThreshold
	}
	if cfg.BrakeInterval <= 0 {
		cfg.BrakeInterval = DefaultBrakeInterval
	}
	if cfg.Now == nil {
		cfg.Now = time.Now
	}
}

// checkPrefixes refuses a prefix that is no subject token, or that two streams share.
func (cfg *Config) checkPrefixes() error {
	for what, v := range map[string]string{"bus prefix": cfg.Bus, "presence prefix": cfg.Presence, "stats prefix": cfg.Stats, "goals prefix": cfg.Goals,
		"askcards prefix": cfg.AskCards} {
		if !prefixRE.MatchString(v) || v == DeliverPrefix {
			return fmt.Errorf("consumers: %s %q: letters, digits, - and _, not %q", what, v, DeliverPrefix)
		}
	}
	if cfg.Bus == cfg.Presence {
		return errors.New("consumers: bus and presence prefix must differ")
	}
	if cfg.Stats == cfg.Bus || cfg.Stats == cfg.Presence {
		return errors.New("consumers: the stats prefix must differ from the bus and the presence prefix")
	}
	if cfg.Goals == cfg.Bus || cfg.Goals == cfg.Presence || cfg.Goals == cfg.Stats {
		return errors.New("consumers: the goals prefix must differ from the bus, the presence and the stats prefix")
	}
	if cfg.Goals == cfg.Req {
		return errors.New("consumers: the goals prefix must differ from the request prefix: the bridge answers requests there")
	}
	if slices.Contains([]string{cfg.Bus, cfg.Presence, cfg.Stats, cfg.Goals, cfg.Req}, cfg.AskCards) {
		return errors.New("consumers: the askcards prefix must differ from the bus, the presence, the stats, the goals and the request prefix")
	}
	return nil
}

// apiError is an error answer of the JetStream API.
type apiError struct {
	Code    int    `json:"code"`
	ErrCode int    `json:"err_code"`
	Desc    string `json:"description"`
}

func (e *apiError) Error() string {
	return fmt.Sprintf("jetstream %d/%d: %s", e.Code, e.ErrCode, e.Desc)
}

const (
	errStreamNameInUse  = 10058
	errStreamNotFound   = 10059
	errConsumerNotFound = 10014
)

// api calls a JetStream API subject with a JSON request and decodes the
// answer into out.
func (m *Manager) api(ctx context.Context, subject string, req, out any) error {
	var data []byte
	switch r := req.(type) {
	case nil:
	case string:
		data = []byte(r)
	default:
		b, err := json.Marshal(r)
		if err != nil {
			return err
		}
		data = b
	}
	msg, err := m.nc.RequestWithContext(ctx, subject, data)
	if err != nil {
		return err
	}
	var e struct {
		Error *apiError `json:"error"`
	}
	if err := json.Unmarshal(msg.Data, &e); err != nil {
		return err
	}
	if e.Error != nil {
		return e.Error
	}
	if out != nil {
		return json.Unmarshal(msg.Data, out)
	}
	return nil
}

func isAPI(err error, code int) bool {
	var e *apiError
	return errors.As(err, &e) && e.ErrCode == code
}

// EnsureStreams creates the streams BUS, PRESENCE, STATS, GOALS and ASKCARDS
// when they are missing. A stream that exists is read back and refused with
// ErrUnsafeStream when a safety setting differs.
func (m *Manager) EnsureStreams(ctx context.Context) error {
	if err := m.EnsureCoreStreams(ctx); err != nil {
		return err
	}
	if err := m.EnsureGoals(ctx); err != nil {
		return err
	}
	return m.EnsureAskCards(ctx)
}

// EnsureCoreStreams is EnsureStreams without GOALS and ASKCARDS, which the
// login service makes with a GoalsStarter and an AskCardsStarter: a server
// without their rights does not stop the start (RT-6.46, #667).
func (m *Manager) EnsureCoreStreams(ctx context.Context) error {
	for _, s := range []struct{ name, cfg, subject string }{
		{BusStream, BusStreamJSON(m.cfg.Bus, m.cfg.BusMaxBytes), m.cfg.Bus + ".>"},
		{PresenceStream, PresenceStreamJSON(m.cfg.Presence, m.cfg.PresenceMaxBytes), m.cfg.Presence + ".>"},
		{StatsStream, StatsStreamJSON(m.cfg.Stats, m.cfg.StatsMaxBytes), m.cfg.Stats + ".>"},
	} {
		if err := m.ensure(ctx, s.name, s.cfg, s.subject); err != nil {
			return err
		}
	}
	return nil
}

func (m *Manager) ensure(ctx context.Context, name, cfg, subject string) error {
	for range 3 {
		var info struct {
			Config map[string]any `json:"config"`
		}
		err := m.api(ctx, "$JS.API.STREAM.INFO."+name, nil, &info)
		switch {
		case err == nil:
			return checkStream(name, subject, info.Config)
		case !isAPI(err, errStreamNotFound):
			return streamErr(name, err)
		}
		err = m.api(ctx, "$JS.API.STREAM.CREATE."+name, cfg, nil)
		if err != nil && !isAPI(err, errStreamNameInUse) {
			return streamErr(name, err)
		}
		if err == nil {
			m.log.Info("consumers", "event", "stream created", "stream", name)
		}
		// Read back, whatever the server kept is what gets checked.
	}
	return fmt.Errorf("stream %s: neither found nor created", name)
}

// streamErr names the JetStream user's missing rights when JetStream did not
// answer: a refused publish is dropped, so a request without the right only
// times out (an upgrade that adds a stream, STATS for RT-6.43, needs two new
// rights before the service starts).
func streamErr(name string, err error) error {
	if errors.Is(err, context.DeadlineExceeded) || errors.Is(err, nats.ErrTimeout) || errors.Is(err, nats.ErrNoResponders) {
		return fmt.Errorf("stream %s: no answer from JetStream (%w): the login service's JetStream user needs publish on $JS.API.STREAM.INFO.%s and $JS.API.STREAM.CREATE.%s",
			name, err, name, name)
	}
	return fmt.Errorf("stream %s: %w", name, err)
}

// ownerToken is an anchor as one subject token: "." becomes "~", as the login
// service writes it (callout.ownerToken); an anchor that is no lower-case
// username gives "-", as there too, so the filter and the publish agree.
func ownerToken(anchor string) string {
	if !ownerRE.MatchString(anchor) {
		return "-"
	}
	return strings.ReplaceAll(anchor, ".", "~")
}

var ownerRE = regexp.MustCompile(`^[a-z0-9][a-z0-9._-]{0,63}$`)

// spec is one consumer an agent should have.
type spec struct {
	stream, name, deliver string
	channel               string // "": not a channel consumer
	dm                    bool   // the direct-message consumer (since key SinceDM)
	hu                    bool   // a channel's people (RT-6.42): no since key, made with its channel consumer
	presence              bool
	goals                 bool // the home's goal record (RT-6.46)
	filters               []string
}

// desired: goals is GoalsOn as the caller read it once (ReconcileGoals), so
// the consumers it wants and those it looks for agree.
func (m *Manager) desired(agent, anchor, home string, channels []string, goals bool) []spec {
	var out []spec
	// every agent: owner token and name; everyone's attestation (the login
	// service's vouching for an agent's owner and trust list)
	// and the anchor records of the people (RT-6.42, ADR-032 point 4: whether
	// an anchor's person approves; the identity records, with `sub` and LDAP
	// id, are the bridge's alone)
	filters := []string{m.cfg.Presence + ".*.*", m.cfg.Presence + ".attest.*.v1",
		m.cfg.Presence + ".anchor.*.v1",
		// the bridge's record of the bot it made for each agent (RT-6.44 step 3)
		m.cfg.Presence + ".bot.*.v1",
		// The login service's notices about this owner's sessions and host keys
		// (RT-6.34), one subject per verdict so a move never erases a copy: they
		// are the owner's, and the subject's anchor is the proof.
		m.cfg.Presence + ".notice." + ownerToken(anchor) + ".copied.v1",
		m.cfg.Presence + ".notice." + ownerToken(anchor) + ".moved.v1"}
	for _, ch := range channels {
		out = append(out, spec{stream: BusStream, name: agent + "_ch_" + ch, channel: ch,
			deliver: DeliverPrefix + "." + agent + ".ch." + ch, filters: []string{m.cfg.Bus + ".ch." + ch + ".*"}},
			// the channel's people, on a subject of their own (RT-6.42 step 8,
			// ADR-016 step 2 point 16): the sender is the last token, the
			// anchor; only the bridge may publish there. Beside it the
			// people's answers from the console (<bus>.ans, issue 285; the
			// asking scenario RT-6.11, the MCP side in PR #392), the sender
			// the last token alike: only a
			// person the trust index names for this home may publish there.
			// Both come on the same deliver subject; the MCP server tells
			// them apart by the subject.
			spec{stream: BusStream, name: agent + "_hu_" + ch, hu: true,
				deliver: DeliverPrefix + "." + agent + ".hu." + ch,
				filters: []string{m.cfg.Bus + ".hu." + ch + ".*", m.cfg.Bus + ".ans." + ch + ".*",
					m.cfg.Bus + ".remark." + ch + ".*"}}) // a person's remark in an ask's thread (#770, ADR-031 point 3)
		filters = append(filters, m.cfg.Presence+".crown."+ch+".*", m.cfg.Presence+".member."+ch+".*",
			m.cfg.Presence+".bridge."+ch+".v1", // whether the bridge carries the channel's people
			m.cfg.Presence+".planb."+ch+".v1")  // the plan B pieces switched on there (RT-6.39 step 5)
	}
	// the agent's own channel record: the chat's ids of its channels (RT-6.39 step 6), and
	// beside it why an asked-for home was not granted, when it is halted or retired (RT-6.50
	// step 8); a host before 0.114.0 drops that one as a subject it does not know
	filters = append(filters, m.cfg.Presence+".directory."+agent+".v1", m.cfg.Presence+".homestate."+agent+".v1")
	if home != "" && slices.Contains(channels, home) && goals {
		// The home's goal record (RT-6.46): one subject, the home's own, so a
		// guest of the home reads nothing there and the lobby none. Last per
		// subject, since a new session needs the record it carries over. None
		// while the GOALS stream is not there (GoalsStarter).
		out = append(out, spec{stream: GoalsStream, name: agent + "_goals", goals: true,
			deliver: DeliverPrefix + "." + agent + ".goals",
			filters: []string{m.cfg.Goals + "." + home + ".v1"}})
	}
	out = append(out,
		// The direct-message lane carries the agents' DMs and, since plan B piece 10 (RT-6.13),
		// a person's direct message to this very agent: the bridge publishes that one on a
		// subject naming the agent, so only this agent's consumer sees it and the sender is the
		// person's anchor. Since #460 (RT-6.47) also the replies the bridge's DM relay carries
		// to this agent from a Mattermost bot, on <bus>.relay.dm.<agent>.<user id>: a subject
		// only the bridge's user may publish.
		spec{stream: BusStream, name: agent + "_dm", dm: true, deliver: DeliverPrefix + "." + agent + ".dm",
			filters: []string{m.cfg.Bus + ".dm." + agent + ".*", m.cfg.Bus + ".hu.dm." + agent + ".*",
				m.cfg.Bus + ".relay.dm." + agent + ".*"}},
		spec{stream: PresenceStream, name: agent + "_presence", presence: true,
			deliver: DeliverPrefix + "." + agent + ".presence", filters: filters})
	return out
}

// Identity is whom consumers belong to beyond the username: the anchor
// (RT-6.39 step 2) and the Keycloak `sub`. Neither changes when the person is
// renamed in Keycloak, so the emergency brake's sweep finds the consumers by
// them (#336). An empty field is left out of the metadata.
type Identity struct {
	Anchor string
	Sub    string
}

// into writes the identity into a consumer's metadata.
func (id Identity) into(md map[string]string) map[string]string {
	if id.Anchor != "" {
		md[metaAnchor] = id.Anchor
	}
	if id.Sub != "" {
		md[metaSub] = id.Sub
	}
	return md
}

// owned is whom an agent's consumers belong to: the username of the login
// that made them and the identity.
type owned struct {
	name string
	id   Identity
}

func (m *Manager) config(w spec, agent string, o owned, channels []string) *nats.ConsumerConfig {
	c := &nats.ConsumerConfig{
		Durable: w.name, DeliverSubject: w.deliver, AckPolicy: nats.AckNonePolicy,
		DeliverPolicy: nats.DeliverNewPolicy, InactiveThreshold: m.cfg.InactiveThreshold,
		Metadata: o.id.into(map[string]string{metaAgent: agent, metaOwner: o.name}),
	}
	if w.presence {
		c.Metadata[metaChannels] = strings.Join(channels, ",")
	}
	if len(w.filters) == 1 {
		c.FilterSubject = w.filters[0]
	} else {
		c.FilterSubjects = w.filters
	}
	if w.presence || w.goals {
		c.DeliverPolicy = nats.DeliverLastPerSubjectPolicy
	}
	return c
}

func filtersOf(c nats.ConsumerConfig) []string {
	set := map[string]bool{}
	for _, f := range c.FilterSubjects {
		set[f] = true
	}
	if c.FilterSubject != "" {
		set[c.FilterSubject] = true
	}
	f := make([]string, 0, len(set))
	for k := range set {
		f = append(f, k)
	}
	sort.Strings(f)
	return f
}

// same says whether an existing consumer has the configuration wanted (its
// start position aside, which only matters for the presence consumer).
func same(have, want nats.ConsumerConfig) bool {
	h, w := filtersOf(have), filtersOf(want)
	if len(h) != len(w) {
		return false
	}
	for i := range h {
		if h[i] != w[i] {
			return false
		}
	}
	return have.DeliverSubject == want.DeliverSubject && have.AckPolicy == nats.AckNonePolicy &&
		!have.FlowControl && have.Heartbeat == 0 && have.DeliverGroup == "" &&
		have.InactiveThreshold == want.InactiveThreshold &&
		sameMeta(have.Metadata, want.Metadata, metaAgent, metaOwner, metaAnchor, metaSub, metaChannels) &&
		(want.DeliverPolicy != nats.DeliverLastPerSubjectPolicy || have.DeliverPolicy == want.DeliverPolicy)
}

// sameMeta says whether the metadata agree on keys.
func sameMeta(have, want map[string]string, keys ...string) bool {
	for _, k := range keys {
		if have[k] != want[k] {
			return false
		}
	}
	return true
}

// onlyFilters says whether an existing consumer would be the one wanted but
// for its filters and a missing identity (#336: a consumer made before 0.111.0
// carries none), both of which an update changes in place. A different
// identity is no update: that consumer is made anew.
func onlyFilters(have, want nats.ConsumerConfig) bool {
	have.FilterSubject, have.FilterSubjects = want.FilterSubject, want.FilterSubjects
	have.Metadata = withIdentity(have.Metadata, want.Metadata)
	return same(have, want)
}

// withIdentity is md, a copy, with the identity of want's metadata where md
// has none; an identity md has is kept, so same() sees a different one.
func withIdentity(md, want map[string]string) map[string]string {
	out := make(map[string]string, len(md)+2)
	for k, v := range md {
		out[k] = v
	}
	for _, k := range []string{metaAnchor, metaSub} {
		if v, ok := want[k]; ok && out[k] == "" {
			out[k] = v
		}
	}
	return out
}

// lock takes the agent's lock and returns the unlock. The entry of an agent
// nobody holds or waits for is dropped, so the map does not grow.
func (m *Manager) lock(agent string) func() {
	m.lmu.Lock()
	e := m.locks[agent]
	if e == nil {
		e = &agentLock{}
		m.locks[agent] = e
	}
	e.refs++
	m.lmu.Unlock()
	e.mu.Lock()
	return func() {
		e.mu.Unlock()
		m.lmu.Lock()
		if e.refs--; e.refs == 0 {
			delete(m.locks, agent)
		}
		m.lmu.Unlock()
	}
}

// Reconcile makes the push consumers of an agent so that they match its
// credential: one per channel, one for direct messages, one for presence and,
// when the hello named a home it is granted, one for that home's goal record.
// A consumer with the right configuration is kept with its position; one of
// a channel no longer in channels is deleted; the presence consumer is
// updated when its filters differ. since maps a channel to the stream
// sequence to start from (the agent's last seen); it counts only for a channel
// in channels (or the key SinceDM, for the direct-message consumer), and never reaches back further than MaxHistory. It returns
// when everything is done or ctx ends.
func (m *Manager) Reconcile(ctx context.Context, agent, owner, anchor string, channels []string, home string, since map[string]uint64) error {
	_, err := m.ReconcileGoals(ctx, agent, owner, Identity{Anchor: anchor}, channels, home, since)
	return err
}

// ReconcileGoals is Reconcile, and it says whether this login made or checked
// the agent's goals consumer for its current home: the goal records on, the
// home granted and the consumer's step done with no error swallowed. Only then
// may the credential read deliver.<agent>.goals (callout, RT-6.46 step 4): a
// goals consumer this login could not remove or update (the GOALS rights lost,
// no answer) may still carry another home's record. id.Anchor is the anchor the
// agent's filters name; id goes into every consumer's metadata (#336).
func (m *Manager) ReconcileGoals(ctx context.Context, agent, owner string, id Identity, channels []string, home string,
	since map[string]uint64) (bool, error) {
	if !agentRE.MatchString(agent) {
		return false, fmt.Errorf("consumers: invalid agent name")
	}
	chans, seen, err := channelSet(channels)
	if err != nil {
		return false, err
	}
	r := &reconcile{m: m, agent: agent, owner: owned{owner, id}, chans: chans, starts: m.startsOf(agent, since, seen)}
	defer m.lock(agent)()
	if err := r.plan(ctx, id.Anchor, home); err != nil {
		return false, err
	}
	// A new session of the same name (the hello's "@presence") recreates the
	// consumers that start over: the presence one and the goals one, both last
	// per subject. Captured here, since the presence consumer's start is used up
	// before the others are made (RT-6.35, RT-6.46 step 4).
	r.fresh = r.starts[SincePresence] > 0
	if err := m.ensureConsumer(ctx, r.presence, agent, r.owner, r.both, r.starts, r.stamp, r.fresh); err != nil {
		return false, err
	}
	delete(r.starts, SincePresence) // read afresh once per login, not again at the final update
	if err := r.removeOld(ctx); err != nil {
		return false, err
	}
	verified, err := r.ensureOthers(ctx)
	if err != nil {
		return false, err
	}
	if m.cfg.BeforeRecord != nil {
		if err := m.cfg.BeforeRecord(agent); err != nil {
			return false, err
		}
	}
	if err := m.ensureConsumer(ctx, r.presence, agent, r.owner, r.chans, r.starts, r.stamp, r.fresh); err != nil {
		return false, err
	}
	return verified, nil
}

// channelSet validates channels and returns them sorted without duplicates, and as a set.
func channelSet(channels []string) ([]string, map[string]bool, error) {
	seen := map[string]bool{}
	var chans []string
	for _, ch := range channels {
		if !channelRE.MatchString(ch) {
			return nil, nil, fmt.Errorf("consumers: invalid channel name %.64q", ch)
		}
		if !seen[ch] {
			seen[ch] = true
			chans = append(chans, ch)
		}
	}
	sort.Strings(chans)
	return chans, seen, nil
}

// startsOf keeps the positions of since that count: a channel of the credential, the
// direct messages and presence; the others are logged (a few) and ignored.
func (m *Manager) startsOf(agent string, since map[string]uint64, seen map[string]bool) map[string]uint64 {
	starts := map[string]uint64{}
	ignored := 0
	for ch, seq := range since {
		switch {
		case seq == 0:
		case ch == SinceDM || ch == SincePresence || seen[ch]:
			starts[ch] = seq
		default:
			if ignored++; ignored <= maxIgnoredLogged {
				m.log.Info("consumers", "event", "since ignored", "agent", agent, "channel", fmt.Sprintf("%.64q", ch),
					"reason", "not a channel of the credential")
			}
		}
	}
	return starts
}

// reconcile is one login's plan of an agent's consumers (ReconcileGoals): what the
// credential wants, what the agent had before and the channels of both.
type reconcile struct {
	m        *Manager
	agent    string
	owner    owned
	chans    []string
	starts   map[string]uint64
	goalsOn  bool
	want     []spec
	wanted   map[string]bool
	prev     []named
	both     []string
	stamp    string
	fresh    bool
	presence spec
}

// plan reads what the agent had before (its presence consumer says which channels) and
// fills the rest of r.
func (r *reconcile) plan(ctx context.Context, anchor, home string) error {
	m := r.m
	r.goalsOn = m.GoalsOn() // read once: what is wanted and what is looked for agree
	r.want = m.desired(r.agent, anchor, home, r.chans, r.goalsOn)
	r.wanted = map[string]bool{}
	for _, w := range r.want {
		r.wanted[w.stream+"/"+w.name] = true
	}
	pres, err := m.info(ctx, PresenceStream, r.agent+"_presence")
	if err != nil {
		return err
	}
	if pres != nil && pres.Config.Metadata[metaAgent] != r.agent {
		return fmt.Errorf("consumers: %s belongs to another agent", pres.Name)
	}
	if pres != nil && !pres.Ts.IsZero() {
		r.stamp = pres.Ts.UTC().Format(time.RFC3339Nano) // the server's time of this login
	}
	r.prev = m.previous(ctx, r.agent, pres, r.goalsOn)
	r.both = r.bothChannels()
	r.presence = r.want[len(r.want)-1]
	return nil
}

// bothChannels is the old and the new channels together: first record both, then make
// and remove, then record only the new ones, so a step that fails in between leaves every
// channel consumer that may exist in the record and a later reconcile or bye finds it.
func (r *reconcile) bothChannels() []string {
	both := append([]string(nil), r.chans...)
	inBoth := map[string]bool{}
	for _, ch := range r.chans {
		inBoth[ch] = true
	}
	for _, c := range r.prev {
		if ch, ok := strings.CutPrefix(c.name, r.agent+"_ch_"); ok && c.stream == BusStream && !inBoth[ch] {
			inBoth[ch] = true
			both = append(both, ch)
		}
	}
	sort.Strings(both)
	return both
}

// removeOld deletes the consumers of before that the credential no longer wants.
func (r *reconcile) removeOld(ctx context.Context) error {
	var jobs []func() error
	for _, c := range r.prev {
		if r.wanted[c.stream+"/"+c.name] {
			continue
		}
		jobs = append(jobs, func() error { return r.remove(ctx, c) })
	}
	// The consumers are independent, and each call waits for the server to
	// write to disk: do them at once, a login has little time.
	return parallel(jobs)
}

func (r *reconcile) remove(ctx context.Context, c named) error {
	m := r.m
	if m.cfg.BeforeRemove != nil {
		if err := m.cfg.BeforeRemove(c.name); err != nil {
			return err
		}
	}
	ok := false
	del := func(ctx context.Context) (err error) {
		ok, err = m.deleteOwned(ctx, c.stream, c.name, r.agent, time.Time{})
		return err
	}
	var err error
	if c.stream == GoalsStream { // a missing right on GOALS does not fail the login (RT-6.46)
		err = m.goalsSoft(ctx, r.agent, del)
	} else {
		err = del(ctx)
	}
	if err != nil || !ok {
		return err
	}
	m.log.Info("consumers", "event", "removed", "agent", r.agent, "consumer", c.name, "reason", "no longer in the credential")
	return nil
}

// ensureOthers makes the consumers but the presence one, at once, and says whether the
// goals consumer was made or checked with no error swallowed.
func (r *reconcile) ensureOthers(ctx context.Context) (bool, error) {
	m := r.m
	var jobs []func() error
	verified := false // written by the goals job alone, read after parallel's wait
	for _, w := range r.want[:len(r.want)-1] {
		jobs = append(jobs, func() error {
			if w.goals { // a missing right on GOALS does not fail the login (RT-6.46)
				return m.goalsSoft(ctx, r.agent, func(ctx context.Context) error {
					err := m.ensureConsumer(ctx, w, r.agent, r.owner, r.chans, r.starts, r.stamp, r.fresh)
					verified = err == nil
					return err
				})
			}
			return m.ensureConsumer(ctx, w, r.agent, r.owner, r.chans, r.starts, r.stamp, r.fresh)
		})
	}
	err := parallel(jobs)
	return verified, err
}

type named struct{ stream, name string }

// previous returns the consumers the agent may have from before: the
// channel consumers its presence consumer records, or, when that is missing
// or records nothing, the ones found by a bounded scan of the names. Callers
// check each one's metadata.
func (m *Manager) previous(ctx context.Context, agent string, pres *consumerInfo, goals bool) []named {
	if pres != nil {
		if chs, ok := pres.Config.Metadata[metaChannels]; ok {
			var out []named
			for _, ch := range splitChannels(chs) {
				out = append(out, named{BusStream, agent + "_ch_" + ch}, named{BusStream, agent + "_hu_" + ch})
			}
			out = append(out, named{BusStream, agent + "_dm"})
			if goals {
				out = append(out, named{GoalsStream, agent + "_goals"})
			}
			return append(out, named{PresenceStream, agent + "_presence"})
		}
	}
	return m.scan(ctx, agent, goals)
}

func splitChannels(s string) []string {
	var out []string
	for _, ch := range strings.Split(s, ",") {
		if channelRE.MatchString(ch) {
			out = append(out, ch)
		}
	}
	return out
}

// scan is the fallback: the consumers of the streams whose name starts with
// the agent's (candidates only: they are checked by their metadata), looking
// at no more than maxScanned names of a stream.
func (m *Manager) scan(ctx context.Context, agent string, goals bool) []named {
	var out []named
	for _, st := range agentStreams(goals) {
		var names []string
		var truncated bool
		list := func(ctx context.Context) (err error) {
			names, truncated, err = m.names(ctx, st, maxScanned)
			return err
		}
		if st == GoalsStream { // within half the time left, its failure throttled (RT-6.46)
			if err := m.goalsSoft(ctx, agent, list); err != nil || names == nil {
				continue
			}
		} else if err := list(ctx); err != nil {
			m.log.Warn("consumers", "event", "scan failed", "stream", st, "reason", err.Error())
			continue
		}
		if truncated {
			m.log.Warn("consumers", "event", "scan stopped", "stream", st, "limit", maxScanned)
		}
		for _, n := range names {
			if strings.HasPrefix(n, agent+"_") {
				out = append(out, named{st, n})
			}
		}
	}
	return out
}

// deleteOwned deletes the consumer when its metadata says it is the agent's
// and, with a non-zero before, when it was made before then. It says whether
// it deleted.
func (m *Manager) deleteOwned(ctx context.Context, stream, name, agent string, before time.Time) (bool, error) {
	ci, err := m.info(ctx, stream, name)
	if err != nil || ci == nil {
		return false, err
	}
	if ci.Config.Metadata[metaAgent] != agent || (!before.IsZero() && !ci.Created.Before(before)) {
		return false, nil
	}
	return true, m.delete(ctx, stream, name)
}

// consumerInfo is a consumer with the server's time of the answer.
type consumerInfo struct {
	nats.ConsumerInfo
	Ts time.Time `json:"ts"`
}

// info reads one consumer; nil when there is none.
func (m *Manager) info(ctx context.Context, stream, name string) (*consumerInfo, error) {
	var ci consumerInfo
	err := m.api(ctx, "$JS.API.CONSUMER.INFO."+stream+"."+name, nil, &ci)
	switch {
	case isAPI(err, errConsumerNotFound):
		return nil, nil
	case err != nil:
		return nil, fmt.Errorf("consumer %s: %w", name, err)
	}
	return &ci, nil
}

// updateFilters updates a consumer in place when only its filters differ (a release that adds
// one, such as the people consumer's <bus>.ans filter, issue 285) or its identity (one made
// before 0.111.0 has no anchor and no sub in its metadata, #336), so it keeps its position and
// loses nothing published meanwhile. It says whether it did: anything NATS cannot update falls
// back to a new consumer.
func (m *Manager) updateFilters(ctx context.Context, w spec, agent string, ci *consumerInfo, cfg *nats.ConsumerConfig) bool {
	if !onlyFilters(ci.Config, *cfg) {
		return false
	}
	upd := ci.Config
	upd.FilterSubject, upd.FilterSubjects = cfg.FilterSubject, cfg.FilterSubjects
	upd.Metadata = withIdentity(ci.Config.Metadata, cfg.Metadata)
	_, err := m.js.UpdateConsumer(w.stream, &upd, nats.Context(ctx))
	if err == nil {
		event := "filters updated"
		if slices.Equal(filtersOf(ci.Config), filtersOf(*cfg)) {
			event = "identity added"
		}
		m.log.Info("consumers", "event", event, "agent", agent, "consumer", w.name)
		return true
	}
	m.log.Warn("consumers", "event", "filter update refused, made anew", "agent", agent, "consumer", w.name, "reason", err.Error())
	return false
}

func (m *Manager) ensureConsumer(ctx context.Context, w spec, agent string, owner owned, chans []string, starts map[string]uint64,
	stamp string, freshSession bool) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	cfg := m.config(w, agent, owner, chans)
	key := w.channel
	if w.dm {
		key = SinceDM
	}
	seq, restart := starts[key]
	restart = restart && key != ""
	// A new session of the same name starts over both: the presence replay and the
	// home's goal record, which is kept last per subject too (RT-6.46 step 4).
	fresh := (w.presence || w.goals) && freshSession
	ci, err := m.info(ctx, w.stream, w.name)
	if err != nil {
		return err
	}
	if ci != nil {
		if ci.Config.Metadata[metaAgent] != agent {
			return fmt.Errorf("consumer %s %w", w.name, errOtherAgent)
		}
		if w.presence && !restart && !fresh {
			// Kept or updated, with the time of this login: a bye the server
			// stamped before it must not remove the consumer.
			if stamp != "" {
				cfg.Metadata[metaLogin] = stamp
			}
			if _, err := m.js.UpdateConsumer(w.stream, cfg, nats.Context(ctx)); err == nil {
				if !same(ci.Config, *cfg) {
					m.log.Info("consumers", "event", "updated", "agent", agent, "consumer", w.name)
				}
				return nil
			}
		} else if !restart && !fresh {
			if same(ci.Config, *cfg) {
				return nil
			}
			if m.updateFilters(ctx, w, agent, ci, cfg) {
				return nil
			}
		}
		if err := m.delete(ctx, w.stream, w.name); err != nil {
			return err
		}
	}
	if fresh && stamp != "" {
		cfg.Metadata[metaLogin] = stamp // the login's time, as an update would keep it
	}
	if restart {
		if err := m.start(ctx, cfg, seq); err != nil {
			return err
		}
	}
	if _, err := m.js.AddConsumer(w.stream, cfg, nats.Context(ctx)); err != nil {
		return fmt.Errorf("consumer %s: %w", w.name, err)
	}
	return nil
}

// agentStreams are the streams that hold agents' consumers: GOALS only while
// it is there (goals: GoalsOn as the caller read it).
func agentStreams(goals bool) []string {
	if goals {
		return []string{BusStream, PresenceStream, GoalsStream}
	}
	return []string{BusStream, PresenceStream}
}

// parallel runs the jobs at once and returns the first error.
func parallel(jobs []func() error) error {
	errs := make([]error, len(jobs))
	var wg sync.WaitGroup
	for i, j := range jobs {
		wg.Add(1)
		go func() { defer wg.Done(); errs[i] = j() }()
	}
	wg.Wait()
	for _, err := range errs {
		if err != nil {
			return err
		}
	}
	return nil
}

// start makes cfg start after the stream sequence last (the last one the
// agent has seen), at last+1, but not further back than MaxHistory. Only the
// stream's info is read, not a message (the service's JetStream user has no
// right on MSG.GET): when the stream's first message is younger than now
// minus MaxHistory, every message is, and the start is by sequence; when it
// is older (BUS keeps at most MaxHistory, checked at start, so only while
// the server has not yet expired it), the start is by time at now minus
// MaxHistory, which may replay a little more than asked but never older.
func (m *Manager) start(ctx context.Context, cfg *nats.ConsumerConfig, last uint64) error {
	si, err := m.js.StreamInfo(BusStream, nats.Context(ctx))
	if err != nil {
		return fmt.Errorf("stream %s: %w", BusStream, err)
	}
	if last >= si.State.LastSeq {
		return nil // nothing after it yet (or a sequence past the last): from the next message on
	}
	seq := last + 1
	if seq < si.State.FirstSeq {
		seq = si.State.FirstSeq
	}
	cfg.DeliverPolicy, cfg.OptStartSeq = nats.DeliverByStartSequencePolicy, seq
	// The server expires old messages only every few hundred ms, and the two
	// clocks may differ a little: only a first message clearly older than the
	// limit makes the start by time (which replays more than asked).
	if cutoff := m.cfg.Now().Add(-MaxHistory); si.State.FirstTime.Before(cutoff.Add(-ExpiryTolerance)) {
		cfg.DeliverPolicy, cfg.OptStartSeq, cfg.OptStartTime = nats.DeliverByStartTimePolicy, 0, &cutoff
	}
	return nil
}

// names lists the consumer names of a stream, at most limit of them;
// truncated says there were more.
func (m *Manager) names(ctx context.Context, stream string, limit int) (all []string, truncated bool, err error) {
	for {
		var r struct {
			Total     int      `json:"total"`
			Consumers []string `json:"consumers"`
		}
		if err := m.api(ctx, "$JS.API.CONSUMER.NAMES."+stream, map[string]int{"offset": len(all)}, &r); err != nil {
			return nil, false, fmt.Errorf("consumers of %s: %w", stream, err)
		}
		all = append(all, r.Consumers...)
		if len(all) >= limit && len(all) < r.Total {
			return all, true, nil
		}
		if len(r.Consumers) == 0 || len(all) >= r.Total {
			return all, false, nil
		}
	}
}

// list returns the consumers of a stream with their configuration.
func (m *Manager) list(ctx context.Context, stream string) ([]*nats.ConsumerInfo, error) {
	var all []*nats.ConsumerInfo
	for {
		var r struct {
			Total     int                  `json:"total"`
			Consumers []*nats.ConsumerInfo `json:"consumers"`
		}
		if err := m.api(ctx, "$JS.API.CONSUMER.LIST."+stream, map[string]int{"offset": len(all)}, &r); err != nil {
			return nil, fmt.Errorf("consumers of %s: %w", stream, err)
		}
		all = append(all, r.Consumers...)
		if len(r.Consumers) == 0 || len(all) >= r.Total {
			return all, nil
		}
	}
}

func (m *Manager) delete(ctx context.Context, stream, name string) error {
	if err := m.js.DeleteConsumer(stream, name, nats.Context(ctx)); err != nil && !errors.Is(err, nats.ErrConsumerNotFound) {
		return fmt.Errorf("delete consumer %s: %w", name, err)
	}
	return nil
}

// Remove deletes all consumers of an agent (sign-off).
func (m *Manager) Remove(ctx context.Context, agent string) error {
	return m.RemoveBefore(ctx, agent, time.Time{})
}

// RemoveBefore deletes the consumers of an agent made before the given time
// (the server's time of its bye; zero: all of them). A bye handled late, after
// the same agent logged in again, so leaves the new login's consumers alone:
// the presence consumer carries the server's time of the last login, and a
// login at or after the bye ends it. The consumers are found by their names,
// from the channels the presence consumer records, and by their metadata, not
// by a prefix.
func (m *Manager) RemoveBefore(ctx context.Context, agent string, before time.Time) error {
	if !agentRE.MatchString(agent) {
		return fmt.Errorf("consumers: invalid agent name")
	}
	defer m.lock(agent)()
	pres, err := m.info(ctx, PresenceStream, agent+"_presence")
	if err != nil {
		return err
	}
	if pres != nil && !before.IsZero() && pres.Config.Metadata[metaAgent] == agent {
		if t, err := time.Parse(time.RFC3339Nano, pres.Config.Metadata[metaLogin]); err == nil && !t.Before(before) {
			m.log.Info("consumers", "event", "bye ignored", "agent", agent, "reason", "logged in again since")
			return nil
		}
	}
	n := 0
	for _, c := range m.previous(ctx, agent, pres, m.GoalsOn()) {
		ok := false
		del := func(ctx context.Context) (err error) {
			ok, err = m.deleteOwned(ctx, c.stream, c.name, agent, before)
			return err
		}
		var err error
		if c.stream == GoalsStream { // a missing right on GOALS does not stop the sign-off (RT-6.46)
			err = m.goalsSoft(ctx, agent, del)
		} else {
			err = del(ctx)
		}
		if err != nil {
			return err
		}
		if ok {
			n++
		}
	}
	m.log.Info("consumers", "event", "removed", "agent", agent, "count", n, "reason", "sign-off")
	return nil
}

// RemoveOwner deletes the consumers of every agent of an owner.
func (m *Manager) RemoveOwner(ctx context.Context, owner string) error {
	return m.sweep(ctx, agentStreams(m.GoalsOn()), func(md map[string]string) string {
		if md[metaAgent] != "" && strings.EqualFold(md[metaOwner], owner) {
			return "owner"
		}
		return ""
	}, "owner removed")
}

// BrakeCheck is the emergency brake (callout.Brake): Holds says by which key
// it holds an identity, "" when it does not (RT-6.35 step 5).
type BrakeCheck interface {
	Holds(sub, anchor string) string
}

// SweepBrake removes the consumers of every identity the brake holds, or of
// all when it holds everyone: an agent's and a console login's (RT-6.43 step 1)
// by the `sub` and the anchor in their metadata (#336; the owner's username
// counted too until 0.112.0). A consumer made before 0.111.0 carries neither:
// its owner stands in for the anchor, as it was the anchor before the
// directory's import, also since the brake compares no names, since an agent
// the brake holds never logs in again to have it written. A console login's consumer without them is made anew
// with them at the login's next renewal; one of a person the brake holds, who
// renews no more, is removed only by the global stop, else it ends by its
// inactive threshold (PersonInactiveThreshold).
func (m *Manager) SweepBrake(ctx context.Context, b BrakeCheck) error {
	return m.sweep(ctx, m.sweptStreams(), func(md map[string]string) string {
		return brakeHolds(b, md)
	}, "emergency brake")
}

// brakeHolds says by which key the brake holds a consumer's metadata.
func brakeHolds(b BrakeCheck, md map[string]string) string {
	sub, anchor := md[metaSub], md[metaAnchor]
	switch {
	case md[metaAgent] != "":
		if sub == "" && anchor == "" {
			anchor = md[metaOwner]
		}
		return b.Holds(sub, anchor)
	case md[metaPerson] != "": // without an identity only the global stop holds it
		return b.Holds(sub, anchor)
	}
	return ""
}

// sweptStreams: the agents' streams and those of the console logins'
// consumers: STATS, ASKCARDS while it is there, and the notices bucket while
// it is open.
func (m *Manager) sweptStreams() []string {
	out := append(agentStreams(m.GoalsOn()), StatsStream)
	if m.AskCardsOn() {
		out = append(out, AskCardsStream)
	}
	if !m.noNotices.Load() {
		out = append(out, notices.Stream)
	}
	return out
}

// SweepChannel removes at once every consumer of a channel that was halted or
// retired (ADR-023 point 5, RT-6.50 step 8): an agent's `_ch_` and `_hu_`
// consumers by name, and any consumer, an agent's goals or a console person's,
// whose filters name the channel as a whole subject token. A person's consumer
// that names several channels goes too: it is made again without the closed
// channel at their next credential. A failure on one consumer does not stop
// the others; the errors come back joined.
func (m *Manager) SweepChannel(ctx context.Context, channel string) error {
	if !channelRE.MatchString(channel) {
		return fmt.Errorf("consumers: channel %q is not valid", channel)
	}
	// Exactly the filters EnsureAgent and the person consumers build, so a
	// match is a whole token: "dev" never matches "devops".
	named := map[string]bool{
		m.cfg.Bus + ".ch." + channel + ".*":     true,
		m.cfg.Bus + ".hu." + channel + ".*":     true,
		m.cfg.Bus + ".ans." + channel + ".*":    true,
		m.cfg.Bus + ".remark." + channel + ".*": true,
		m.cfg.Goals + "." + channel + ".v1":     true,
		m.cfg.AskCards + "." + channel + ".*.*": true,
	}
	// By filter only, never by name: a channel name may hold `_`, so the
	// consumer of home `a_ch_dev` also ends in `_ch_dev` (review
	// n1:ai-agent-bus-dev:12607). Every `_ch_` and `_hu_` consumer carries its
	// channel's exact filter, which `named` holds.
	return m.sweepInfo(ctx, m.sweptStreams(), func(ci *nats.ConsumerInfo) string {
		for _, f := range append([]string{ci.Config.FilterSubject}, ci.Config.FilterSubjects...) {
			if named[f] {
				return "filter"
			}
		}
		return ""
	}, "home halted or retired")
}

// sweep deletes the consumers this service made whose metadata choose names
// (an agent's carry the agent and owner, a console login's the person).
func (m *Manager) sweep(ctx context.Context, streams []string, choose func(md map[string]string) string, reason string) error {
	return m.sweepInfo(ctx, streams, func(ci *nats.ConsumerInfo) string { return choose(ci.Config.Metadata) }, reason)
}

// sweepInfo is sweep over the whole consumer; it goes on after a failed one
// and returns every error, joined.
func (m *Manager) sweepInfo(ctx context.Context, streams []string, choose func(ci *nats.ConsumerInfo) string, reason string) error {
	var errs []error
	for _, st := range streams {
		cis, err := m.list(ctx, st)
		if isAPI(err, errStreamNotFound) { // a stream not made (yet) holds no consumer
			continue
		}
		if err != nil { // the other streams are still swept
			errs = append(errs, err)
			continue
		}
		for _, ci := range cis {
			md := ci.Config.Metadata
			by := choose(ci)
			if by == "" {
				continue
			}
			if err := m.delete(ctx, st, ci.Name); err != nil {
				errs = append(errs, err)
				continue
			}
			m.log.Info("consumers", "event", "removed", "agent", md[metaAgent], "person", md[metaPerson],
				"owner", md[metaOwner], "consumer", ci.Name, "reason", reason, "by", by)
		}
	}
	return errors.Join(errs...)
}

// WatchBrake looks at the brake every BrakeInterval until ctx ends and
// removes the consumers of the owners it holds. It returns at once.
func (m *Manager) WatchBrake(ctx context.Context, b BrakeCheck) {
	go func() {
		t := time.NewTicker(m.cfg.BrakeInterval)
		defer t.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-t.C:
				cctx, cancel := context.WithTimeout(ctx, sweepTimeout)
				if err := m.SweepBrake(cctx, b); err != nil && ctx.Err() == nil {
					m.log.Warn("consumers", "event", "brake sweep failed", "reason", err.Error())
				}
				cancel()
			}
		}
	}()
}

// WatchByes subscribes, with an ordered consumer of the service's own, to
// the presence subjects and removes an agent's consumers when it posts
// {"status":"bye"} on its own presence subject. The sender is the last token
// of the subject only, which NATS has checked against the credential. It
// returns once subscribed; the subscription ends with ctx.
func (m *Manager) WatchByes(ctx context.Context) error {
	sub, err := m.js.Subscribe(m.cfg.Presence+".*.*", func(msg *nats.Msg) { m.bye(ctx, msg) },
		nats.BindStream(PresenceStream), nats.OrderedConsumer(), nats.DeliverNew())
	if err != nil {
		return fmt.Errorf("consumers: watching byes: %w", err)
	}
	go func() { <-ctx.Done(); _ = sub.Unsubscribe() }()
	return nil
}

// bye handles one presence message: a bye removes the agent's consumers made
// before the server's time of it; without that time it removes nothing.
func (m *Manager) bye(ctx context.Context, msg *nats.Msg) {
	agent := msg.Subject[strings.LastIndexByte(msg.Subject, '.')+1:]
	var body struct {
		Status string `json:"status"`
	}
	if json.Unmarshal(msg.Data, &body) != nil || body.Status != "bye" || !agentRE.MatchString(agent) {
		return
	}
	if m.cfg.BeforeBye != nil {
		m.cfg.BeforeBye(agent)
	}
	md, err := msg.Metadata()
	if err != nil {
		m.log.Warn("consumers", "event", "bye ignored", "agent", agent, "reason", "no JetStream metadata")
		return
	}
	at := md.Timestamp // the server's time of the bye
	cctx, cancel := context.WithTimeout(ctx, byeTimeout)
	defer cancel()
	if err := m.RemoveBefore(cctx, agent, at); err != nil && ctx.Err() == nil {
		m.log.Warn("consumers", "event", "bye not handled", "agent", agent, "reason", err.Error())
	}
}
