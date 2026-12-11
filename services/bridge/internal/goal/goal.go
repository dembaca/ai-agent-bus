// Package goal answers the goal request (RT-6.46): the crown holder of a home
// the bridge serves posts the record of that home's goals on
// <req>.goal.<agent>, and the bridge stores it on <goals>.<home>.v1, the
// stream GOALS.
//
// The bridge is the only writer of a goal record. An agent's credential has no
// right on the goals prefix: the record belongs to the home, not to the agent
// that wrote it, so the subject cannot end with a writer's name, and the one
// place that already reads the crown claims for a write - the header line - is
// the one that checks this write too. Without it, every reader (the console,
// an agent's server) would have to decide afresh whether the writer held the
// crown at that time, and the claims keep no history to answer that (RT-6.38).
//
// A record is a full snapshot: the newest message on a home's subject is the
// home's state, the older ones are the trend the console draws. Nothing is
// measured - the percent and the end are the coordinator's estimate and say
// which agent made them and when (RT-6.46 step 3).
package goal

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"regexp"
	"slices"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"github.com/nats-io/nats.go"

	"github.com/dembaca/choirbus/services/bridge/internal/homes"
	"github.com/dembaca/choirbus/services/bridge/internal/presence"
	"github.com/dembaca/choirbus/services/bridge/internal/requests"
)

const (
	// DefaultPrefix is the goal records' subject prefix (CB_BRIDGE_GOALS_PREFIX,
	// the login service's CB_AUTH_GOALS_PREFIX): <goals>.<home>.v1.
	DefaultPrefix = "goals"
	// Suffix ends a home's subject: one subject per home, so the stream's
	// newest message there is the home's current record.
	Suffix = ".v1"

	// MaxGoals and MaxSteps bound one record: the stream takes 32 KiB a
	// message (consumers.goalsMaxMsgSize), and a home that plans for more puts
	// the rest into the linked issues and pulls (a step is no ticket).
	MaxGoals = 16
	MaxSteps = 32
	MaxLinks = 8

	// Window is how fresh a claimant's presence must be for the crown check:
	// the same 90 s as the header line (RT-6.38 step 2).
	Window = 90 * time.Second
)

// maxText bounds a title, a step's name and a goal's id.
const (
	maxText   = 200
	maxRepo   = 140
	maxWho    = 64
	maxLink   = 300
	maxRecord = 32 << 10
)

// The five step states, as the console draws them (RT-6.46 step 1).
var stepStates = []string{"open", "in-progress", "in-check", "waits-human", "done"}

// The five goal states; paused since 0.117.0 (#785), with its reason in Why.
var goalStates = []string{"proposed", "active", "paused", "done", "dropped"}

