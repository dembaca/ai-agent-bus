package dmrelay

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"strings"
	"sync"
	"testing"
	"time"
	"unicode/utf8"

	"github.com/dembaca/ai-agent-bus/services/bridge/internal/mm"
	"github.com/dembaca/ai-agent-bus/services/bridge/internal/requests"
)

// RT-6.47 (#460): the DM relay posts with the sender's own bot into the direct
// channel with a bot, and carries that bot's replies back over NATS.

const (
	agent   = "ktzejh6qp7ff22dl4fabkrxxz"
	own     = "ownbot00000000000000000001" // the sender's own bridge-made bot
	lab     = "labbot00000000000000000001"
	alice   = "alice000000000000000000001"
	bridge  = "bridge00000000000000000001"
	dmID    = "dm00000000000000000000000a"
	reqID   = "0123456789abcdef0123456789abcdef"
	reqID2  = "fedcba9876543210fedcba9876543210"
	labDesc = "Agent of alice. owner: @alice trusts: @alice"
)

var quiet = slog.New(slog.NewTextHandler(io.Discard, nil))

// fake is the sender's own bot in a fake Mattermost.
type fake struct {
	mu      sync.Mutex
	users   map[string]mm.User // by username
	posts   []mm.Post
	clock   int64
	failGet bool
	created []map[string]any
	me      string // the bot's id; own when empty
	failMe  bool
}

func newFake() *fake {
	return &fake{clock: 1_000_000, users: map[string]mm.User{
		"lab-agent": {ID: lab, Username: "lab-agent", IsBot: true, Description: labDesc},
		"alice":     {ID: alice, Username: "alice"},
		"bridge":    {ID: bridge, Username: "bridge", IsBot: true},
		"gone-bot":  {ID: "gone00000000000000000000001", Username: "gone-bot", IsBot: true, Deactivated: true},
		"agent-other": {ID: "agbot0000000000000000000001", Username: "agent-other", IsBot: true,
			Description: "bus bridge copies of other"},
		"agent-lab": {ID: "labreg000000000000000000001", Username: "agent-lab", IsBot: true,
			Description: "owner: @alice"}, // a registrar bot whose name shares the prefix
	}}
}

func (f *fake) Me(context.Context) (string, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.failMe {
		return "", errors.New("down")
	}
	if f.me == "" {
		return own, nil
	}
	return f.me, nil
}

func (f *fake) UserByName(_ context.Context, name string) (mm.User, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	u, ok := f.users[name]
	if !ok {
		return mm.User{}, fmt.Errorf("x: %w", mm.ErrNoSuchUser)
	}
	return u, nil
}

func (f *fake) DirectChannel(_ context.Context, other string) (string, error) {
	if other == "" {
		return "", errors.New("no user")
	}
	return dmID, nil
}

func (f *fake) Create(_ context.Context, ch, text, root string, props map[string]any) (string, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.clock += 1000
	id := fmt.Sprintf("post%022d", len(f.posts))
	f.posts = append(f.posts, mm.Post{ID: id, UserID: own, ChannelID: ch, RootID: root, Message: text,
		CreateAt: f.clock, Props: props})
	f.created = append(f.created, map[string]any{"text": text, "props": props})
	return id, nil
}

func (f *fake) PostByID(_ context.Context, id string) (mm.Post, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.failGet {
		return mm.Post{}, errors.New("down")
	}
	for _, p := range f.posts {
		if p.ID == id {
			return p, nil
		}
	}
	return mm.Post{}, errors.New("no post")
}

func (f *fake) PostsSince(_ context.Context, _ string, since int64) ([]mm.Post, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	var out []mm.Post
	for _, p := range f.posts {
		if p.CreateAt >= since {
			out = append(out, p)
		}
	}
	return out, nil
}

// reply is the recipient's (or anyone's) post in the DM.
func (f *fake) reply(user, text string, mut func(*mm.Post)) string {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.clock += 1000
	p := mm.Post{ID: fmt.Sprintf("rply%022d", len(f.posts)), UserID: user, ChannelID: dmID, Message: text,
		CreateAt: f.clock}
	if mut != nil {
		mut(&p)
	}
	f.posts = append(f.posts, p)
	return p.ID
}

