package agentbots

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"slices"
	"sort"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/dembaca/choirbus/services/bridge/internal/presence"
	"github.com/dembaca/choirbus/services/bridge/internal/registrar/mattermost"
)

// fakeMM is the part of Mattermost's API the bot management and a bot's
// own client use (RT-6.44).
type fakeMM struct {
	mu      sync.Mutex
	srv     *httptest.Server
	users   map[string]map[string]any // by id: id, username, is_bot, roles
	bots    map[string]map[string]any // by user id: description, owner_id
	tokens  map[string][]map[string]any
	byToken map[string]string // token -> user id
	members map[string][]string
	team    map[string]bool // the users Mattermost has in the team
	created int
	revoked []string
	posts   []map[string]any
	seq     int
	// reactions by "user/post/emoji"; removedBy the callers of each removal
	reactions   map[string]bool
	removedBy   []string
	listed      int             // bot listings (the sweep)
	tried       int             // bot creations asked for, refused ones too
	toggled     []string        // "disable <id>", "enable <id>"
	failDisable string          // a bot id whose disable and enable fail
	failPatch   string          // a bot id whose description cannot be changed
	private     map[string]bool // channels whose type is P
	noChannel   map[string]bool // channels the team does not have (a 404 join)
}

func newFake(t *testing.T) *fakeMM {
	f := &fakeMM{users: map[string]map[string]any{}, bots: map[string]map[string]any{},
		tokens: map[string][]map[string]any{}, byToken: map[string]string{}, members: map[string][]string{},
		team:      map[string]bool{},
		reactions: map[string]bool{}, private: map[string]bool{}, noChannel: map[string]bool{}}
	f.users["admin"] = map[string]any{"id": "admin", "username": "bus-admin", "is_bot": false, "roles": "system_user system_admin"}
	f.users["poster"] = map[string]any{"id": "poster", "username": "bridge", "is_bot": true, "roles": "system_user"}
	f.users["alice"] = map[string]any{"id": "alice", "username": "alice.x", "roles": "system_user"}
	f.users["bob"] = map[string]any{"id": "bob", "username": "bob", "roles": "system_user"}
	f.byToken["admin-token"], f.byToken["post-token"] = "admin", "poster"
	f.srv = httptest.NewServer(http.HandlerFunc(f.serve))
	t.Cleanup(f.srv.Close)
	return f
}