var (
	idRE   = regexp.MustCompile(`^[a-z0-9][a-z0-9._-]{0,63}$`)
	repoRE = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._-]{0,62}/[A-Za-z0-9._-]{1,99}$`)
	dateRE = regexp.MustCompile(`^\d{4}-\d{2}-\d{2}$`)
)

// Payload is what the agent sends: the home and the goals. The writer and the
// time are the bridge's, never the body's.
type Payload struct {
	V     int    `json:"v"`
	Home  string `json:"home"`
	Goals []Goal `json:"goals"`
}

// Record is what the bridge stores: the payload, with the sender's name and
// the server's time, so every reader knows who wrote it and when.
type Record struct {
	V     int    `json:"v"`
	Home  string `json:"home"`
	By    string `json:"by"`
	At    string `json:"at"`
	Goals []Goal `json:"goals"`
}

// Goal is one wanted result with its ordered steps (RT-6.46 step 1).
type Goal struct {
	ID       string    `json:"id"`
	Title    string    `json:"title"`
	Repo     string    `json:"repo,omitempty"`
	State    string    `json:"state"`
	Why      string    `json:"why,omitempty"` // a paused goal's reason (#785); only with paused
	Start    string    `json:"start,omitempty"`
	Estimate *Estimate `json:"estimate,omitempty"`
	Steps    []Step    `json:"steps,omitempty"`
}

// Estimate is the coordinator's estimate, never a measurement: the percent,
// the estimated end and which agent said so when. A goal without one is n/a.
// The bridge writes By and At itself (the sender and the server's time), so the
// stored record names who estimated, whatever the body said.
type Estimate struct {
	Percent int    `json:"percent"`
	End     string `json:"end,omitempty"`
	By      string `json:"by,omitempty"`
	At      string `json:"at,omitempty"`
}

// Step is one step of a goal: its name and state, how heavy it is drawn
// (weight, 1 when absent) and the issues, pulls or documents it points at.
type Step struct {
	Name   string   `json:"name"`
	State  string   `json:"state"`
	Weight int      `json:"weight,omitempty"`
	Who    string   `json:"who,omitempty"`
	Links  []string `json:"links,omitempty"`
}

// Result is the answer's result: the record is published on the home's subject.
// It is no proof that JetStream stored it — the streams are no_ack (ADR-014 point
// 16), so a permission violation or a missing stream is silent here — and the
// caller that needs proof reads its own record back through its goals consumer
// (RT-6.46 step 2).
type Result struct {
	V         int    `json:"v"`
	Published bool   `json:"published"`
	At        string `json:"at"` // the record's at, which the caller's read-back must carry
}

// Publisher stores a record on the goals subject of its home.
type Publisher interface {
	Publish(ctx context.Context, subject string, body []byte) error
}

// NATS publishes on the bridge's connection in the tenant account, the one the
// server's configuration lets publish <goals>.<home>.v1 (nats-server.example.conf)
// and nothing else of the stream. The flush proves only that the server took the
// bytes: no_ack streams answer no publish, so a missing stream shows here as
// nothing. A refused publish does show: the server's answer is asynchronous, and
// LastError carries it after the flush (RT-6.46 step 2). The caller's proof is
// its own goals consumer delivering the record back.
type NATS struct {
	NC *nats.Conn
}

// flushTimeout bounds the flush: the request worker's context has no deadline
// (requests.go), and nats.go refuses a flush without one after the publish
// already went out — which would answer every real write with an error.
const flushTimeout = 2 * time.Second

var violationRE = regexp.MustCompile(`Permissions Violation for (Publish|Subscription) to "([^"]+)"`)

// refusedPublish names a server refusal of this publish, else nil: an
// asynchronous violation of another subject is not this record's.
func refusedPublish(err error, subject string) error {
	if err == nil || !errors.Is(err, nats.ErrPermissionViolation) {
		return nil
	}
	m := violationRE.FindStringSubmatch(err.Error())
	if len(m) < 3 || !strings.EqualFold(m[1], "publish") || m[2] != subject {
		return nil
	}
	return fmt.Errorf("the server refuses the publish on %s: %w", subject, err)
}

// Publish implements Publisher.
func (n NATS) Publish(ctx context.Context, subject string, body []byte) error {
	if n.NC == nil {
		return errors.New("no NATS connection")
	}
	// nats.go's LastError keeps the last asynchronous error until the next one
	// replaces it, so a refusal from before a granted right would answer every
	// later publish: only an error that arrived during this publish is its own.
	before := n.NC.LastError()
	if err := n.NC.Publish(subject, body); err != nil {
		return err
	}
	flush, cancel := context.WithTimeout(ctx, flushTimeout)
	defer cancel()
	if err := n.NC.FlushWithContext(flush); err != nil {
		return err
	}
	after := n.NC.LastError()
	if after == before {
		return nil
	}
	return refusedPublish(after, subject)
}

// Writer answers one home's goal request: the home is served, the claims name
// the sender its holder, and the record validates. The zero Writer refuses.
type Writer struct {
	Homes    *homes.Set // the homes the bridge serves
	Claims   *presence.Claims
	Presence presence.PresenceOf
	Prefix   string // the goals subject prefix; "" takes DefaultPrefix
	Window   time.Duration
	Member   func(channel, name string) bool // as the crown counts it (Snapshot.CrownMember, #597); nil: none
	// MembersRead says the memberships Member reads were read to their end
	// (Snapshot.MembersRead); before that a record is refused as "not read yet;
	// try again", never as "not the crown holder". nil waits for nothing.
	MembersRead func() bool
	Publisher   Publisher
}

// subject is the home's record subject: <goals>.<home><Suffix>.
func (w *Writer) subject(home string) string {
	prefix := w.Prefix
	if prefix == "" {
		prefix = DefaultPrefix
	}
	return prefix + "." + home + Suffix
}