type bots struct{ p Poster }

func (b bots) Own(context.Context, string) Poster { return b.p }

type pub struct {
	mu   sync.Mutex
	msgs []struct {
		subject string
		data    []byte
	}
	fail bool
}

func (p *pub) Publish(subject string, data []byte) error {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.fail {
		return errors.New("nats down")
	}
	p.msgs = append(p.msgs, struct {
		subject string
		data    []byte
	}{subject, data})
	return nil
}

func rig(t *testing.T) (*Handler, *fake, *pub, *time.Time) {
	t.Helper()
	f, p := newFake(), &pub{}
	now := time.Unix(10_000, 0)
	h := &Handler{Log: quiet, Bots: bots{f}, BridgeBotID: bridge, BotMarker: "bus bridge copies of ", PropsPrefix: "x_",
		Publisher: p, BusPrefix: "bus", Now: func() time.Time { return now }}
	return h, f, p, &now
}

func ask(h *Handler, id, payload string) ([]requests.Reply, error) {
	return h.Piece(context.Background(), agent, requests.Request{V: 1, Request: id, Kind: "dm",
		Payload: json.RawMessage(payload)})
}

func TestADMIsPostedWithTheSendersOwnBotAndItsReplyCarried(t *testing.T) {
	h, f, p, now := rig(t)
	replies, err := ask(h, reqID, `{"to":"@Lab-Agent","text":"go for #459? @channel","props":{"x_kind":"go"}}`)
	if err != nil {
		t.Fatal(err)
	}
	var got struct {
		V       int    `json:"v"`
		Post    string `json:"post"`
		Channel string `json:"channel"`
	}
	if err := json.Unmarshal(replies[0].Result, &got); err != nil || got.Post == "" || got.Channel != dmID {
		t.Fatalf("the answer: %s %v", replies[0].Result, err)
	}
	if len(f.created) != 1 || strings.Contains(f.created[0]["text"].(string), "@channel") ||
		f.created[0]["props"].(map[string]any)["x_kind"] != "go" {
		t.Fatalf("the post: %+v", f.created)
	}
	// the recipient answers; a third author and the sender's own bot are not carried
	r1 := f.reply(lab, "go", nil)
	f.reply(alice, "not mine to carry", nil)
	f.reply(own, "the sender's own", nil)
	f.reply(lab, "system", func(p *mm.Post) { p.Type = "system_join_channel" })
	f.reply(lab, "hook", func(p *mm.Post) { p.Props = map[string]any{"from_webhook": "true"} })
	h.Poll(context.Background())
	if len(p.msgs) != 1 || p.msgs[0].subject != "bus.relay.dm."+agent+"."+lab {
		t.Fatalf("carried: %+v", p.msgs)
	}
	var rep Reply
	if err := json.Unmarshal(p.msgs[0].data, &rep); err != nil || rep.MM != r1 || rep.Text != "go" ||
		rep.From != "lab-agent" || rep.Description != labDesc || rep.V != 1 {
		t.Fatalf("the reply: %+v %v", rep, err)
	}
	// carried once, also at the next poll
	*now = now.Add(FastEvery)
	h.Poll(context.Background())
	if len(p.msgs) != 1 {
		t.Fatalf("carried twice: %d", len(p.msgs))
	}
	// after Lifetime with no relay, the channel is no longer polled
	f.reply(lab, "late", nil)
	*now = now.Add(Lifetime)
	h.Poll(context.Background())
	if len(p.msgs) != 1 {
		t.Fatalf("carried after the lifetime: %d", len(p.msgs))
	}
}

func TestTheSameRequestIDPostsOnce(t *testing.T) {
	h, f, _, _ := rig(t)
	a, err := ask(h, reqID, `{"to":"lab-agent","text":"hi"}`)
	if err != nil {
		t.Fatal(err)
	}
	b, err := ask(h, reqID, `{"to":"lab-agent","text":"hi"}`)
	if err != nil || string(a[0].Result) != string(b[0].Result) || len(f.created) != 1 {
		t.Fatalf("a resend posted again: %d posts, %v", len(f.created), err)
	}
	if _, err := ask(h, reqID2, `{"to":"lab-agent","text":"hi"}`); err != nil || len(f.created) != 2 {
		t.Fatalf("a new request: %v", err)
	}
}