func (f *fakeMM) serve(w http.ResponseWriter, r *http.Request) {
	f.mu.Lock()
	defer f.mu.Unlock()
	caller := f.byToken[strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")]
	if caller == "" {
		w.WriteHeader(http.StatusUnauthorized)
		return
	}
	var body map[string]any
	_ = json.NewDecoder(r.Body).Decode(&body)
	p := strings.Split(strings.TrimPrefix(r.URL.Path, "/api/v4/"), "/")
	out := func(v any) { _ = json.NewEncoder(w).Encode(v) }
	key := r.Method + " " + strings.Join(p, "/")
	switch {
	case key == "GET users/me":
		out(f.users[caller])
	case r.Method == "GET" && len(p) == 2 && p[0] == "users":
		if u, ok := f.users[p[1]]; ok {
			out(u)
			return
		}
		w.WriteHeader(http.StatusNotFound)
	case key == "POST reactions":
		f.reactions[caller+"/"+body["post_id"].(string)+"/"+body["emoji_name"].(string)] = true
		out(map[string]any{})
	case r.Method == "DELETE" && len(p) == 6 && p[0] == "users" && p[2] == "posts" && p[4] == "reactions":
		if p[1] != caller && !strings.Contains(f.users[caller]["roles"].(string), "system_admin") {
			w.WriteHeader(http.StatusForbidden)
			return
		}
		k := p[1] + "/" + p[3] + "/" + p[5]
		if !f.reactions[k] {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		delete(f.reactions, k)
		f.removedBy = append(f.removedBy, caller)
		out(map[string]any{})
	case r.Method == "GET" && len(p) == 3 && p[0] == "users" && p[1] == "username":
		for _, u := range f.users {
			if u["username"] == p[2] {
				out(u)
				return
			}
		}
		w.WriteHeader(http.StatusNotFound)
	case key == "POST bots":
		f.tried++
		if f.users[caller]["is_bot"] == true { // Mattermost's createBot refuses a bot's session (#366)
			w.WriteHeader(http.StatusForbidden)
			_, _ = w.Write([]byte(`{"id":"api.context.permissions.app_error"}`))
			return
		}
		f.seq++
		id := fmt.Sprintf("bot%d", f.seq)
		f.created++
		f.users[id] = map[string]any{"id": id, "username": body["username"], "is_bot": true, "roles": "system_user"}
		f.bots[id] = map[string]any{"user_id": id, "username": body["username"], "description": body["description"], "owner_id": caller}
		out(f.bots[id])
	case r.Method == "GET" && len(p) == 2 && p[0] == "bots":
		if b, ok := f.bots[p[1]]; ok && (b["delete_at"] == nil || r.URL.Query().Get("include_deleted") == "true") {
			out(b)
			return
		}
		w.WriteHeader(http.StatusNotFound)
	case r.Method == "PUT" && len(p) == 2 && p[0] == "bots":
		b, ok := f.bots[p[1]]
		if !ok || p[1] == f.failPatch {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		b["description"] = body["description"]
		out(b)
	case key == "GET bots":
		// the enabled bots, by user id, one page (the sweep, RT-6.44 step 8)
		f.listed++
		ids := make([]string, 0, len(f.bots))
		for id, b := range f.bots {
			if b["delete_at"] == nil {
				ids = append(ids, id)
			}
		}
		sort.Strings(ids)
		page, _ := strconv.Atoi(r.URL.Query().Get("page"))
		per, _ := strconv.Atoi(r.URL.Query().Get("per_page"))
		list := []map[string]any{}
		for i, id := range ids {
			if i >= page*per && i < (page+1)*per {
				list = append(list, f.bots[id])
			}
		}
		out(list)
	case r.Method == "POST" && len(p) == 3 && p[0] == "bots" && (p[2] == "disable" || p[2] == "enable"):
		b, ok := f.bots[p[1]]
		if !ok || p[1] == f.failDisable {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		if p[2] == "disable" {
			b["delete_at"], f.users[p[1]]["delete_at"] = int64(1), int64(1)
			for tok, id := range f.byToken {
				if id == p[1] {
					delete(f.byToken, tok)
				}
			}
		} else {
			delete(b, "delete_at")
			delete(f.users[p[1]], "delete_at")
		}
		f.toggled = append(f.toggled, p[2]+" "+p[1])
		out(b)
	case r.Method == "POST" && len(p) == 4 && p[0] == "bots" && p[2] == "assign":
		f.bots[p[1]]["owner_id"] = p[3]
		out(f.bots[p[1]])
	case key == "POST users/tokens/revoke":
		id := body["token_id"].(string)
		f.revoked = append(f.revoked, id)
		for _, ts := range f.tokens {
			for _, t := range ts {
				if t["id"] == id {
					t["is_active"] = false
					delete(f.byToken, t["token"].(string))
				}
			}
		}
	case len(p) == 3 && p[0] == "users" && p[2] == "tokens" && r.Method == "GET":
		page, _ := strconv.Atoi(r.URL.Query().Get("page"))
		per, _ := strconv.Atoi(r.URL.Query().Get("per_page"))
		if per == 0 {
			per = 60
		}
		list := []map[string]any{}
		for i, t := range f.tokens[p[1]] {
			if i >= page*per && i < (page+1)*per {
				list = append(list, map[string]any{"id": t["id"], "description": t["description"], "is_active": t["is_active"]})
			}
		}
		out(list)
	case len(p) == 3 && p[0] == "users" && p[2] == "tokens" && r.Method == "POST":
		f.seq++
		tok := map[string]any{"id": fmt.Sprintf("tid%d", f.seq), "token": fmt.Sprintf("tok%d", f.seq),
			"description": body["description"], "is_active": true}
		f.tokens[p[1]] = append(f.tokens[p[1]], tok)
		f.byToken[tok["token"].(string)] = p[1]
		out(tok)
	case key == "GET teams/name/team":
		out(map[string]any{"id": "tid"})
	case key == "POST teams/tid/members":
		f.team[body["user_id"].(string)] = true
		out(map[string]any{})
	case r.Method == "GET" && len(p) == 5 && p[2] == "channels" && p[3] == "name":
		if f.noChannel[p[4]] {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		typ := "O"
		if f.private[p[4]] {
			typ = "P"
		}
		out(map[string]any{"id": "c-" + p[4], "type": typ})
	case r.Method == "POST" && len(p) == 3 && p[0] == "channels" && p[2] == "members":
		uid, _ := body["user_id"].(string)
		if !f.team[uid] { // Mattermost refuses a channel add for a user outside the team
			w.WriteHeader(http.StatusForbidden)
			return
		}
		f.members[p[1]] = append(f.members[p[1]], uid)
		out(map[string]any{})
	case r.Method == "GET" && len(p) == 4 && p[0] == "channels" && p[2] == "members":
		if !slices.Contains(f.members[p[1]], p[3]) {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		out(map[string]any{"channel_id": p[1], "user_id": p[3]})
	case key == "PUT users/me/preferences", key == "POST channels/members/me/view":
		out(map[string]any{})
	case key == "POST channels/direct":
		out(map[string]any{"id": "dm", "type": "D"})
	case key == "POST posts":
		body["user_id"] = caller
		f.posts = append(f.posts, body)
		out(map[string]any{"id": fmt.Sprintf("p%d", len(f.posts))})
	default:
		w.WriteHeader(http.StatusNotImplemented)
	}
}

func quiet() *slog.Logger { return slog.New(slog.NewTextHandler(io.Discard, nil)) }

// owners stands for the login service's account records: anchor to user id.
type owners map[string]string

func (o owners) Owner(anchor string) string { return o[anchor] }

func (o owners) Anchor(userID string) string {
	for anchor, uid := range o {
		if uid == userID {
			return anchor
		}
	}
	return ""
}

// aliceRecord binds alice's anchor to her account; her username is alice.x
// in Mattermost too, but nothing reads that.
func aliceRecord() owners { return owners{"alice.x": "alice"} }

func newBots(t *testing.T, f *fakeMM, snap *presence.Snapshot) *Bots {
	t.Helper()
	return newBotsOf(t, f, snap, aliceRecord())
}

func newBotsOf(t *testing.T, f *fakeMM, snap *presence.Snapshot, o Owners) *Bots {
	t.Helper()
	adm, err := mattermost.New(mattermost.Config{URL: f.srv.URL, Token: "admin-token", Team: "team",
		HideBotDM: true, TokenDescription: TokenDescription}, quiet())
	if err != nil {
		t.Fatal(err)
	}
	b := &Bots{Admin: adm, Presence: snap, Owners: o, Prefix: "bb-", URL: f.srv.URL, Log: quiet()}
	if err := b.Check(context.Background(), "post-token"); err != nil {
		t.Fatal(err)
	}
	return b
}

func aliceAgent() *presence.Snapshot {
	s := presence.New()
	s.Observed("agent-a", "alice~x", "", presence.Online, time.Now())
	return s
}

// RT-6.44: the bot is created once, owned by the presence owner, joined to
// the home, and posts with a token of its own; after a restart the bridge
// finds it, mints a new token and revokes the earlier one.
func TestABotIsCreatedOnceAndFoundAfterARestart(t *testing.T) {
	f := newFake(t)
	ctx := context.Background()
	b := newBots(t, f, aliceAgent())
	s := b.Bot(ctx, "agent-a", "home")
	if s == nil {
		t.Fatal("no bot")
	}
	if b.Bot(ctx, "agent-a", "home") != s {
		t.Fatal("a second use set the bot up again")
	}
	if _, err := s.Create(ctx, "c-home", "hi", "", map[string]any{"x_nats_id": "n1:home:1"}); err != nil {
		t.Fatal(err)
	}
	f.mu.Lock()
	bot := f.bots["bot1"]
	if f.created != 1 || bot["username"] != "bb-agent-a" || bot["owner_id"] != "alice" ||
		!strings.HasPrefix(bot["description"].(string), Marker) {
		t.Fatalf("created %d: %v", f.created, bot)
	}
	if f.posts[0]["user_id"] != "bot1" {
		t.Fatalf("posted as %v", f.posts[0]["user_id"])
	}
	first := f.tokens["bot1"][0]["id"]
	f.mu.Unlock()

	restarted := newBots(t, f, aliceAgent())
	if restarted.Bot(ctx, "agent-a", "home") == nil {
		t.Fatal("the bot was not found after a restart")
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.created != 1 {
		t.Fatalf("created again: %d", f.created)
	}
	if len(f.revoked) != 1 || f.revoked[0] != first || len(f.tokens["bot1"]) != 2 {
		t.Fatalf("revoked %v, tokens %v", f.revoked, f.tokens["bot1"])
	}
}

// RT-6.44: a token of the bot that the bridge did not mint is kept.
func TestOnlyTheBridgesEarlierTokensAreRevoked(t *testing.T) {
	f := newFake(t)
	ctx := context.Background()
	newBots(t, f, aliceAgent()).Bot(ctx, "agent-a", "home")
	f.mu.Lock()
	f.tokens["bot1"] = append(f.tokens["bot1"], map[string]any{"id": "other", "token": "x", "description": "someone's", "is_active": true})
	f.mu.Unlock()
	newBots(t, f, aliceAgent()).Bot(ctx, "agent-a", "home")
	f.mu.Lock()
	defer f.mu.Unlock()
	if len(f.revoked) != 1 || f.revoked[0] == "other" {
		t.Fatalf("revoked %v", f.revoked)
	}
}

// RT-6.44: the bot joins each home once, on its first use there.
func TestTheBotJoinsEachHomeOnce(t *testing.T) {
	f := newFake(t)
	ctx := context.Background()
	b := newBots(t, f, aliceAgent())
	for _, h := range []string{"home", "home", "other"} {
		if b.Bot(ctx, "agent-a", h) == nil {
			t.Fatal("no bot")
		}
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if len(f.members["c-home"]) != 1 || len(f.members["c-other"]) != 1 || len(f.tokens["bot1"]) != 1 {
		t.Fatalf("members %v, tokens %v", f.members, f.tokens["bot1"])
	}
}

// RT-6.44: a bot of that name the bridge did not make, or that another
// person owns, is never posted with: the bridge bot posts instead.
func TestAForeignBotOfTheSameNameGivesTheFallback(t *testing.T) {
	ctx := context.Background()
	for _, tc := range []struct {
		name string
		bot  map[string]any // nil: a person's account
	}{
		{"unmarked", map[string]any{"description": "someone's bot", "owner_id": "alice"}},
		{"another agent's mark", map[string]any{"description": Marker + "agent-ab", "owner_id": "alice"}},
		{"the mark with more after it", map[string]any{"description": Marker + "agent-a and more", "owner_id": "alice"}},
		{"another owner", map[string]any{"description": Marker + "agent-a", "owner_id": "bob"}},
		{"a person", nil},
	} {
		f := newFake(t)
		f.users["x"] = map[string]any{"id": "x", "username": "bb-agent-a", "is_bot": tc.bot != nil}
		if tc.bot != nil {
			f.bots["x"] = tc.bot
		}
		b := newBots(t, f, aliceAgent())
		if b.Bot(ctx, "agent-a", "home") != nil {
			t.Errorf("%s: posted with it", tc.name)
		}
		if f.created != 0 || len(f.tokens["x"]) != 0 {
			t.Errorf("%s: created %d, tokens %v", tc.name, f.created, f.tokens["x"])
		}
	}
}

// RT-6.44: without a presence there is no owner to bind: the bridge bot
// posts, and the bot is made once the presence is there.
func TestUnknownPresenceGivesTheFallback(t *testing.T) {
	f := newFake(t)
	ctx := context.Background()
	snap := presence.New()
	snap.Observed("agent-n", "-", "", presence.Online, time.Now())
	b := newBots(t, f, snap)
	if b.Bot(ctx, "agent-a", "home") != nil || b.Bot(ctx, "agent-n", "home") != nil || f.created != 0 {
		t.Fatal("a bot without a known owner")
	}
	snap.Observed("agent-a", "alice~x", "", presence.Online, time.Now())
	if b.Bot(ctx, "agent-a", "home") == nil {
		t.Fatal("no bot once the presence is known")
	}
}

// RT-6.44, #390: the bus allows upper case in a name, Mattermost's usernames
// do not and are found regardless of case. "Agent-A" never gets the bot of
// "agent-a" (nor one of its own): no lookup, no creation, and agent-a keeps
// its own bot.
func TestAnUpperCaseNameNeverGetsTheLowerCaseBot(t *testing.T) {
	f := newFake(t)
	ctx := context.Background()
	snap := aliceAgent()
	snap.Observed("Agent-A", "alice~x", "", presence.Online, time.Now())
	b := newBots(t, f, snap)
	own := b.Bot(ctx, "agent-a", "home")
	if own == nil {
		t.Fatal("agent-a has no bot")
	}
	f.mu.Lock()
	created := f.created
	f.mu.Unlock()
	for _, name := range []string{"Agent-A", "AGENT-A", "a" + strings.Repeat("b", 70)} {
		if b.CanHave(name) {
			t.Errorf("%s can have a bot", name)
		}
		if s := b.Bot(ctx, name, "home"); s != nil {
			t.Fatalf("%s got a bot (the lower-case one: %v)", name, s == own)
		}
		if c, err := b.Client(ctx, name, "home"); c != nil || err == nil {
			t.Fatalf("%s got a client", name)
		}
	}
	if !b.CanHave("agent-a") {
		t.Fatal("agent-a cannot have a bot")
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.created != created {
		t.Fatalf("created %d, want %d", f.created, created)
	}
}

// RT-6.44: a failure falls back and is not tried again within the backoff;
// Forget does the same after Mattermost failed a post.
func TestAFailureBacksOffPerName(t *testing.T) {
	f := newFake(t)
	ctx := context.Background()
	now := time.Unix(1000, 0)
	b := newBots(t, f, aliceAgent())
	b.Now = func() time.Time { return now }
	delete(f.users, "alice") // the owner cannot be resolved
	if b.Bot(ctx, "agent-a", "home") != nil {
		t.Fatal("a bot without its owner")
	}
	f.users["alice"] = map[string]any{"id": "alice", "username": "alice.x"}
	if b.Bot(ctx, "agent-a", "home") != nil {
		t.Fatal("tried again within the backoff")
	}
	now = now.Add(DefaultBackoff)
	if b.Bot(ctx, "agent-a", "home") == nil {
		t.Fatal("not tried again after the backoff")
	}
	b.Forget("agent-a")
	if b.Bot(ctx, "agent-a", "home") != nil {
		t.Fatal("a forgotten bot was used within the backoff")
	}
}

// #505: a later read inside the backoff still names what failed the first time, so a history
// read says why its bot is missing instead of "its bot failed before" alone.
func TestTheBackoffNamesTheCauseOfTheFirstFailure(t *testing.T) {
	f := newFake(t)
	ctx := context.Background()
	b := newBots(t, f, aliceAgent())
	delete(f.users, "alice") // the owner cannot be resolved: the first failure
	_, first := b.Client(ctx, "agent-a", "home")
	if first == nil {
		t.Fatal("the first read did not fail")
	}
	_, second := b.Client(ctx, "agent-a", "home")
	if second == nil || !strings.Contains(second.Error(), "its bot failed before (") ||
		!strings.Contains(second.Error(), first.Error()[:min(len(first.Error()), 40)]) {
		t.Fatalf("the second read inside the backoff: %v (the first: %v)", second, first)
	}
}

// RT-6.44: many posts of a new agent at once make one bot.
func TestOneCreationPerNameAtATime(t *testing.T) {
	f := newFake(t)
	b := newBots(t, f, aliceAgent())
	var wg sync.WaitGroup
	for i := 0; i < 8; i++ {
		wg.Add(1)
		go func() { defer wg.Done(); b.Bot(context.Background(), "agent-a", "home") }()
	}
	wg.Wait()
	if f.created != 1 || len(f.tokens["bot1"]) != 1 {
		t.Fatalf("created %d, tokens %v", f.created, f.tokens["bot1"])
	}
}

// RT-6.44: the start refuses an admin account without system_admin, one that
// is the posting bot, and a posting bot with system_admin; a bot admin with
// system_admin starts (it creates no bots: the next test).
func TestTheStartChecks(t *testing.T) {
	for _, tc := range []struct {
		name         string
		admin, poser string // roles
		adminBot     bool
		ok           bool
		same         bool // the posting token is the admin account's
	}{
		{"as configured: a regular user", "system_user system_admin", "system_user", false, true, false},
		{"a bot admin starts", "system_user system_admin", "system_user", true, true, false},
		{"the admin has no system_admin", "system_user", "system_user", false, false, false},
		{"a bot admin without system_admin", "system_user", "system_user", true, false, false},
		{"a bot admin is the posting bot under another token", "system_user system_admin", "system_user", true, false, true},
		{"a regular admin is the posting account under another token", "system_user system_admin", "system_user", false, false, true},
		{"the posting bot has system_admin", "system_user system_admin", "system_user system_admin", false, false, false},
		{"the posting bot may post everywhere", "system_user system_admin", "system_user system_post_all", false, true, false},
		{"the posting bot has system_manager", "system_user system_admin", "system_user system_manager", false, false, false},
		{"the posting bot has system_user_manager", "system_user system_admin", "system_user system_user_manager", false, false, false},
		{"the posting bot has system_read_only_admin", "system_user system_admin", "system_user system_read_only_admin", false, false, false},
		{"the posting bot has a custom role", "system_user system_admin", "system_user custom_role", false, false, false},
	} {
		f := newFake(t)
		f.users["admin"]["roles"], f.users["admin"]["is_bot"] = tc.admin, tc.adminBot
		f.users["poster"]["roles"] = tc.poser
		if tc.same {
			f.byToken["post-token"] = "admin"
		}
		adm, err := mattermost.New(mattermost.Config{URL: f.srv.URL, Token: "admin-token", Team: "team"}, quiet())
		if err != nil {
			t.Fatal(err)
		}
		err = (&Bots{Admin: adm, Log: quiet()}).Check(context.Background(), "post-token")
		if (err == nil) != tc.ok {
			t.Errorf("%s: %v", tc.name, err)
		}
	}
}

// RT-6.44, issue #366: Mattermost lets no bot create bots, so a bot admin
// never asks for one: a new agent posts as the bridge bot, while a bot made
// before (with a regular user's admin token) is found, minted and posted with.
func TestABotAdminCreatesNoBotButUsesThoseThere(t *testing.T) {
	f := newFake(t)
	ctx := context.Background()
	snap := aliceAgent()
	snap.Observed("agent-b", "alice~x", "", presence.Online, time.Now())
	if newBotsOf(t, f, snap, aliceRecord()).Bot(ctx, "agent-a", "home") == nil {
		t.Fatal("a regular user's admin token made no bot")
	}
	f.mu.Lock()
	f.users["admin"]["is_bot"] = true
	f.mu.Unlock()
	b := newBotsOf(t, f, snap, aliceRecord())
	if b.Bot(ctx, "agent-a", "home") == nil {
		t.Fatal("a bot admin did not use the bot already there")
	}
	if b.Bot(ctx, "agent-b", "home") != nil {
		t.Fatal("a bot admin gave a new agent a bot")
	}
	b.Now = func() time.Time { return time.Now().Add(DefaultBackoff) }
	if _, err := b.Client(ctx, "agent-b", "home"); !errors.Is(err, errBotAdmin) {
		t.Fatalf("the refusal is %v", err)
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.tried != 1 || f.created != 1 {
		t.Fatalf("creations asked for %d, made %d: a bot admin asked Mattermost", f.tried, f.created)
	}
}

// RT-6.44: a marked bot the admin account owns is bound to the agent's owner
// only while the bridge never minted it a token (a creation cut short before
// its bind); one with such a token, now the admin account's by someone's
// hand, is refused as another owner's and left as it is.
func TestAnAdminOwnedBotIsBoundOnlyBeforeItsFirstToken(t *testing.T) {
	ctx := context.Background()
	for _, tc := range []struct {
		name   string
		issued bool
	}{{"cut short before its bind", false}, {"owned by the admin with a bridge token", true}} {
		f := newFake(t)
		f.users["bot9"] = map[string]any{"id": "bot9", "username": "bb-agent-a", "is_bot": true, "roles": "system_user"}
		f.bots["bot9"] = map[string]any{"user_id": "bot9", "username": "bb-agent-a",
			"description": Marker + "agent-a", "owner_id": "admin"}
		if tc.issued {
			f.tokens["bot9"] = []map[string]any{{"id": "tid9", "token": "tok9", "description": TokenDescription, "is_active": false}}
		}
		got := newBots(t, f, aliceAgent()).Bot(ctx, "agent-a", "home") != nil
		f.mu.Lock()
		owner := f.bots["bot9"]["owner_id"]
		f.mu.Unlock()
		switch {
		case tc.issued && (got || owner != "admin"):
			t.Errorf("%s: used %v, owner %v", tc.name, got, owner)
		case !tc.issued && (!got || owner != "alice"):
			t.Errorf("%s: used %v, owner %v", tc.name, got, owner)
		}
	}
}

// RT-6.44: an account record that binds the admin account to a person is
// logged once.
func TestAnAdminWithAnAccountRecordIsLoggedOnce(t *testing.T) {
	f := newFake(t)
	var buf strings.Builder
	adm, err := mattermost.New(mattermost.Config{URL: f.srv.URL, Token: "admin-token", Team: "team",
		TokenDescription: TokenDescription}, quiet())
	if err != nil {
		t.Fatal(err)
	}
	var mu sync.Mutex
	log := slog.New(slog.NewTextHandler(writerFunc(func(p []byte) (int, error) {
		mu.Lock()
		defer mu.Unlock()
		return buf.Write(p)
	}), nil))
	b := &Bots{Admin: adm, Presence: aliceAgent(), Owners: owners{"alice.x": "alice", "ops.admin": "admin"},
		Prefix: "bb-", URL: f.srv.URL, Log: log}
	if err := b.Check(context.Background(), "post-token"); err != nil {
		t.Fatal(err)
	}
	b.Bot(context.Background(), "agent-a", "home")
	b.Bot(context.Background(), "agent-a", "other")
	mu.Lock()
	defer mu.Unlock()
	if n := strings.Count(buf.String(), "binds the admin account to a person"); n != 1 {
		t.Fatalf("logged %d times:\n%s", n, buf.String())
	}
}

type writerFunc func([]byte) (int, error)

func (w writerFunc) Write(p []byte) (int, error) { return w(p) }

// RT-6.44: the owner is the account the login service's record binds to the
// presence owner's anchor, never whoever holds that anchor as a username.
func TestTheOwnerComesFromTheAccountRecordNotTheUsername(t *testing.T) {
	f := newFake(t)
	ctx := context.Background()
	f.users["mallory"] = map[string]any{"id": "mallory", "username": "ali", "roles": "system_user"}
	snap := presence.New()
	snap.Observed("agent-a", "ali", "", presence.Online, time.Now())
	b := newBotsOf(t, f, snap, owners{"ali": "alice"})
	if b.Bot(ctx, "agent-a", "home") == nil {
		t.Fatal("no bot")
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if owner := f.bots["bot1"]["owner_id"]; owner != "alice" {
		t.Fatalf("owned by %v", owner)
	}
}

// RT-6.44: no record for the anchor gives the bridge bot, never a lookup by
// username; the bot is made once the record is there.
func TestNoAccountRecordGivesTheFallback(t *testing.T) {
	f := newFake(t)
	ctx := context.Background()
	o := owners{}
	b := newBotsOf(t, f, aliceAgent(), o)
	if b.Bot(ctx, "agent-a", "home") != nil || f.created != 0 {
		t.Fatal("a bot without an account record")
	}
	o["alice.x"] = "alice"
	if b.Bot(ctx, "agent-a", "home") == nil {
		t.Fatal("no bot once the record is there")
	}
	if (&Bots{Admin: b.Admin, Presence: aliceAgent(), Prefix: "bb-", Log: quiet()}).Bot(ctx, "agent-a", "home") != nil {
		t.Fatal("a bot without the account records")
	}
}

// RT-6.44: when the record moves the anchor to another account, the bot
// bound to the earlier one is not used any more, now or after a restart.
func TestARecordChangeStopsTheBot(t *testing.T) {
	f := newFake(t)
	ctx := context.Background()
	o := aliceRecord()
	b := newBotsOf(t, f, aliceAgent(), o)
	if b.Bot(ctx, "agent-a", "home") == nil {
		t.Fatal("no bot")
	}
	o["alice.x"] = "bob"
	if b.Bot(ctx, "agent-a", "home") != nil {
		t.Fatal("the bot of the earlier owner was used")
	}
	if newBotsOf(t, f, aliceAgent(), owners{"alice.x": "bob"}).Bot(ctx, "agent-a", "home") != nil {
		t.Fatal("the bot of the earlier owner was used after a restart")
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.created != 1 || f.bots["bot1"]["owner_id"] != "alice" {
		t.Fatalf("created %d, owner %v", f.created, f.bots["bot1"]["owner_id"])
	}
}

// RT-6.44: a restart revokes all the bridge's earlier tokens of the bot,
// beyond the first page of the list.
func TestEveryPageOfEarlierTokensIsRevoked(t *testing.T) {
	f := newFake(t)
	ctx := context.Background()
	newBots(t, f, aliceAgent()).Bot(ctx, "agent-a", "home")
	f.mu.Lock()
	for i := range 450 {
		f.tokens["bot1"] = append(f.tokens["bot1"], map[string]any{"id": fmt.Sprintf("old%d", i),
			"token": fmt.Sprintf("old%d", i), "description": TokenDescription, "is_active": true})
	}
	f.mu.Unlock()
	newBots(t, f, aliceAgent()).Bot(ctx, "agent-a", "home")
	f.mu.Lock()
	defer f.mu.Unlock()
	if len(f.revoked) != 451 {
		t.Fatalf("revoked %d", len(f.revoked))
	}
}

// RT-6.44: the removal of a bot's reaction goes through its own client while
// it has one; within the backoff, and after a restart without an owner, the
// admin account removes it as the bot. One gone already is no error.
func TestABotsReactionIsRemovedWhateverStateTheBotIsIn(t *testing.T) {
	f := newFake(t)
	ctx := context.Background()
	b := newBots(t, f, aliceAgent())
	s := b.Bot(ctx, "agent-a", "home")
	for _, post := range []string{"p1", "p2", "p3"} {
		if err := s.React(ctx, post, "eyes"); err != nil {
			t.Fatal(err)
		}
	}
	if err := b.Unreact(ctx, "agent-a", "p1", "eyes"); err != nil {
		t.Fatal(err)
	}
	b.Forget("agent-a") // within the backoff now
	if err := b.Unreact(ctx, "agent-a", "p2", "eyes"); err != nil {
		t.Fatal(err)
	}
	restarted := newBotsOf(t, f, aliceAgent(), owners{})
	if err := restarted.Unreact(ctx, "agent-a", "p3", "eyes"); err != nil {
		t.Fatal(err)
	}
	if err := restarted.Unreact(ctx, "agent-a", "p3", "eyes"); err != nil {
		t.Fatalf("gone already: %v", err)
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if len(f.reactions) != 0 || strings.Join(f.removedBy, " ") != "bot1 admin admin" {
		t.Fatalf("left %v, removed by %v", f.reactions, f.removedBy)
	}
}

// #434: a read joins the agent's bot to the channel when it is not a member
// yet - the read's own gates decided the channel is the agent's - logs one INFO
// line for the join, and does not join again on the next read. The posting path
// (Bot) still joins without looking.
func TestAReadJoinsTheBotsBotAndLogsItOnce(t *testing.T) {
	f := newFake(t)
	ctx := context.Background()
	var buf strings.Builder
	var mu sync.Mutex
	log := slog.New(slog.NewTextHandler(writerFunc(func(p []byte) (int, error) {
		mu.Lock()
		defer mu.Unlock()
		return buf.Write(p)
	}), nil))
	adm, err := mattermost.New(mattermost.Config{URL: f.srv.URL, Token: "admin-token", Team: "team",
		HideBotDM: true, TokenDescription: TokenDescription}, quiet())
	if err != nil {
		t.Fatal(err)
	}
	b := &Bots{Admin: adm, Presence: aliceAgent(), Owners: aliceRecord(), Prefix: "bb-",
		URL: f.srv.URL, Log: log}
	if err := b.Check(ctx, "post-token"); err != nil {
		t.Fatal(err)
	}
	// not a member yet: the read joins it, and that is logged once
	c, err := b.Client(ctx, "agent-a", "guest")
	if err != nil || c == nil {
		t.Fatalf("a read on a channel the bot is not in: %v %v", c, err)
	}
	// A read joins, so no NotInChannel comes out of it here; its code is still
	// what the refusal carries (agentbots.NotThisChannelCode), pinned by the
	// history read's own test of a bot outside the channel.
	f.mu.Lock()
	joined := len(f.members["c-guest"])
	f.mu.Unlock()
	if joined != 1 {
		t.Fatalf("the read joined %d times, want 1", joined)
	}
	mu.Lock()
	line := strings.Count(buf.String(), "joined the agent's bot to the channel for a read")
	mu.Unlock()
	if line != 1 {
		t.Fatalf("the join was logged %d times, want 1:\n%s", line, buf.String())
	}
	// the next read finds the membership cached and joins nothing
	if _, err := b.Client(ctx, "agent-a", "guest"); err != nil {
		t.Fatal(err)
	}
	f.mu.Lock()
	joined = len(f.members["c-guest"])
	f.mu.Unlock()
	if joined != 1 {
		t.Fatalf("a second read joined again: %d", joined)
	}
	// the posting path joins without a membership check, as before
	if b.Bot(ctx, "agent-a", "other") == nil {
		t.Fatal("the posting path joined no bot")
	}

	noOwner := newBotsOf(t, f, aliceAgent(), owners{})
	if c, err := noOwner.Client(ctx, "agent-a", "home"); err == nil || c != nil {
		t.Fatalf("without an owner: %v %v", c, err)
	}
}

// fakeJoins is the store's join memory (#434), in memory for the tests.
type fakeJoins struct {
	mu  sync.Mutex
	m   map[string]bool
	err error
}

func (j *fakeJoins) Joined(_ context.Context, name, channel string) (bool, error) {
	if j.err != nil {
		return false, j.err
	}
	j.mu.Lock()
	defer j.mu.Unlock()
	return j.m["j."+name+"."+channel], nil
}

func (j *fakeJoins) MarkJoined(_ context.Context, name, channel string) error {
	if j.err != nil {
		return j.err
	}
	j.mu.Lock()
	defer j.mu.Unlock()
	j.m["j."+name+"."+channel] = true
	return nil
}

func (j *fakeJoins) UnmarkJoined(_ context.Context, name, channel string) error {
	if j.err != nil {
		return j.err
	}
	j.mu.Lock()
	defer j.mu.Unlock()
	delete(j.m, "j."+name+"."+channel)
	return nil
}

// #434, the crown's decision: a person who removes the bot from a channel sees
// the removal stand - the bridge refuses the read and never joins again, also
// after a restart (the mark is where the bridge's state is).
func TestARemovedBotIsNotJoinedAgain(t *testing.T) {
	f := newFake(t)
	ctx := context.Background()
	joins := &fakeJoins{m: map[string]bool{}}
	b := newBots(t, f, aliceAgent())
	b.Joins = joins
	if c, err := b.Client(ctx, "agent-a", "guest"); err != nil || c == nil {
		t.Fatalf("the first read: %v %v", c, err)
	}
	f.mu.Lock()
	f.members["c-guest"] = nil // a person removed it
	f.mu.Unlock()
	_, err := b.Client(ctx, "agent-a", "guest")
	if err == nil || !strings.Contains(err.Error(), "removed from ~guest by a person") {
		t.Fatalf("a removed bot: %v", err)
	}
	f.mu.Lock()
	joined := len(f.members["c-guest"])
	f.mu.Unlock()
	if joined != 0 {
		t.Fatalf("the read joined it again: %d", joined)
	}
	// a restart keeps the mark: the next process refuses alike
	restarted := newBots(t, f, aliceAgent())
	restarted.Joins = joins
	if _, err := restarted.Client(ctx, "agent-a", "guest"); err == nil ||
		!strings.Contains(err.Error(), "removed from ~guest") {
		t.Fatalf("after a restart: %v", err)
	}
}

// #434: a channel the team does not have is an error, and it sets no posting
// backoff - the posting path still works for another channel.
func TestAJoinOfAChannelTheTeamDoesNotHaveIsAnErrorAndBacksNothing(t *testing.T) {
	f := newFake(t)
	f.noChannel["ghost"] = true
	ctx := context.Background()
	b := newBots(t, f, aliceAgent())
	if _, err := b.Client(ctx, "agent-a", "ghost"); err == nil ||
		!strings.Contains(err.Error(), `channel "ghost"`) {
		t.Fatalf("a channel that is not there: %v", err)
	}
	if b.Bot(ctx, "agent-a", "home") == nil {
		t.Fatal("the failed read's join backed the posting path off")
	}
}

// #434: a failed join is throttled per agent and channel, and the throttle is
// the join's alone: the next read inside it asks Mattermost nothing.
func TestAFailedJoinIsThrottledForItsChannelAlone(t *testing.T) {
	f := newFake(t)
	f.noChannel["ghost"] = true
	ctx := context.Background()
	b := newBots(t, f, aliceAgent())
	if _, err := b.Client(ctx, "agent-a", "ghost"); err == nil {
		t.Fatal("the first join did not fail")
	}
	if _, err := b.Client(ctx, "agent-a", "ghost"); err == nil ||
		!strings.Contains(err.Error(), "the join of ~ghost failed before; trying again in") {
		t.Fatalf("a second read inside the throttle: %v", err)
	}
	if c, err := b.Client(ctx, "agent-a", "home"); err != nil || c == nil {
		t.Fatalf("another channel is throttled too: %v %v", c, err)
	}
}

// #434: the join's INFO line says whether the channel is private.
func TestAJoinLogsWhetherTheChannelIsPrivate(t *testing.T) {
	f := newFake(t)
	f.private["secret"] = true
	ctx := context.Background()
	var buf strings.Builder
	var mu sync.Mutex
	log := slog.New(slog.NewTextHandler(writerFunc(func(p []byte) (int, error) {
		mu.Lock()
		defer mu.Unlock()
		return buf.Write(p)
	}), nil))
	adm, err := mattermost.New(mattermost.Config{URL: f.srv.URL, Token: "admin-token", Team: "team",
		HideBotDM: true, TokenDescription: TokenDescription}, quiet())
	if err != nil {
		t.Fatal(err)
	}
	b := &Bots{Admin: adm, Presence: aliceAgent(), Owners: aliceRecord(), Prefix: "bb-",
		URL: f.srv.URL, Log: log}
	if err := b.Check(ctx, "post-token"); err != nil {
		t.Fatal(err)
	}
	if _, err := b.Client(ctx, "agent-a", "secret"); err != nil {
		t.Fatal(err)
	}
	mu.Lock()
	defer mu.Unlock()
	if !strings.Contains(buf.String(), "private=true") {
		t.Fatalf("the join's line does not say private:\n%s", buf.String())
	}
}

// #434: the posting path asks the record too - after a restart, a person's
// removal keeps the bridge from posting under the bot as well as from reading.
func TestARemovedBotIsNotUsedForAPostAfterARestart(t *testing.T) {
	f := newFake(t)
	ctx := context.Background()
	joins := &fakeJoins{m: map[string]bool{}}
	b := newBots(t, f, aliceAgent())
	b.Joins = joins
	if _, err := b.Client(ctx, "agent-a", "guest"); err != nil {
		t.Fatal(err)
	}
	f.mu.Lock()
	f.members["c-guest"] = nil // a person removed it
	f.mu.Unlock()
	restarted := newBots(t, f, aliceAgent())
	restarted.Joins = joins
	if s := restarted.Bot(ctx, "agent-a", "guest"); s != nil {
		t.Fatal("a removed bot posts again after a restart")
	}
	f.mu.Lock()
	joined := len(f.members["c-guest"])
	f.mu.Unlock()
	if joined != 0 {
		t.Fatalf("the removed bot was joined again: %d", joined)
	}
}

// #434: a join record that cannot be read is an error, never a "never joined":
// the read and the post both refuse rather than undo a removal.
func TestAJoinRecordThatCannotBeReadRefuses(t *testing.T) {
	f := newFake(t)
	ctx := context.Background()
	b := newBots(t, f, aliceAgent())
	b.Joins = &fakeJoins{m: map[string]bool{}, err: errors.New("bits lost")}
	if _, err := b.Client(ctx, "agent-a", "guest"); err == nil ||
		!strings.Contains(err.Error(), "the join record of ~guest: bits lost") {
		t.Fatalf("a read with an unreadable record: %v", err)
	}
	if _, err := b.Client(ctx, "agent-a", "home"); err == nil {
		t.Fatal("the client itself is fine; the record is not")
	}
	if s := b.Bot(ctx, "agent-a", "home"); s != nil {
		t.Fatal("a post went out with an unreadable record")
	}
}

// #434: a MarkJoined that fails keeps this run's mark, so a removal inside the
// run still stands.
func TestAFailedMarkStillRemembersTheJoinInThisRun(t *testing.T) {
	f := newFake(t)
	ctx := context.Background()
	joins := &fakeJoins{m: map[string]bool{}}
	b := newBots(t, f, aliceAgent())
	b.Joins = joins
	if _, err := b.Client(ctx, "agent-a", "guest"); err != nil {
		t.Fatal(err)
	}
	joins.mu.Lock()
	joins.err = errors.New("the bucket is full")
	joins.mu.Unlock()
	f.mu.Lock()
	f.members["c-guest"] = nil
	f.mu.Unlock()
	if _, err := b.Client(ctx, "agent-a", "guest"); err == nil ||
		!strings.Contains(err.Error(), "removed from ~guest") {
		t.Fatalf("a removal after a failed mark: %v", err)
	}
}

// #460, RT-6.47: Own is the agent's own bot with no channel step - neither
// joined anywhere nor checked - for the DM relay, which opens its DM itself;
// nil without an owner, never the bridge bot.
func TestOwnTakesNoChannelStep(t *testing.T) {
	f := newFake(t)
	ctx := context.Background()
	b := newBots(t, f, aliceAgent())
	c := b.Own(ctx, "agent-a")
	if c == nil {
		t.Fatal("no own bot")
	}
	f.mu.Lock()
	joined := 0
	for _, m := range f.members {
		joined += len(m)
	}
	f.mu.Unlock()
	if joined != 0 {
		t.Fatalf("Own joined the bot somewhere: %d", joined)
	}
	if id, err := c.Me(ctx); err != nil || id != "bot1" {
		t.Fatalf("the own bot is %q %v", id, err)
	}
	if newBotsOf(t, f, aliceAgent(), owners{}).Own(ctx, "agent-a") != nil {
		t.Fatal("an own bot without an owner")
	}
}

// fakeAliases is the Aliases seam of the tests (#413): a map, nil-safe.
type fakeAliases map[string]string

func (f fakeAliases) Alias(agent string) string       { return f[agent] }
func (f fakeAliases) NewestAlias(agent string) string { return f[agent] }
func (f fakeAliases) Known(agent string) bool         { _, ok := f[agent]; return ok }

// RT-6.44 step 2, #413 (ADR-018, the owner's decision 4): a bot the bridge
// makes while the agent's record states a readable name carries that name —
// a bot people and agents recognise at a glance — while the description's
// marker stays keyed to the NATS name (the link test) and the owner is bound
// as before.
func TestANewBotCarriesTheReadableNameOfTheRecord(t *testing.T) {
	f := newFake(t)
	ctx := context.Background()
	b := newBots(t, f, aliceAgent())
	b.Aliases = fakeAliases{"agent-a": "alice-shop-a1b2"}
	s := b.Bot(ctx, "agent-a", "home")
	if s == nil {
		t.Fatal("no bot")
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	bot := f.bots["bot1"]
	if bot["username"] != "bb-alice-shop-a1b2" {
		t.Fatalf("username %v, want the readable form", bot["username"])
	}
	if d, _ := bot["description"].(string); d != Marker+"agent-a" {
		t.Fatalf("description %q, want the marker of the NATS name", d)
	}
	if bot["owner_id"] != "alice" {
		t.Fatalf("owner %v", bot["owner_id"])
	}
}

// The owner's decision 4: today's hash-named bots stay, never renamed and
// never re-enabled once the record names a readable name — a NEW bot is made
// under the readable form, and the hash bot is left to the sweep's keep.
func TestAHashBotIsNotRenamedWhenTheRecordNamesAReadableName(t *testing.T) {
	f := newFake(t)
	ctx := context.Background()
	b := newBots(t, f, aliceAgent())
	if b.Bot(ctx, "agent-a", "home") == nil { // the hash bot, made as before
		t.Fatal("no hash bot")
	}
	f.mu.Lock()
	hash := f.bots["bot1"]["username"]
	f.mu.Unlock()
	if hash != "bb-agent-a" {
		t.Fatalf("the first bot is %q, want the hash form", hash)
	}
	// the record names a readable name now (the agent reconnected)
	b2 := newBots(t, f, aliceAgent())
	b2.Aliases = fakeAliases{"agent-a": "alice-shop-a1b2"}
	if b2.Bot(ctx, "agent-a", "home") == nil {
		t.Fatal("no bot under the readable name")
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	var alias map[string]any
	for _, bot := range f.bots {
		if bot["username"] == "bb-alice-shop-a1b2" {
			alias = bot
		}
	}
	if f.bots["bot1"]["username"] != "bb-agent-a" {
		t.Fatalf("the hash bot was renamed: %v", f.bots["bot1"]["username"])
	}
	if alias == nil {
		t.Fatalf("no new bot under the readable form: %v", f.bots)
	}
	if d, _ := alias["description"].(string); d != Marker+"agent-a" {
		t.Fatalf("the readable bot's description %q, want the marker of the NATS name", d)
	}
}

// A record without a readable name (an older login service, or nothing fit)
// keeps the hash form: the bots carry the NATS names, as before #413.
func TestWithoutAReadableNameTheBotCarriesTheNATSName(t *testing.T) {
	f := newFake(t)
	ctx := context.Background()
	b := newBots(t, f, aliceAgent())
	b.Aliases = fakeAliases{"agent-a": ""} // stated none
	if b.Bot(ctx, "agent-a", "home") == nil {
		t.Fatal("no bot")
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if bot := f.bots["bot1"]; bot["username"] != "bb-agent-a" {
		t.Fatalf("username %v, want the NATS name", bot["username"])
	}
}

// fcae45's read of #524, 3 (the correction): until the agent's attestation is
// known — the stored records read and this agent observed — no NEW bot is
// made; the bridge bot posts, as for an agent without an owner record, and
// the next message tries again. An existing bot of either form is used as it
// is; once the record is known, the bot is made under the name it states (or
// the NATS name when it states none).
func TestNoNewBotUntilTheRecordIsKnown(t *testing.T) {
	f := newFake(t)
	ctx := context.Background()
	b := newBots(t, f, aliceAgent())
	// not known yet: no bot is made, no create is even asked for
	b.Aliases = fakeAliases{}
	if s := b.Bot(ctx, "agent-a", "home"); s != nil {
		t.Fatal("a bot was set up before the record was known")
	}
	f.mu.Lock()
	tried := f.tried
	f.mu.Unlock()
	if tried != 0 {
		t.Fatalf("create asked for %d times before the record was known", tried)
	}
	// known now, with a readable name: the bot is made under it
	b.Aliases = fakeAliases{"agent-a": "alice-shop-a1b2"}
	if s := b.Bot(ctx, "agent-a", "home"); s == nil {
		t.Fatal("no bot once the record was known")
	}
	f.mu.Lock()
	var bot map[string]any
	for _, bb := range f.bots {
		if bb["username"] == "bb-alice-shop-a1b2" {
			bot = bb
		}
	}
	f.mu.Unlock()
	if bot == nil {
		t.Fatal("the bot was not made under the readable name")
	}
}

// fcae45's read of #524, 2: a reaction of an agent whose bot is under the
// readable name is removed after a restart too — ours looks under both forms.
func TestOursFindsTheReadableBotAfterARestart(t *testing.T) {
	f := newFake(t)
	ctx := context.Background()
	b := newBots(t, f, aliceAgent())
	b.Aliases = fakeAliases{"agent-a": "alice-shop-a1b2", "agent-b": "bob-shop-cd34"}
	if b.Bot(ctx, "agent-a", "home") == nil { // made under the readable name
		t.Fatal("no bot")
	}
	f.mu.Lock()
	id := "bot0"
	for i, bb := range f.bots {
		if bb["username"] == "bb-alice-shop-a1b2" {
			id = i
		}
	}
	f.mu.Unlock()
	// a restarted bridge, no cached entry: ours finds the readable bot
	b2 := newBots(t, f, aliceAgent())
	b2.Aliases = b.Aliases
	a, err := b2.ours(ctx, "agent-a")
	if err != nil || a == nil {
		t.Fatalf("ours did not find the readable bot: %v %v", a, err)
	}
	if a.ID != id {
		t.Fatalf("ours found %v, want the readable bot %s", a.ID, id)
	}
}

// #524's crown read, 5 (the fallback): botName falls back to the NATS name
// when the readable form would not be a username the prefix fits — pinned by
// a prefix so long the readable name exceeds Mattermost's form.
func TestBotNameFallsBackWhenTheReadableFormDoesNotFit(t *testing.T) {
	f := newFake(t)
	b := newBots(t, f, aliceAgent())
	b.Prefix = "an-extremely-long-bridge-bot-prefix-that-nobody-sets-"
	b.Aliases = fakeAliases{"agent-a": "alice-ai-agent-bus-shop-project-q7xk-abcd"}
	// 46 + 46 characters: over Mattermost's 64, so the NATS name stands in
	if got := b.botName("agent-a"); got != "an-extremely-long-bridge-bot-prefix-that-nobody-sets-agent-a" {
		t.Fatalf("botName %q, want the NATS-name fallback", got)
	}
	// and the record's name when it fits (the 64-character cap)
	b.Prefix = "bb-"
	if got := b.botName("agent-a"); got != "bb-alice-ai-agent-bus-shop-project-q7xk-abcd" {
		t.Fatalf("botName %q, want the readable form", got)
	}
}

// #524's delta read, 3: a foreign account under the readable form does not
// stop ours — the hash form is tried beside it before the error.
func TestOursTriesTheHashFormWhenTheReadableOneIsForeign(t *testing.T) {
	f := newFake(t)
	ctx := context.Background()
	b := newBots(t, f, aliceAgent())
	if b.Bot(ctx, "agent-a", "home") == nil { // the hash bot, made before any alias
		t.Fatal("no hash bot")
	}
	// the record names a readable form now; a stranger's account holds its username
	f.addBot("fx", "bb-alice-shop-a1b2", "someone else's bot")
	b.Aliases = fakeAliases{"agent-a": "alice-shop-a1b2"}
	a, err := b.ours(ctx, "agent-a")
	if err != nil || a == nil {
		t.Fatalf("ours did not find the hash bot past the foreign readable one: %v %v", a, err)
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.bots[a.ID]["username"] != "bb-agent-a" {
		t.Fatalf("ours found %v, want the hash bot", f.bots[a.ID]["username"])
	}
}

// pendingOwners is an Owners whose bindings may still come (#856).
type pendingOwners struct {
	owners
	pending map[string]bool
}

func (p pendingOwners) Pending(anchor string) bool { return p.pending[anchor] }

// #856: while the binding of the agent's owner is pending, Client answers the
// coded transient refusal (the MCP server asks again); once the anchor is
// known unbound, a final refusal that says "binding".
func TestAPendingOwnerIsAskedAgainAndAnUnboundOneIsFinal(t *testing.T) {
	f := newFake(t)
	p := pendingOwners{owners: owners{}, pending: map[string]bool{"alice.x": true}}
	b := newBotsOf(t, f, aliceAgent(), p)
	_, err := b.Client(context.Background(), "agent-a", "home")
	var pend *OwnerPending
	if !errors.As(err, &pend) || pend.Code() != PendingCode {
		t.Fatalf("pending owner: %v", err)
	}
	p.pending["alice.x"] = false
	_, err = b.Client(context.Background(), "agent-a", "home")
	if err == nil || errors.As(err, &pend) || !strings.Contains(err.Error(), "binding") {
		t.Fatalf("unbound owner: %v", err)
	}
}