// Piece answers one goal request of agent (the subject's last token).
func (w *Writer) Piece(ctx context.Context, agent string, req requests.Request) ([]requests.Reply, error) {
	p, err := w.holds(agent, req)
	if err != nil {
		return nil, err
	}
	if err := check(p); err != nil {
		return nil, err
	}
	at := w.Claims.Now().UTC().Format(time.RFC3339)
	body, err := record(p, agent, at)
	if err != nil {
		return nil, err
	}
	if w.Publisher == nil {
		return nil, errors.New("no goal record is stored: the bridge has no NATS connection")
	}
	if err := w.Publisher.Publish(ctx, w.subject(p.Home), body); err != nil {
		return nil, fmt.Errorf("the record was not published: %w", err)
	}
	out, err := json.Marshal(Result{V: 1, Published: true, At: at})
	if err != nil {
		return nil, err
	}
	return []requests.Reply{{Result: out}}, nil
}

// holds decodes the request and says whether agent may write that home's record: the
// home is one the bridge serves, the claims are read and name the sender its holder.
func (w *Writer) holds(agent string, req requests.Request) (Payload, error) {
	var p Payload
	dec := json.NewDecoder(bytes.NewReader(req.Payload))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&p); err != nil || dec.More() {
		return p, errors.New(`a goal request's payload is {"v":1,"home":<home>,"goals":[…]}`)
	}
	if !w.Homes.Has(p.Home) {
		return p, fmt.Errorf("the bridge serves no home %.64q", p.Home)
	}
	if w.Claims == nil || !w.Claims.Read() {
		return p, errors.New("the crown claims are not read yet; try again")
	}
	if w.MembersRead != nil && !w.MembersRead() {
		return p, errors.New("the memberships are not read yet; try again")
	}
	window := w.Window
	if window == 0 {
		window = Window
	}
	if holder := w.Claims.Holder(p.Home, w.Presence, window, w.Member); holder != agent {
		return p, fmt.Errorf("not the crown holder of ~%.64s by the claims (RT-6.38)", p.Home)
	}
	return p, nil
}

// record is the stored body: the payload plus the bridge's own by and at. The estimate's
// author and time are the bridge's too: the holder's word is the goal, never an
// attribution it wrote itself (RT-6.46 step 5).
func record(p Payload, agent, at string) ([]byte, error) {
	for i := range p.Goals {
		if e := p.Goals[i].Estimate; e != nil {
			e.By, e.At = agent, at
		}
	}
	body, err := json.Marshal(Record{V: 1, Home: p.Home, By: agent, At: at, Goals: p.Goals})
	if err != nil {
		return nil, err
	}
	if len(body) > maxRecord {
		return nil, fmt.Errorf("the record is over %d bytes: shorten the step names or the links", maxRecord)
	}
	return body, nil
}

// check validates one record's goals strictly: every field known, every name
// of its own kind, the dates real and the weights in range.
func check(p Payload) error {
	if p.V != 1 {
		return errors.New("the record's v is not 1")
	}
	if len(p.Goals) == 0 {
		return errors.New("a record carries at least one goal")
	}
	if len(p.Goals) > MaxGoals {
		return fmt.Errorf("a record carries at most %d goals", MaxGoals)
	}
	ids := map[string]bool{}
	for i := range p.Goals {
		g := &p.Goals[i]
		where := fmt.Sprintf("goal %d", i+1)
		if ids[g.ID] {
			return fmt.Errorf("%s: the id %q is given twice", where, g.ID)
		}
		ids[g.ID] = true
		if err := goalHead(where, g); err != nil {
			return err
		}
		if err := goalBody(where, g); err != nil {
			return err
		}
	}
	return nil
}

// goalHead checks a goal's own fields: id, title, repo, state and start.
func goalHead(where string, g *Goal) error {
	if !idRE.MatchString(g.ID) {
		return fmt.Errorf("%s: the id is 1-64 characters of a-z, 0-9, '.', '_' and '-'", where)
	}
	if err := text(g.Title); err != nil {
		return fmt.Errorf("%s: %w", where, err)
	}
	if g.Repo != "" && (!repoRE.MatchString(g.Repo) || len(g.Repo) > maxRepo) {
		return fmt.Errorf("%s: the repo is <owner>/<name>, letters, digits, '.', '_' and '-'", where)
	}
	if !slices.Contains(goalStates, g.State) {
		return fmt.Errorf("%s: the state is one of %s", where, strings.Join(goalStates, ", "))
	}
	if err := paused(g); err != nil {
		return fmt.Errorf("%s: %w", where, err)
	}
	if g.Start != "" && !realDate(g.Start) {
		return fmt.Errorf("%s: the start is no YYYY-MM-DD date", where)
	}
	return nil
}