func TestTheRecipientMustBeAnotherBot(t *testing.T) {
	h, f, _, _ := rig(t)
	for payload, want := range map[string]string{
		`{"to":"alice","text":"x"}`:       "a person: ask people with ask_human",
		`{"to":"bridge","text":"x"}`:      "the bridge bot reads no DMs",
		`{"to":"agent-other","text":"x"}`: "DM that agent by its NATS name",
		`{"to":"gone-bot","text":"x"}`:    "deactivated",
		`{"to":"nobody","text":"x"}`:      "no Mattermost user @nobody",
	} {
		if _, err := ask(h, reqID, payload); err == nil || !strings.Contains(err.Error(), want) {
			t.Fatalf("%s: %v, want %q", payload, err, want)
		}
	}
	if len(f.created) != 0 {
		t.Fatalf("posted: %+v", f.created)
	}
	// a registrar bot whose name merely shares the bridge's prefix is reached
	if _, err := ask(h, reqID, `{"to":"agent-lab","text":"x"}`); err != nil {
		t.Fatalf("a registrar bot: %v", err)
	}
}

// A resend while the first request still runs posts nothing; another agent's
// equal request id is its own.
func TestAResendInFlightIsToldToAskAgain(t *testing.T) {
	h, f, _, _ := rig(t)
	d, err := h.reserve(agent, reqID)
	if err != nil || !d.pending {
		t.Fatalf("reserve: %+v %v", d, err)
	}
	if _, err := ask(h, reqID, `{"to":"lab-agent","text":"x"}`); err == nil ||
		!strings.Contains(err.Error(), "still being relayed") {
		t.Fatalf("a resend in flight: %v", err)
	}
	if _, err := h.Piece(context.Background(), "other-agent", requests.Request{V: 1, Request: reqID,
		Kind: "dm", Payload: json.RawMessage(`{"to":"lab-agent","text":"x"}`)}); err != nil {
		t.Fatalf("another agent's equal id: %v", err)
	}
	if len(f.created) != 1 {
		t.Fatalf("posts: %d", len(f.created))
	}
	// a failed relay frees its id for a resend
	h.settle(dkey{agent, reqID}, d, "", "", errors.New("down"))
	if _, err := ask(h, reqID, `{"to":"lab-agent","text":"x"}`); err != nil {
		t.Fatalf("after a failure: %v", err)
	}
}

// A reply too large for one BUS message is cut and marked; HTML is not escaped.
func TestALargeReplyIsCut(t *testing.T) {
	h, f, p, _ := rig(t)
	if _, err := ask(h, reqID, `{"to":"lab-agent","text":"x"}`); err != nil {
		t.Fatal(err)
	}
	f.reply(lab, strings.Repeat("<&>😀", 9000), nil)
	h.Poll(context.Background())
	if len(p.msgs) != 1 || len(p.msgs[0].data) > MaxReply || strings.Contains(string(p.msgs[0].data), `\u003c`) {
		t.Fatalf("the reply: %d messages, %d bytes", len(p.msgs), len(p.msgs[0].data))
	}
	var rep Reply
	if err := json.Unmarshal(p.msgs[0].data, &rep); err != nil || !rep.Cut || !utf8.ValidString(rep.Text) {
		t.Fatalf("cut %v, valid %v: %v", rep.Cut, utf8.ValidString(rep.Text), err)
	}
}