// paused checks a goal's why: a paused goal says why, one printable line of at most
// maxText characters, and no other state carries one (#785).
func paused(g *Goal) error {
	if g.State != "paused" {
		if g.Why != "" {
			return errors.New("only a paused goal has a why")
		}
		return nil
	}
	if err := text(g.Why); err != nil {
		return fmt.Errorf("a paused goal's why %w", err)
	}
	return nil
}

// goalBody checks a goal's estimate and its steps.
func goalBody(where string, g *Goal) error {
	if err := estimate(g.Estimate); err != nil {
		return fmt.Errorf("%s: %w", where, err)
	}
	if len(g.Steps) > MaxSteps {
		return fmt.Errorf("%s: at most %d steps", where, MaxSteps)
	}
	for j := range g.Steps {
		if err := step(g.Steps[j]); err != nil {
			return fmt.Errorf("%s step %d: %w", where, j+1, err)
		}
	}
	return nil
}

func estimate(e *Estimate) error {
	if e == nil {
		return nil
	}
	if e.Percent < 0 || e.Percent > 100 {
		return errors.New("the percent is 0 to 100")
	}
	if e.End != "" && !realDate(e.End) {
		return errors.New("the estimated end is no YYYY-MM-DD date")
	}
	if len(e.By) > maxWho || !printable(e.By) {
		return fmt.Errorf("the estimate's by is at most %d printable characters", maxWho)
	}
	if e.At != "" {
		if _, err := time.Parse(time.RFC3339, e.At); err != nil {
			return errors.New("the estimate's at is no RFC 3339 time")
		}
	}
	return nil
}

func step(s Step) error {
	if err := text(s.Name); err != nil {
		return err
	}
	if !slices.Contains(stepStates, s.State) {
		return fmt.Errorf("the state is one of %s", strings.Join(stepStates, ", "))
	}
	if s.Weight < 0 || s.Weight > 10 {
		return errors.New("the weight is 1 to 10; leave it out for 1")
	}
	if len(s.Who) > maxWho || !printable(s.Who) {
		return fmt.Errorf("who is at most %d printable characters", maxWho)
	}
	return links(s.Links)
}

// links checks a step's links: at most MaxLinks, each an https URL with a host.
func links(ls []string) error {
	if len(ls) > MaxLinks {
		return fmt.Errorf("at most %d links", MaxLinks)
	}
	for _, l := range ls {
		if !httpsLink(l) {
			return fmt.Errorf("a link is an https URL with a host, no userinfo and no space, at most %d bytes", maxLink)
		}
	}
	return nil
}

func httpsLink(l string) bool {
	u, err := url.Parse(l)
	return err == nil && u.Scheme == "https" && u.Hostname() != "" && u.User == nil && len(l) <= maxLink &&
		printable(l) && !strings.ContainsFunc(l, unicode.IsSpace)
}

// text checks a title or a name: present, not only space, one line and short
// (in runes, as a reader counts them).
func text(s string) error {
	if strings.TrimSpace(s) == "" {
		return errors.New("is empty")
	}
	if utf8.RuneCountInString(s) > maxText {
		return fmt.Errorf("is over %d characters", maxText)
	}
	if !utf8.ValidString(s) || strings.ContainsAny(s, "\r\n\t") || !printable(s) {
		return errors.New("is not one printable line")
	}
	return nil
}

// printable is utf8 text without C0 or C1 control characters and without the
// bidirectional overrides and isolates, which would let a title draw a line the
// reader does not read (RT-6.46 step 6).
func printable(s string) bool {
	if !utf8.ValidString(s) {
		return false
	}
	for _, r := range s {
		if r < 0x20 || (r >= 0x7f && r <= 0x9f) || (r >= 0x202a && r <= 0x202e) || (r >= 0x2066 && r <= 0x2069) {
			return false
		}
	}
	return true
}

func realDate(s string) bool {
	if !dateRE.MatchString(s) {
		return false
	}
	_, err := time.Parse("2006-01-02", s)
	return err == nil
}