// The description is read again at each carry, and the lower bound moves on.
func TestTheDescriptionIsTodaysAndTheBoundMoves(t *testing.T) {
	h, f, p, now := rig(t)
	if _, err := ask(h, reqID, `{"to":"lab-agent","text":"x"}`); err != nil {
		t.Fatal(err)
	}
	f.reply(lab, "one", nil)
	h.Poll(context.Background())
	f.mu.Lock()
	u := f.users["lab-agent"]
	u.Description = "owner: @mallory"
	f.users["lab-agent"] = u
	f.mu.Unlock()
	f.reply(lab, "two", nil)
	*now = now.Add(FastEvery)
	h.Poll(context.Background())
	var second Reply
	if len(p.msgs) != 2 || json.Unmarshal(p.msgs[1].data, &second) != nil || second.Description != "owner: @mallory" {
		t.Fatalf("the second reply: %d %+v", len(p.msgs), second)
	}
	h.mu.Lock()
	r := h.relays[rkey{agent, dmID}]
	since, seen := r.since, len(r.seen)
	h.mu.Unlock()
	if since != second.At || seen != 1 {
		t.Fatalf("since %d (want %d), seen %d", since, second.At, seen)
	}
	// the name now names another account: nothing is carried under it
	f.mu.Lock()
	u.ID = "someone00000000000000000001"
	f.users["lab-agent"] = u
	f.mu.Unlock()
	f.reply(lab, "three", nil)
	*now = now.Add(FastEvery)
	h.Poll(context.Background())
	if len(p.msgs) != 2 {
		t.Fatalf("carried under another account: %d", len(p.msgs))
	}
}

func TestWithoutAnOwnBotNothingIsPosted(t *testing.T) {
	h, _, _, _ := rig(t)
	h.Bots = bots{nil}
	if _, err := ask(h, reqID, `{"to":"lab-agent","text":"x"}`); err == nil ||
		!strings.Contains(err.Error(), "no Mattermost bot of your own") {
		t.Fatalf("no own bot: %v", err)
	}
	h.Bots = nil
	if _, err := ask(h, reqID, `{"to":"lab-agent","text":"x"}`); err == nil {
		t.Fatal("no bots at all: posted")
	}
}

func TestThePayloadsBoundsAreRefused(t *testing.T) {
	h, f, _, _ := rig(t)
	long := strings.Repeat("a", MaxText+1)
	for _, payload := range []string{
		`{"to":"lab-agent","text":"x","extra":1}`,
		`{"to":"lab-agent","text":"x"} {}`,
		`{"to":"lab agent","text":"x"}`,
		`{"to":"lab-agent","text":"   "}`,
		`{"to":"lab-agent","text":"` + long + `"}`,
		`{"to":"lab-agent","text":"x","props":{"kind":"go"}}`,
		`{"to":"lab-agent","text":"x","props":{"x_nats_id":"n1:home:1"}}`,
		`{"to":"lab-agent","text":"x","props":{"x_list":[1]}}`,
		`{"to":"lab-agent","text":"x","props":{"x_big":"` + strings.Repeat("b", 2100) + `"}}`,
	} {
		if _, err := ask(h, reqID, payload); err == nil {
			t.Fatalf("not refused: %.80s", payload)
		}
	}
	if len(f.created) != 0 {
		t.Fatalf("posted: %d", len(f.created))
	}
}

func TestTheRateAndTheOpenChannelsAreBounded(t *testing.T) {
	h, _, _, now := rig(t)
	for i := 0; i < PerMinute; i++ {
		if _, err := ask(h, fmt.Sprintf("%032d", i), `{"to":"lab-agent","text":"x"}`); err != nil {
			t.Fatalf("DM %d: %v", i, err)
		}
	}
	if _, err := ask(h, fmt.Sprintf("%032d", 99), `{"to":"lab-agent","text":"x"}`); err == nil ||
		!strings.Contains(err.Error(), "try again in a minute") {
		t.Fatalf("over the rate: %v", err)
	}
	*now = now.Add(time.Minute)
	if _, err := ask(h, fmt.Sprintf("%032d", 100), `{"to":"lab-agent","text":"x"}`); err != nil {
		t.Fatalf("a minute later: %v", err)
	}
	// one channel however many DMs; a new one is refused past PerAgent
	h.mu.Lock()
	if len(h.relays) != 1 {
		t.Fatalf("channels: %d", len(h.relays))
	}
	for i := 0; i < PerAgent; i++ {
		h.relays[rkey{agent, fmt.Sprintf("other%d", i)}] = &relay{last: *now, seen: map[string]int64{}}
	}
	h.mu.Unlock()
	if _, err := h.room(rkey{agent, "one-more"}); err == nil {
		t.Fatal("a channel past PerAgent was allowed")
	}
	if _, err := h.room(rkey{agent, dmID}); err != nil {
		t.Fatalf("the channel polled already: %v", err)
	}
}

func TestAFailedPublishIsCarriedAtTheNextPoll(t *testing.T) {
	h, f, p, now := rig(t)
	if _, err := ask(h, reqID, `{"to":"lab-agent","text":"x"}`); err != nil {
		t.Fatal(err)
	}
	f.reply(lab, "answer", nil)
	p.fail = true
	h.Poll(context.Background())
	p.fail = false
	*now = now.Add(FastEvery)
	h.Poll(context.Background())
	if len(p.msgs) != 1 {
		t.Fatalf("carried %d times, want once after the failure", len(p.msgs))
	}
}

func TestAnUnreadPostTimeStillPollsFromTheBridgesClock(t *testing.T) {
	h, f, p, _ := rig(t)
	f.failGet = true
	if _, err := ask(h, reqID, `{"to":"lab-agent","text":"x"}`); err != nil {
		t.Fatal(err)
	}
	h.mu.Lock()
	r := h.relays[rkey{agent, dmID}]
	since := r.since
	h.mu.Unlock()
	if since != h.now().Add(-clockSlack).UnixMilli() {
		t.Fatalf("since %d", since)
	}
	_ = p
}

type owners map[string]string // bot id -> native owner username

func (o owners) NativeOwner(_ context.Context, bot string) (Native, bool) {
	n, ok := o[bot]
	// the account fields as Mattermost would show them, so an anchors fake can
	// bind the owner (#472)
	return Native{Username: n, UserID: "u-" + n, AuthService: "openid", AuthData: "k-" + n}, ok
}

// anchors binds the owner's account to the person's anchor as the login
// service's record would (inbound.Accounts.Bound, #472): the account must
// still log in as its binding was proven, so another auth answers "". Not
// caught up (as after a NATS gap, #486 review), no anchor is stated.
type anchors struct {
	bound    map[string]string // owner user id -> anchor
	caughtUp bool
}

func (a anchors) CaughtUp() bool { return a.caughtUp }

func (a anchors) Bound(userID, authService, authData string) string {
	if authService != "openid" || authData == "" {
		return ""
	}
	return a.bound[userID]
}

// #461 cross-review: the reply states an owner only as checked against the
// bot's native owner, the rule of the MCP server's owners.decide, stricter.
func TestCheckedOwner(t *testing.T) {
	for _, c := range []struct {
		desc, native string
		ok           bool
		want         string
	}{
		{"Agent · for @Alice · trusts @alice", "alice", true, "alice"},
		{"Agent · for @alice · trusts @alice", "Alice", true, "alice"},
		{"Agent · for @mallory · trusts @mallory", "alice", true, ""}, // the description disagrees
		{"Agent · for @alice", "", false, ""},                         // not readable: none
		{"Agent · for @alice", "alice", false, ""},
		{"Agent · unbound · via agent-registrar", "registrar", true, ""},
		{"Agent · via agent-registrar", "registrar", true, ""}, // the registrar's own account
		{"a bot a person made", "bob", true, "bob"},            // no for @, not the registrar's
		{"Agent · for @al ice", "al", true, "al"},
	} {
		if got := CheckedOwner(c.desc, c.native, c.ok); got != c.want {
			t.Errorf("CheckedOwner(%q, %q, %v) = %q, want %q", c.desc, c.native, c.ok, got, c.want)
		}
	}
}

func TestARepliesOwnerIsTheCheckedOne(t *testing.T) {
	h, f, p, now := rig(t)
	h.Owners = owners{lab: "alice"}
	f.users["lab-agent"] = mm.User{ID: lab, Username: "lab-agent", IsBot: true,
		Description: "Agent · for @alice · trusts @alice"}
	if _, err := ask(h, reqID, `{"to":"lab-agent","text":"x"}`); err != nil {
		t.Fatal(err)
	}
	f.reply(lab, "one", nil)
	h.Poll(context.Background())
	// the description is edited to name another owner: no owner at all
	f.mu.Lock()
	f.users["lab-agent"] = mm.User{ID: lab, Username: "lab-agent", IsBot: true,
		Description: "Agent · for @mallory · trusts @mallory"}
	f.mu.Unlock()
	f.reply(lab, "two", nil)
	*now = now.Add(FastEvery)
	h.Poll(context.Background())
	var one, two Reply
	if len(p.msgs) != 2 || json.Unmarshal(p.msgs[0].data, &one) != nil || json.Unmarshal(p.msgs[1].data, &two) != nil {
		t.Fatalf("replies: %d", len(p.msgs))
	}
	if one.Owner != "alice" || two.Owner != "" {
		t.Fatalf("owners %q then %q", one.Owner, two.Owner)
	}
	h.Owners = nil // without the admin token's read: no owner
	f.reply(lab, "three", nil)
	*now = now.Add(FastEvery)
	h.Poll(context.Background())
	var three Reply
	if len(p.msgs) != 3 || json.Unmarshal(p.msgs[2].data, &three) != nil || three.Owner != "" {
		t.Fatalf("without Owners: %+v", three)
	}
}

// #472: beside the checked owner the reply states the anchor the login
// service's account record binds that owner's account to; "" without a fresh
// binding, for an unchecked owner, and without Anchors (an older bridge).
func TestARepliesOwnerAnchorIsTheBoundOne(t *testing.T) {
	h, f, p, now := rig(t)
	h.Owners = owners{lab: "alice"}
	h.Anchors = anchors{bound: map[string]string{"u-alice": "a-alice"}, caughtUp: true}
	f.users["lab-agent"] = mm.User{ID: lab, Username: "lab-agent", IsBot: true,
		Description: "Agent · for @alice · trusts @alice"}
	if _, err := ask(h, reqID, `{"to":"lab-agent","text":"x"}`); err != nil {
		t.Fatal(err)
	}
	f.reply(lab, "one", nil)
	h.Poll(context.Background())
	// the owner was not checked (the description names another): no anchor
	f.mu.Lock()
	f.users["lab-agent"] = mm.User{ID: lab, Username: "lab-agent", IsBot: true,
		Description: "Agent · for @mallory · trusts @mallory"}
	f.mu.Unlock()
	f.reply(lab, "two", nil)
	*now = now.Add(FastEvery)
	h.Poll(context.Background())
	// no account record binds the owner: no anchor
	f.mu.Lock()
	f.users["lab-agent"] = mm.User{ID: lab, Username: "lab-agent", IsBot: true,
		Description: "Agent · for @alice · trusts @alice"}
	f.mu.Unlock()
	h.Anchors = anchors{bound: map[string]string{}, caughtUp: true}
	f.reply(lab, "three", nil)
	*now = now.Add(FastEvery)
	h.Poll(context.Background())
	// without Anchors (an older bridge): no anchor beside the checked owner
	h.Anchors = nil
	f.reply(lab, "four", nil)
	*now = now.Add(FastEvery)
	h.Poll(context.Background())
	// not caught up (a re-read after a NATS gap, #486 review): no anchor
	h.Anchors = anchors{bound: map[string]string{"u-alice": "a-alice"}}
	f.reply(lab, "five", nil)
	*now = now.Add(FastEvery)
	h.Poll(context.Background())
	var got [5]Reply
	if len(p.msgs) != 5 {
		t.Fatalf("replies: %d", len(p.msgs))
	}
	for i, m := range p.msgs {
		if json.Unmarshal(m.data, &got[i]) != nil {
			t.Fatal("reply does not decode")
		}
	}
	if got[0].Owner != "alice" || got[0].OwnerAnchor != "a-alice" {
		t.Fatalf("one (bound): %+v", got[0])
	}
	if got[1].Owner != "" || got[1].OwnerAnchor != "" {
		t.Fatalf("two (unchecked owner): %+v", got[1])
	}
	if got[2].Owner != "alice" || got[2].OwnerAnchor != "" {
		t.Fatalf("three (no binding): %+v", got[2])
	}
	if got[3].Owner != "alice" || got[3].OwnerAnchor != "" {
		t.Fatalf("four (no Anchors): %+v", got[3])
	}
	if got[4].Owner != "alice" || got[4].OwnerAnchor != "" {
		t.Fatalf("five (not caught up): %+v", got[4])
	}
}

// #461 cross-review: the relay takes the agent's own bot again at each poll and
// ends when that bot changed (the owner's account record moved).
func TestTheRelayEndsWhenTheAgentsBotChanged(t *testing.T) {
	h, f, p, now := rig(t)
	if _, err := ask(h, reqID, `{"to":"lab-agent","text":"x"}`); err != nil {
		t.Fatal(err)
	}
	f.reply(lab, "answer", nil)
	f.mu.Lock()
	f.me = "otherbot000000000000000001"
	f.mu.Unlock()
	h.Poll(context.Background())
	h.mu.Lock()
	left := len(h.relays)
	h.mu.Unlock()
	if len(p.msgs) != 0 || left != 0 {
		t.Fatalf("carried %d with another bot, %d relays left", len(p.msgs), left)
	}
	_ = now
}

// #461 cross-review: room reserves the slot before the post, so requests of
// one agent cannot pass PerAgent; a failed post gives it back.
func TestTheChannelSlotIsReservedBeforeThePost(t *testing.T) {
	h, _, _, now := rig(t)
	h.mu.Lock()
	h.relays = map[rkey]*relay{}
	for i := 0; i < PerAgent-1; i++ {
		h.relays[rkey{agent, fmt.Sprintf("other%d", i)}] = &relay{last: *now, seen: map[string]int64{}}
	}
	h.mu.Unlock()
	if ok, err := h.room(rkey{agent, "a"}); !ok || err != nil {
		t.Fatalf("the last slot: %v %v", ok, err)
	}
	if _, err := h.room(rkey{agent, "b"}); err == nil {
		t.Fatal("a second request passed the bound while the first was posting")
	}
	h.release(rkey{agent, "a"})
	if ok, err := h.room(rkey{agent, "b"}); !ok || err != nil {
		t.Fatalf("after the release: %v %v", ok, err)
	}
}

// #461 cross-review: one agent's channels take at most PerTick reads a tick.
func TestOneAgentsChannelsArePolledAFewATick(t *testing.T) {
	h, f, _, now := rig(t)
	h.mu.Lock()
	h.relays = map[rkey]*relay{}
	for i := 0; i < PerTick+3; i++ {
		h.relays[rkey{agent, fmt.Sprintf("dm%d", i)}] = &relay{poster: f, bot: own, other: lab,
			otherName: "lab-agent", last: *now, next: *now, seen: map[string]int64{}}
	}
	h.mu.Unlock()
	h.Poll(context.Background())
	h.mu.Lock()
	due := 0
	for _, r := range h.relays {
		if !now.Before(r.next) {
			due++
		}
	}
	h.mu.Unlock()
	if due != 3 {
		t.Fatalf("%d channels still due after one tick, want 3", due)
	}
}

// #461 delta read: the bot's id not read at the post is learnt at the first
// poll, never taken as a changed bot; a failed read later only skips a poll.
func TestABotIDNotReadAtThePostIsLearntAtThePoll(t *testing.T) {
	h, f, p, now := rig(t)
	f.failMe = true
	if _, err := ask(h, reqID, `{"to":"lab-agent","text":"x"}`); err != nil {
		t.Fatal(err)
	}
	f.reply(lab, "answer", nil)
	h.Poll(context.Background()) // still down: nothing carried, the relay stays
	h.mu.Lock()
	n := len(h.relays)
	h.mu.Unlock()
	if n != 1 || len(p.msgs) != 0 {
		t.Fatalf("%d relays, %d carried", n, len(p.msgs))
	}
	f.mu.Lock()
	f.failMe = false
	f.mu.Unlock()
	*now = now.Add(FastEvery)
	h.Poll(context.Background())
	h.mu.Lock()
	r := h.relays[rkey{agent, dmID}]
	bot := ""
	if r != nil {
		bot = r.bot
	}
	h.mu.Unlock()
	if bot != own || len(p.msgs) != 1 {
		t.Fatalf("bot %q, %d carried", bot, len(p.msgs))
	}
}
