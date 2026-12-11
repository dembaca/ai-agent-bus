package admin

// The tests of a person's own homes (RT-6.50, ADR-023).

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/golang-jwt/jwt/v5"

	"github.com/dembaca/choirbus/services/auth/internal/directory"
	"github.com/dembaca/choirbus/services/auth/internal/testrealm"
	"github.com/dembaca/choirbus/services/auth/internal/token"
)

const consoleClient = "bus-console"

type homesEnv struct {
	*env
	now  *time.Time
	chat *testrealm.Chat
}

// fakeRealm is Persons: gone says who the realm no longer knows.
type fakeRealm struct {
	gone    map[string]bool
	selfErr error
	err     map[string]error
}

func (f *fakeRealm) Self(context.Context) error { return f.selfErr }
func (f *fakeRealm) Exists(_ context.Context, sub string) (bool, error) {
	if e := f.err[sub]; e != nil {
		return false, e
	}
	return !f.gone[sub], nil
}

// setupHomes is setup with the console's client accepted on the person
// routes, as the app wires it, and a clock the test moves.
func setupHomes(t *testing.T, cfg Config) *homesEnv {
	t.Helper()
	chat := testrealm.NewChat("alice", "bob", "carol", "dave", "mal")
	realm := testrealm.New(t)
	pc := realm.Config()
	pc.ClientID, pc.OtherClients = consoleClient, []string{testrealm.Client}
	ctx2, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	pv, err := token.New(ctx2, pc, chat)
	if err != nil {
		t.Fatal(err)
	}
	now := time.Now()
	e := &homesEnv{now: &now, chat: chat}
	cfg.AdminGroup, cfg.Burst = testrealm.Group, 1000
	cfg.Person, cfg.PersonClient = pv, consoleClient
	cfg.Now = func() time.Time { return *e.now }
	if cfg.HomesPerPerson == 0 && cfg.HomesRetiredTerm == 0 {
		cfg.HomesPerPerson, cfg.HomesRetiredTerm = 2, 24*time.Hour
	}
	store := newStore(t)
	if err := store.MarkImported(ctx(t), now); err != nil { // homes come after the import
		t.Fatal(err)
	}
	h, err := New(cfg, realm.Verifier(chat), store, &fakeMM{})
	if err != nil {
		t.Fatal(err)
	}
	srv := httptest.NewServer(h)
	t.Cleanup(srv.Close)
	other := func(c jwt.MapClaims) { c["groups"] = []string{"other"} }
	e.env = &env{realm: realm, store: store, srv: srv, admin: realm.Token("alice", nil),
		bob: realm.Token("bob", other), carol: realm.Token("carol", other)}
	for _, n := range []string{"alice", "bob", "carol", "dave"} {
		person(t, e.env, "sub-"+n, n)
	}
	return e
}

// console is a token of the console's client; admin keeps the admin group.
func (e *homesEnv) console(owner string, admin bool) string {
	return e.realm.Token(owner, func(c jwt.MapClaims) {
		c["azp"], c["aud"] = consoleClient, []string{consoleClient, "account"}
		c["realm_access"] = map[string]any{"roles": []string{"offline_access", "default-roles-bus"}}
		if !admin {
			c["groups"] = []string{"other"}
		}
	})
}

func (e *homesEnv) send(t *testing.T, method, path, tok, body string, code int) string {
	t.Helper()
	got, out, _ := e.do(t, method, path, tok, body)
	want(t, method+" "+path, got, code, out)
	return out
}

func (e *homesEnv) home(t *testing.T, name string) directory.Channel {
	t.Helper()
	c, _, ok, err := e.store.Channel(ctx(t), name)
	if err != nil || !ok {
		t.Fatalf("home %s: %v %v", name, ok, err)
	}
	return c
}

func (e *homesEnv) create(t *testing.T, tok, name string) {
	t.Helper()
	e.send(t, "POST", "/v1/homes", tok, `{"name":"`+name+`"}`, 201)
}

func TestHomeCreateRecord(t *testing.T) {
	e := setupHomes(t, Config{HomesPerPerson: 3, HomesRetiredTerm: time.Hour, HomesPlanB: []int{3, 1}, HomesBridges: []string{"mattermost"}})
	code, body, hdr := e.do(t, "POST", "/v1/homes", e.carol, `{"name":"mine","bridges":["mattermost"]}`)
	want(t, "create", code, 201, body)
	if hdr.Get("ETag") == "" {
		t.Fatal("no ETag")
	}
	c := e.home(t, "mine")
	if c.Owner != "sub-carol" || len(c.Members) != 1 || c.Members[0] != "sub-carol" || c.Public ||
		len(c.PlanB) != 2 || c.PlanB[0] != 1 || c.Bindings["mattermost"] != "mine" || len(c.ChatIDs) != 0 {
		t.Fatalf("record %+v", c)
	}
	// The owner is the token's, never the body's.
	e.send(t, "POST", "/v1/homes", e.carol, `{"name":"x","owner":"sub-bob"}`, 400)
	e.send(t, "POST", "/v1/homes", e.carol, `{"name":"Bad Name"}`, 400)
	e.send(t, "POST", "/v1/homes", e.carol, `{"name":"y","bridges":["slack"]}`, 400)
	e.send(t, "POST", "/v1/homes", e.carol, `{"name":"y","bridges":["mattermost","mattermost"]}`, 400)
}

func TestHomeNameTakenAlsoWhenRetired(t *testing.T) {
	e := setupHomes(t, Config{})
	e.create(t, e.carol, "mine")
	e.send(t, "POST", "/v1/homes", e.bob, `{"name":"mine"}`, 409)
	e.send(t, "POST", "/v1/homes/mine/retire", e.carol, "", 200)
	e.send(t, "POST", "/v1/homes", e.bob, `{"name":"mine"}`, 409)
	// An older record of the directory holds the name too.
	seed(t, e.env, directory.Channel{Name: "old", Owner: "sub-dave"})
	e.send(t, "POST", "/v1/homes", e.bob, `{"name":"old"}`, 409)
}

func TestHomeLimitCountsRetiredWithinTheTermOnly(t *testing.T) {
	e := setupHomes(t, Config{}) // two homes, a term of 24 hours
	e.create(t, e.carol, "a")
	e.create(t, e.carol, "b")
	e.send(t, "POST", "/v1/homes", e.carol, `{"name":"c"}`, 403)
	e.send(t, "POST", "/v1/homes/a/retire", e.carol, "", 200)
	e.send(t, "POST", "/v1/homes", e.carol, `{"name":"c"}`, 403) // retired, still within the term
	*e.now = e.now.Add(25 * time.Hour)
	e.send(t, "POST", "/v1/homes", e.carol, `{"name":"c"}`, 201)
}

func TestHomeLimitHoldsForConcurrentCreates(t *testing.T) {
	e := setupHomes(t, Config{HomesPerPerson: 1, HomesRetiredTerm: time.Hour})
	var wg sync.WaitGroup
	codes := make(chan int, 6)
	for _, n := range []string{"a", "b", "c", "d", "e", "f"} {
		wg.Add(1)
		go func() {
			defer wg.Done()
			code, _, _ := e.do(t, "POST", "/v1/homes", e.carol, `{"name":"`+n+`"}`)
			codes <- code
		}()
	}
	wg.Wait()
	close(codes)
	made := 0
	for c := range codes {
		if c == 201 {
			made++
		}
	}
	if made != 1 {
		t.Fatalf("%d homes created, want 1", made)
	}
}

func TestHomesOffSetting(t *testing.T) {
	e := setupHomes(t, Config{HomesPerPerson: 0, HomesRetiredTerm: time.Hour})
	out := e.send(t, "POST", "/v1/homes", e.carol, `{"name":"a"}`, 403)
	if !strings.Contains(out, "creating homes is off") {
		t.Fatal(out)
	}
	var list struct{ Limit, Held int }
	if err := json.Unmarshal([]byte(e.send(t, "GET", "/v1/homes", e.carol, "", 200)), &list); err != nil || list.Limit != 0 || list.Held != 0 {
		t.Fatalf("list %+v %v", list, err)
	}
}

// A home's purpose (#771): given at the create, trimmed, changed and cleared
// by the owner only, kept over a halt and over an administrator's PUT, refused
// when longer than 200 characters or with a control character.
func TestHomePurpose(t *testing.T) {
	e := setupHomes(t, Config{})
	e.send(t, "POST", "/v1/homes", e.carol, `{"name":"mine","purpose":"  research on the chat  "}`, 201)
	if p := e.home(t, "mine").Purpose; p != "research on the chat" {
		t.Fatalf("purpose %q", p)
	}
	e.send(t, "POST", "/v1/homes", e.carol, `{"name":"two","purpose":"a\nb"}`, 400)
	e.send(t, "POST", "/v1/homes", e.carol, `{"name":"two","purpose":"`+strings.Repeat("x", 201)+`"}`, 400)
	e.send(t, "PUT", "/v1/homes/mine/purpose", e.bob, `{"purpose":"mine now"}`, 404) // private: bob sees no such home
	e.send(t, "PUT", "/v1/homes/mine/purpose", e.carol, `{}`, 400)
	e.send(t, "PUT", "/v1/homes/mine/purpose", e.carol, `{"purpose":"x","other":1}`, 400)
	e.send(t, "PUT", "/v1/homes/mine/purpose", e.carol, `{"purpose":"tab\there"}`, 400)
	e.send(t, "POST", "/v1/homes/mine/halt", e.carol, `{}`, 200)
	e.send(t, "PUT", "/v1/homes/mine/purpose", e.carol, `{"purpose":"the lab's notes"}`, 200)
	if p := e.home(t, "mine").Purpose; p != "the lab's notes" {
		t.Fatalf("purpose %q", p)
	}
	e.send(t, "PUT", "/v1/homes/mine/purpose", e.console("carol", false), `{"purpose":"from the console"}`, 200)
	var list struct{ Owned []directory.Channel }
	if err := json.Unmarshal([]byte(e.send(t, "GET", "/v1/homes", e.carol, "", 200)), &list); err != nil || len(list.Owned) != 1 || list.Owned[0].Purpose != "from the console" {
		t.Fatalf("list %+v %v", list, err)
	}
	_, _, hd := e.do(t, "GET", "/v1/directory/channels/mine", e.admin, "")
	code, out, _ := e.do(t, "PUT", "/v1/directory/channels/mine", e.admin, `{"owner":"sub-carol","public":true}`, "If-Match", hd.Get("ETag"))
	want(t, "an administrator's PUT", code, 200, out)
	if p := e.home(t, "mine").Purpose; p != "from the console" {
		t.Fatalf("an administrator's PUT dropped the purpose: %q", p)
	}
	e.send(t, "PUT", "/v1/homes/mine/purpose", e.bob, `{"purpose":"mine now"}`, 403) // public now: seen, not owned
	e.send(t, "PUT", "/v1/homes/mine/purpose", e.carol, `{"purpose":""}`, 200)
	if p := e.home(t, "mine").Purpose; p != "" {
		t.Fatalf("not cleared: %q", p)
	}
	e.send(t, "POST", "/v1/homes/mine/retire", e.carol, "", 200)
	e.send(t, "PUT", "/v1/homes/mine/purpose", e.carol, `{"purpose":"late"}`, 409)
}

// The list says the limit and what counts against it (#771): a retired home
// within the term counts, an offer to the caller does not.
func TestHomeListSaysTheLimit(t *testing.T) {
	e := setupHomes(t, Config{HomesPerPerson: 3, HomesRetiredTerm: time.Hour})
	e.create(t, e.carol, "one")
	e.create(t, e.carol, "two")
	e.send(t, "POST", "/v1/homes/two/retire", e.carol, "", 200)
	e.create(t, e.bob, "bobs")
	e.send(t, "POST", "/v1/homes/bobs/handover", e.bob, `{"to":"carol"}`, 200)
	var list struct {
		Limit, Held int
		Offered     []directory.Channel
	}
	if err := json.Unmarshal([]byte(e.send(t, "GET", "/v1/homes", e.carol, "", 200)), &list); err != nil {
		t.Fatal(err)
	}
	if list.Limit != 3 || list.Held != 2 || len(list.Offered) != 1 {
		t.Fatalf("list %+v", list)
	}
}

func TestHomeHaltAndLift(t *testing.T) {
	e := setupHomes(t, Config{})
	e.create(t, e.carol, "mine")
	e.send(t, "DELETE", "/v1/homes/mine/halt", e.carol, "", 409)
	e.send(t, "POST", "/v1/homes/mine/halt", e.carol, `{"why":"quiet"}`, 200)
	if h := e.home(t, "mine").Halt; h == nil || h.Admin || h.By != "sub-carol" || h.Why != "quiet" {
		t.Fatalf("halt %+v", h)
	}
	e.send(t, "POST", "/v1/homes/mine/halt", e.carol, "", 409)
	e.send(t, "POST", "/v1/homes/mine/halt", e.carol, `{"why":"`+strings.Repeat("x", 201)+`"}`, 400)
	e.send(t, "DELETE", "/v1/homes/mine/halt", e.carol, "", 200)
	if e.home(t, "mine").Halt != nil {
		t.Fatal("still halted")
	}
}

func TestHomeAdministratorsHaltIsLiftedOnlyByAnAdministrator(t *testing.T) {
	e := setupHomes(t, Config{})
	e.create(t, e.carol, "mine")
	e.send(t, "POST", "/v1/homes/mine/halt", e.carol, `{}`, 200)
	e.send(t, "POST", "/v1/admin/homes/mine/halt", e.admin, `{"why":"abuse"}`, 200) // replaces the owner's
	if h := e.home(t, "mine").Halt; h == nil || !h.Admin || h.By != "sub-alice" {
		t.Fatalf("halt %+v", h)
	}
	e.send(t, "DELETE", "/v1/homes/mine/halt", e.carol, "", 403)
	e.send(t, "DELETE", "/v1/admin/homes/mine/halt", e.carol, "", 403)
	e.send(t, "DELETE", "/v1/admin/homes/mine/halt", e.admin, "", 200)
	e.send(t, "DELETE", "/v1/admin/homes/mine/halt", e.admin, "", 409)
	e.send(t, "DELETE", "/v1/admin/homes/none/halt", e.admin, "", 404)
	// Retired by an administrator.
	e.send(t, "POST", "/v1/admin/homes/mine/retire", e.admin, "", 200)
	if r := e.home(t, "mine").Retired; r == nil || !r.Admin {
		t.Fatalf("retired %+v", r)
	}
}

func TestHomeRetiredBlocksWrites(t *testing.T) {
	e := setupHomes(t, Config{HomesPerPerson: 2, HomesRetiredTerm: time.Hour, HomesBridges: []string{"mattermost"}})
	e.create(t, e.carol, "mine")
	e.send(t, "POST", "/v1/homes/mine/handover", e.carol, `{"to":"bob"}`, 200)
	e.send(t, "POST", "/v1/homes/mine/retire", e.carol, "", 200)
	c := e.home(t, "mine")
	if c.Retired == nil || c.Retired.Admin || c.Offer != nil || c.Owner != "sub-carol" || len(c.Members) != 1 {
		t.Fatalf("record %+v", c)
	}
	for _, r := range [][3]string{
		{"PUT", "/bridges", `{"bridges":[]}`}, {"POST", "/halt", `{}`}, {"DELETE", "/halt", ""},
		{"POST", "/retire", ""}, {"POST", "/handover", `{"to":"bob"}`}, {"DELETE", "/handover", ""},
	} {
		out := e.send(t, r[0], "/v1/homes/mine"+r[1], e.carol, r[2], 409)
		if !strings.Contains(out, "retired") {
			t.Fatalf("%v: %s", r, out)
		}
	}
	e.send(t, "PATCH", "/v1/directory/channels/mine/members", e.carol, `{"add":["sub-bob"]}`, 409) // refused before any If-Match
}

func TestHomeHandoverAccept(t *testing.T) {
	e := setupHomes(t, Config{})
	e.create(t, e.carol, "mine")
	e.send(t, "POST", "/v1/homes/mine/handover", e.carol, `{"to":"carol"}`, 400)
	e.send(t, "POST", "/v1/homes/mine/handover", e.carol, `{"to":"nobody"}`, 404)
	e.send(t, "POST", "/v1/homes/mine/handover", e.carol, `{"to":"bob"}`, 200)
	e.send(t, "POST", "/v1/homes/mine/handover", e.carol, `{"to":"dave"}`, 200) // replaces
	if o := e.home(t, "mine").Offer; o == nil || o.To != "sub-dave" || o.By != "sub-carol" {
		t.Fatalf("offer %+v", o)
	}
	var list struct{ Owned, Offered []directory.Channel }
	if err := json.Unmarshal([]byte(e.send(t, "GET", "/v1/homes", e.carol, "", 200)), &list); err != nil || len(list.Owned) != 1 || len(list.Offered) != 0 {
		t.Fatalf("carol's list %+v %v", list, err)
	}
	dave := e.realm.Token("dave", func(c jwt.MapClaims) { c["groups"] = []string{"other"} })
	if err := json.Unmarshal([]byte(e.send(t, "GET", "/v1/homes", dave, "", 200)), &list); err != nil || len(list.Offered) != 1 {
		t.Fatalf("dave's list %+v %v", list, err)
	}
	e.send(t, "GET", "/v1/directory/channels/mine", dave, "", 200) // the receiver sees the record
	e.send(t, "POST", "/v1/homes/mine/accept", e.bob, "", 404)
	e.send(t, "POST", "/v1/homes/mine/accept", e.carol, "", 403)
	e.send(t, "POST", "/v1/homes/mine/accept", dave, "", 200)
	c := e.home(t, "mine")
	if c.Owner != "sub-dave" || c.Offer != nil || len(c.Members) != 2 {
		t.Fatalf("record %+v", c)
	}
	e.send(t, "POST", "/v1/homes/mine/halt", e.carol, "", 403) // carol is no owner now
}

func TestHomeAcceptOverTheLimit(t *testing.T) {
	e := setupHomes(t, Config{HomesPerPerson: 1, HomesRetiredTerm: time.Hour})
	e.create(t, e.carol, "mine")
	e.create(t, e.bob, "his")
	e.send(t, "POST", "/v1/homes/mine/handover", e.carol, `{"to":"bob"}`, 200)
	e.send(t, "POST", "/v1/homes/mine/accept", e.bob, "", 403)
	e.send(t, "DELETE", "/v1/homes/mine/offer", e.bob, "", 200) // decline
	if e.home(t, "mine").Offer != nil {
		t.Fatal("offer kept")
	}
	e.send(t, "DELETE", "/v1/homes/mine/offer", e.bob, "", 404) // sees nothing now
}

func TestHomeWithdrawHandover(t *testing.T) {
	e := setupHomes(t, Config{})
	e.create(t, e.carol, "mine")
	e.send(t, "DELETE", "/v1/homes/mine/handover", e.carol, "", 409)
	e.send(t, "POST", "/v1/homes/mine/handover", e.carol, `{"to":"bob"}`, 200)
	e.send(t, "DELETE", "/v1/homes/mine/handover", e.carol, "", 200)
}

func TestHomeBridgesKeepWhatAnAdministratorBound(t *testing.T) {
	e := setupHomes(t, Config{HomesPerPerson: 3, HomesRetiredTerm: time.Hour, HomesBridges: []string{"mattermost"}})
	e.create(t, e.carol, "mine")
	c := e.home(t, "mine")
	c.Bindings = map[string]string{"mattermost": "chat-name", "other": "x"}
	c.ChatIDs = map[string]string{"mattermost": strings.Repeat("a", 26)}
	if _, err := e.store.PutChannel(ctx(t), c, mustRev(t, e, "mine")); err != nil {
		t.Fatal(err)
	}
	e.send(t, "PUT", "/v1/homes/mine/bridges", e.carol, `{"bridges":["mattermost"]}`, 200)
	if c := e.home(t, "mine"); c.Bindings["mattermost"] != "chat-name" || c.Bindings["other"] != "x" || len(c.ChatIDs) != 1 {
		t.Fatalf("kept %+v", c)
	}
	e.send(t, "PUT", "/v1/homes/mine/bridges", e.carol, `{"bridges":[]}`, 200)
	if c := e.home(t, "mine"); len(c.Bindings) != 1 || c.Bindings["other"] != "x" || len(c.ChatIDs) != 0 {
		t.Fatalf("dropped %+v", c)
	}
	e.send(t, "PUT", "/v1/homes/mine/bridges", e.carol, `{"bridges":["other"]}`, 400)
}

func mustRev(t *testing.T, e *homesEnv, name string) uint64 {
	t.Helper()
	_, rev, _, err := e.store.Channel(ctx(t), name)
	if err != nil {
		t.Fatal(err)
	}
	return rev
}

func TestHomeOwnerRoutesRefuseOthers(t *testing.T) {
	e := setupHomes(t, Config{})
	e.create(t, e.carol, "mine")
	c := e.home(t, "mine")
	c.Members = append(c.Members, "sub-bob")
	if _, err := e.store.PutChannel(ctx(t), c, mustRev(t, e, "mine")); err != nil {
		t.Fatal(err)
	}
	for _, r := range [][3]string{
		{"PUT", "/bridges", `{"bridges":[]}`}, {"POST", "/halt", `{}`}, {"DELETE", "/halt", ""},
		{"POST", "/retire", ""}, {"POST", "/handover", `{"to":"dave"}`}, {"DELETE", "/handover", ""},
		{"POST", "/accept", ""}, {"DELETE", "/offer", ""},
	} {
		e.send(t, r[0], "/v1/homes/mine"+r[1], e.bob, r[2], 403)                                                                            // a member sees it, owns it not
		e.send(t, r[0], "/v1/homes/mine"+r[1], e.realm.Token("dave", func(c jwt.MapClaims) { c["groups"] = []string{"other"} }), r[2], 404) // sees nothing
	}
}

func TestHomeConsoleTokenOnPersonRoutesOnly(t *testing.T) {
	e := setupHomes(t, Config{})
	e.send(t, "POST", "/v1/homes", e.console("carol", false), `{"name":"mine"}`, 201)
	e.send(t, "GET", "/v1/homes", e.console("carol", false), "", 200)
	e.send(t, "GET", "/v1/directory/channels", e.console("carol", false), "", 200)
	e.send(t, "GET", "/v1/directory/channels/mine", e.console("carol", false), "", 200)
	adm := e.console("alice", true)
	for _, r := range [][2]string{
		{"PUT", "/v1/directory/channels/x"}, {"POST", "/v1/directory/import"}, {"POST", "/v1/stats/import"},
		{"GET", "/v1/directory/pending"}, {"POST", "/v1/directory/pending/x/confirm"}, {"DELETE", "/v1/directory/pending/x"},
		{"GET", "/v1/directory/accounts/mattermost/x"}, {"PUT", "/v1/directory/accounts/mattermost/x"},
		{"DELETE", "/v1/directory/accounts/mattermost/x"}, {"POST", "/v1/admin/homes/mine/halt"},
		{"DELETE", "/v1/admin/homes/mine/halt"}, {"POST", "/v1/admin/homes/mine/retire"},
		{"GET", "/v1/admin/homes/orphaned"}, {"POST", "/v1/admin/homes/mine/offer"},
	} {
		out := e.send(t, r[0], r[1], adm, "{}", 403)
		if !strings.Contains(out, "this route takes the bus client's token") {
			t.Fatalf("%v: %s", r, out)
		}
	}
}

func TestHomeConsoleTokenWithAdminGroupSeesNoPrivateChannels(t *testing.T) {
	e := setupHomes(t, Config{})
	e.create(t, e.carol, "mine")
	adm := e.console("alice", true)
	e.send(t, "GET", "/v1/directory/channels/mine", adm, "", 404)
	if out := e.send(t, "GET", "/v1/directory/channels", adm, "", 200); strings.Contains(out, "mine") {
		t.Fatal(out)
	}
	e.send(t, "GET", "/v1/directory/channels/mine", e.admin, "", 200) // the bus client's token does
}

func TestPutChannelRefusesAnOwnerChange(t *testing.T) {
	e := setupHomes(t, Config{})
	e.create(t, e.carol, "mine")
	_, _, h := e.do(t, "GET", "/v1/directory/channels/mine", e.admin, "")
	code, out, _ := e.do(t, "PUT", "/v1/directory/channels/mine", e.admin, `{"owner":"sub-bob"}`, "If-Match", h.Get("ETag"))
	want(t, "owner change", code, 409, out)
	if !strings.Contains(out, "handover or the orphan offer") {
		t.Fatal(out)
	}
	code, out, _ = e.do(t, "PUT", "/v1/directory/channels/mine", e.admin, `{"owner":"sub-carol","public":true}`, "If-Match", h.Get("ETag"))
	want(t, "same owner", code, 200, out)
	if c := e.home(t, "mine"); c.Halt != nil || !c.Public {
		t.Fatalf("%+v", c)
	}
}

func TestOrphanRoutesNeedARealm(t *testing.T) {
	e := setupHomes(t, Config{})
	e.send(t, "GET", "/v1/admin/homes/orphaned", e.admin, "", 501)
	e.create(t, e.carol, "mine")
	out := e.send(t, "POST", "/v1/admin/homes/mine/offer", e.admin, `{"to":"bob"}`, 501)
	if !strings.Contains(out, "the orphan check needs a Keycloak read right (not configured)") {
		t.Fatal(out)
	}
}

// A home without an owner (the import leaves some, and a declined offer
// leaves one) is offered without the realm's read right: only a home whose
// owner might still exist needs the orphan check.
func TestAnOwnerlessHomeIsOfferedWithoutARealm(t *testing.T) {
	e := setupHomes(t, Config{})
	if _, err := e.store.PutChannel(ctx(t), directory.Channel{Name: "imported", Members: []string{"sub-bob"}}, 0); err != nil {
		t.Fatal(err)
	}
	e.send(t, "POST", "/v1/admin/homes/imported/offer", e.admin, `{"to":"dave"}`, 200)
	if o := e.home(t, "imported").Offer; o == nil || o.To != "sub-dave" {
		t.Fatalf("offer %+v", o)
	}
}

// Before the import membership is Mattermost's: no home is made in the
// directory, by a person or by an administrator's offer.
func TestNoHomeBeforeTheImport(t *testing.T) {
	e := setup(t, Config{HomesPerPerson: 3})
	code, body, _ := e.do(t, "POST", "/v1/homes", e.carol, `{"name":"early"}`)
	want(t, "create before the import", code, 409, body)
	code, body, _ = e.do(t, "POST", "/v1/admin/homes/early/offer", e.admin, `{"to":"carol"}`)
	want(t, "offer before the import", code, 409, body)
	if _, _, ok, _ := e.store.Channel(ctx(t), "early"); ok {
		t.Fatal("a home was written before the import")
	}
}

// No one becomes a home's owner without their own step (ADR-023 point 5): an
// administrator's create names no other owner; their own name or none is fine.
func TestAnAdministratorCreatesNoHomeForAnotherPerson(t *testing.T) {
	e := setupHomes(t, Config{})
	code, body, _ := e.do(t, "PUT", "/v1/directory/channels/theirs", e.admin, `{"owner":"sub-carol"}`, "If-None-Match", "*")
	want(t, "create for another", code, 409, body)
	code, body, _ = e.do(t, "PUT", "/v1/directory/channels/nobodys", e.admin, `{}`, "If-None-Match", "*")
	want(t, "create without owner", code, 201, body)
	code, body, _ = e.do(t, "PUT", "/v1/directory/channels/alices", e.admin, `{"owner":"sub-alice"}`, "If-None-Match", "*")
	want(t, "create for oneself", code, 201, body)
}

func TestOrphanOffer(t *testing.T) {
	realm := &fakeRealm{gone: map[string]bool{"sub-carol": true}, err: map[string]error{}}
	e := setupHomes(t, Config{Realm: realm, HomesPlanB: []int{2}})
	e.create(t, e.carol, "mine")
	e.create(t, e.bob, "his")
	var list struct{ Orphaned []directory.Channel }
	if err := json.Unmarshal([]byte(e.send(t, "GET", "/v1/admin/homes/orphaned", e.admin, "", 200)), &list); err != nil || len(list.Orphaned) != 1 || list.Orphaned[0].Name != "mine" {
		t.Fatalf("orphaned %+v %v", list, err)
	}
	e.send(t, "POST", "/v1/admin/homes/his/offer", e.admin, `{"to":"dave"}`, 409) // its owner exists
	realm.err["sub-carol"] = errors.New("realm down")
	e.send(t, "POST", "/v1/admin/homes/mine/offer", e.admin, `{"to":"dave"}`, 409) // an error is no proof
	realm.err = map[string]error{}
	e.send(t, "POST", "/v1/admin/homes/mine/offer", e.admin, `{"to":"dave"}`, 200)
	if o := e.home(t, "mine").Offer; o == nil || o.To != "sub-dave" || o.By != "sub-alice" {
		t.Fatalf("offer %+v", o)
	}
	realm.selfErr = errors.New("no right")
	e.send(t, "GET", "/v1/admin/homes/orphaned", e.admin, "", 502)
	e.send(t, "POST", "/v1/admin/homes/mine/offer", e.admin, `{"to":"dave"}`, 502)
	realm.selfErr = nil
	// A home that does not exist yet is created with the offer.
	e.send(t, "POST", "/v1/admin/homes/fresh/offer", e.admin, `{"to":"dave"}`, 201)
	c := e.home(t, "fresh")
	if c.Owner != "" || len(c.Members) != 0 || c.Public || len(c.PlanB) != 1 || c.Offer == nil || c.Offer.To != "sub-dave" {
		t.Fatalf("fresh %+v", c)
	}
	dave := e.realm.Token("dave", func(c jwt.MapClaims) { c["groups"] = []string{"other"} })
	e.send(t, "POST", "/v1/homes/fresh/accept", dave, "", 200)
	if c := e.home(t, "fresh"); c.Owner != "sub-dave" {
		t.Fatalf("%+v", c)
	}
}

// ADR-020: a home owner's rights end at the room. Carol owns a home and bob
// is a member of it; no route lets her change bob's channels, accounts,
// trust or plan B.
func TestADR020HomeOwnerCannotChangeAnythingOutsideTheRoom(t *testing.T) {
	e := setupHomes(t, Config{})
	e.create(t, e.carol, "mine")
	c := e.home(t, "mine")
	c.Members = append(c.Members, "sub-bob")
	if _, err := e.store.PutChannel(ctx(t), c, mustRev(t, e, "mine")); err != nil {
		t.Fatal(err)
	}
	if _, err := e.store.PutChannel(ctx(t), directory.Channel{Name: "bobs", Owner: "sub-bob", Members: []string{"sub-bob"}}, 0); err != nil {
		t.Fatal(err)
	}
	for _, tok := range []string{e.carol, e.console("carol", false)} {
		e.send(t, "PUT", "/v1/directory/channels/bobs", tok, `{"owner":"sub-carol"}`, 403)
		e.send(t, "PUT", "/v1/directory/channels/mine", tok, `{"owner":"sub-carol"}`, 403)
		e.send(t, "PUT", "/v1/directory/accounts/mattermost/bob", tok, `{"sub":"sub-carol"}`, 403)
		e.send(t, "DELETE", "/v1/directory/accounts/mattermost/bob", tok, "", 403)
		e.send(t, "POST", "/v1/directory/pending/bob/confirm", tok, "", 403)
		e.send(t, "POST", "/v1/admin/homes/bobs/halt", tok, "{}", 403)
		e.send(t, "POST", "/v1/admin/homes/bobs/retire", tok, "", 403)
		e.send(t, "POST", "/v1/homes/bobs/halt", tok, "{}", 404)
		e.send(t, "PATCH", "/v1/directory/channels/bobs/members", tok, `{"add":["sub-carol"]}`, 404)
	}
	if b := e.home(t, "bobs"); b.Owner != "sub-bob" || len(b.Members) != 1 || b.Halt != nil || b.Retired != nil {
		t.Fatalf("bob's channel changed: %+v", b)
	}
}

// halted puts a halt and an offer on the record, as the store holds them.
func (e *homesEnv) halted(t *testing.T, name, to string) {
	t.Helper()
	c := e.home(t, name)
	c.Halt = &directory.Halt{By: "sub-alice", Admin: true, At: time.Now(), Why: "why"}
	c.Offer = &directory.Offer{To: to, By: "sub-carol", At: time.Now()}
	if _, err := e.store.PutChannel(ctx(t), c, mustRev(t, e, name)); err != nil {
		t.Fatal(err)
	}
}

func (e *homesEnv) wantKept(t *testing.T, step, name string) {
	t.Helper()
	c := e.home(t, name)
	if c.Halt == nil || !c.Halt.Admin || c.Halt.Why != "why" || c.Offer == nil || c.Offer.To != "sub-dave" {
		t.Fatalf("%s lost the halt or the offer: %+v", step, c)
	}
}

func TestHomeHaltAndOfferSurviveOtherWrites(t *testing.T) {
	e := setupHomes(t, Config{})
	e.create(t, e.carol, "mine")
	e.halted(t, "mine", "sub-dave")
	etag := func() string {
		_, _, h := e.do(t, "GET", "/v1/directory/channels/mine", e.admin, "")
		return h.Get("ETag")
	}
	code, out, _ := e.do(t, "PUT", "/v1/directory/channels/mine", e.admin, `{"owner":"sub-carol","public":true}`, "If-Match", etag())
	want(t, "admin PUT", code, 200, out)
	e.wantKept(t, "the admin PUT", "mine")
	code, out, _ = e.do(t, "PATCH", "/v1/directory/channels/mine/members", e.carol, `{"add":["sub-bob"]}`, "If-Match", etag())
	want(t, "members PATCH", code, 200, out)
	e.wantKept(t, "the members PATCH", "mine")
	e.send(t, "PUT", "/v1/homes/mine/bridges", e.carol, `{"bridges":[]}`, 200)
	e.wantKept(t, "the bridges", "mine")
}

func TestHomeAcceptWithMakingSwitchedOff(t *testing.T) {
	e := setupHomes(t, Config{HomesPerPerson: 0, HomesRetiredTerm: time.Hour})
	if _, err := e.store.PutChannel(ctx(t), directory.Channel{Name: "given", Owner: "sub-carol", Members: []string{"sub-carol"},
		Offer: &directory.Offer{To: "sub-bob", By: "sub-carol", At: time.Now()}}, 0); err != nil {
		t.Fatal(err)
	}
	e.send(t, "POST", "/v1/homes/given/accept", e.bob, "", 200)
	if c := e.home(t, "given"); c.Owner != "sub-bob" || c.Offer != nil {
		t.Fatalf("%+v", c)
	}
}

func TestAnAdministratorsOfferOnARetiredHomeIsRefused(t *testing.T) {
	e := setupHomes(t, Config{})
	e.create(t, e.carol, "mine")
	e.send(t, "POST", "/v1/homes/mine/retire", e.carol, "", 200)
	out := e.send(t, "POST", "/v1/admin/homes/mine/offer", e.admin, `{"to":"dave"}`, 409)
	if !strings.Contains(out, "retired") {
		t.Fatal(out)
	}
}

func TestAnAdminPutOnARetiredHomeIsRefused(t *testing.T) {
	e := setupHomes(t, Config{})
	e.create(t, e.carol, "mine")
	e.send(t, "POST", "/v1/homes/mine/retire", e.carol, "", 200)
	_, _, h := e.do(t, "GET", "/v1/directory/channels/mine", e.admin, "")
	code, out, _ := e.do(t, "PUT", "/v1/directory/channels/mine", e.admin, `{"owner":"sub-carol","public":true}`, "If-Match", h.Get("ETag"))
	want(t, "PUT over a retired home", code, 409, out)
	if !strings.Contains(out, "retired") || e.home(t, "mine").Public {
		t.Fatal(out)
	}
}

func TestHandoverToAPendingClaimIsRefused(t *testing.T) {
	e := setupHomes(t, Config{})
	e.create(t, e.carol, "mine")
	if err := e.store.AddPending(ctx(t), "eve", "mine"); err != nil {
		t.Fatal(err)
	}
	e.send(t, "POST", "/v1/homes/mine/handover", e.carol, `{"to":"eve"}`, 409)
	if e.home(t, "mine").Offer != nil {
		t.Fatal("offer written")
	}
}

func TestHomeConsoleTokenPatchesMembersAsOwner(t *testing.T) {
	e := setupHomes(t, Config{})
	tok := e.console("carol", false)
	e.send(t, "POST", "/v1/homes", tok, `{"name":"mine"}`, 201)
	_, _, h := e.do(t, "GET", "/v1/directory/channels/mine", tok, "")
	code, out, _ := e.do(t, "PATCH", "/v1/directory/channels/mine/members", tok, `{"add":["sub-bob"]}`, "If-Match", h.Get("ETag"))
	want(t, "console PATCH", code, 200, out)
	if !slices.Contains(e.home(t, "mine").Members, "sub-bob") {
		t.Fatal("bob not added")
	}
}

func TestDecodeWhyTakesAnEmptyBodyOfUnknownLengthAsNoReason(t *testing.T) {
	h := &handler{cfg: Config{BodyMax: 1 << 10}}
	for _, body := range []string{"", "  \n"} {
		r := httptest.NewRequest("POST", "/", io.NopCloser(strings.NewReader(body)))
		r.ContentLength = -1
		w := httptest.NewRecorder()
		if why, ok := h.decodeWhy(w, r); !ok || why != "" {
			t.Fatalf("%q: %q %v %d", body, why, ok, w.Code)
		}
	}
	r := httptest.NewRequest("POST", "/", io.NopCloser(strings.NewReader(`{"why":"x"}`)))
	r.ContentLength = -1
	if why, ok := h.decodeWhy(httptest.NewRecorder(), r); !ok || why != "x" {
		t.Fatalf("%q %v", why, ok)
	}
	r = httptest.NewRequest("POST", "/", io.NopCloser(strings.NewReader(`{"nope":1}`)))
	r.ContentLength = -1
	w := httptest.NewRecorder()
	if _, ok := h.decodeWhy(w, r); ok || w.Code != http.StatusBadRequest {
		t.Fatalf("%v %d", ok, w.Code)
	}
}

// sweepRecorder is a RoomSweeper that reports each channel it is asked to sweep.
type sweepRecorder struct{ got chan string }

func (s sweepRecorder) SweepChannel(_ context.Context, channel string) error {
	s.got <- channel
	return nil
}

// ADR-023 point 5, RT-6.50 step 8: a written halt or retirement, the owner's
// or an administrator's, has the home's consumers swept once; a lift and a
// refused halt sweep nothing.
func TestHaltAndRetireSweepTheHomesConsumers(t *testing.T) {
	rec := sweepRecorder{got: make(chan string, 8)}
	e := setupHomes(t, Config{HomesPerPerson: 5, Rooms: rec})
	swept := func(what, name string) {
		t.Helper()
		select {
		case got := <-rec.got:
			if got != name {
				t.Fatalf("%s swept %q, want %q", what, got, name)
			}
		case <-time.After(5 * time.Second):
			t.Fatalf("%s swept nothing", what)
		}
	}
	notSwept := func(what string) {
		t.Helper()
		select {
		case got := <-rec.got:
			t.Fatalf("%s swept %q", what, got)
		case <-time.After(300 * time.Millisecond):
		}
	}
	for _, n := range []string{"ownhalt", "adminhalt", "ownretire", "adminretire"} {
		e.create(t, e.carol, n)
	}
	e.send(t, "POST", "/v1/homes/ownhalt/halt", e.carol, `{}`, 200)
	swept("the owner's halt", "ownhalt")
	e.send(t, "POST", "/v1/homes/ownhalt/halt", e.carol, `{}`, 409) // refused
	notSwept("a refused halt")
	e.send(t, "DELETE", "/v1/homes/ownhalt/halt", e.carol, "", 200)
	notSwept("a lift")
	e.send(t, "POST", "/v1/admin/homes/adminhalt/halt", e.admin, `{"why":"x"}`, 200)
	swept("the administrator's halt", "adminhalt")
	e.send(t, "DELETE", "/v1/admin/homes/adminhalt/halt", e.admin, "", 200)
	notSwept("an administrator's lift")
	e.send(t, "POST", "/v1/homes/ownretire/retire", e.carol, "", 200)
	swept("the owner's retirement", "ownretire")
	e.send(t, "POST", "/v1/admin/homes/adminretire/retire", e.admin, "", 200)
	swept("the administrator's retirement", "adminretire")
	notSwept("anything else")
}

// RT-6.50 step 1: a console token's person must be under the bus's own login
// rule (ask n1:ai-agent-bus-dev:12489): known to the directory, the chat name
// held by that `sub`. The console admits any token of its client; these
// routes are where the rule holds.
func TestHomeConsoleTokenOutsideTheLoginRule(t *testing.T) {
	e := setupHomes(t, Config{})
	routes := [][3]string{
		{"GET", "/v1/homes", ""}, {"POST", "/v1/homes", `{"name":"mals"}`},
		{"GET", "/v1/directory/channels", ""}, {"POST", "/v1/homes/x/accept", ""},
	}
	check := func(why string) {
		t.Helper()
		for _, r := range routes {
			out := e.send(t, r[0], r[1], e.console("mal", false), r[2], 403)
			if !strings.Contains(out, "not under the bus's login rule: "+why) {
				t.Fatalf("%v: %s", r, out)
			}
		}
	}
	// a chat account the directory has never seen log in
	check("the directory does not know you yet")
	// the other routes that take a console token hold the same rule
	routes = append(routes, [3]string{"GET", "/v1/directory/channels/mine", ""},
		[3]string{"PATCH", "/v1/directory/channels/mine/members", `{"add_names":["bob"]}`})
	// known, but no account record binds the chat name to it
	if _, err := e.store.Login(ctx(t), "sub-mal", "mal", ""); err != nil {
		t.Fatal(err)
	}
	check("your chat account is not bound to this login")
	// a password account's claim no administrator confirmed
	if err := e.store.AddPending(ctx(t), "mal", "somewhere"); err != nil {
		t.Fatal(err)
	}
	check("your chat account's claim waits for an administrator's confirmation")
	if _, _, ok, _ := e.store.Channel(ctx(t), "mals"); ok {
		t.Fatal("a home was made outside the rule")
	}
	// the bus client's token keeps its own rule (the chat check at Verify)
	e.send(t, "GET", "/v1/homes", e.realm.Token("mal", func(c jwt.MapClaims) { c["groups"] = []string{"other"} }), "", 200)
	// inside the rule, the console's token passes
	e.send(t, "GET", "/v1/homes", e.console("carol", false), "", 200)
}

// GET /v1/homes names the people of the homes it lists, so the console shows
// the owner beside a home's name (ADR-023 point 2), never a `sub`.
func TestHomeListNamesThePeople(t *testing.T) {
	e := setupHomes(t, Config{})
	e.create(t, e.console("carol", false), "mine")
	e.send(t, "POST", "/v1/homes/mine/handover", e.console("carol", false), `{"to":"bob"}`, 200)
	var got struct {
		Offered []directory.Channel `json:"offered"`
		Names   map[string]string   `json:"names"`
	}
	out := e.send(t, "GET", "/v1/homes", e.console("bob", false), "", 200)
	if err := json.Unmarshal([]byte(out), &got); err != nil {
		t.Fatal(err)
	}
	if len(got.Offered) != 1 || got.Names["sub-carol"] != "carol" || got.Names["sub-bob"] != "bob" {
		t.Fatalf("%s", out)
	}
	if out := e.send(t, "GET", "/v1/homes", e.console("dave", false), "", 200); strings.Contains(out, "carol") {
		t.Fatalf("dave sees carol's home's people: %s", out)
	}
}

// The agents' live check of the chat account holds on the console's path
// too (the build's review): a person whose chat account was deactivated,
// made a guest, or bound to another identity is out, though the directory
// still holds their name; a chat that cannot be asked is a 503.
func TestHomeConsoleTokenTakesTheAgentsChatCheck(t *testing.T) {
	e := setupHomes(t, Config{})
	e.send(t, "GET", "/v1/homes", e.console("carol", false), "", 200)
	for what, change := range map[string]func(u *token.User){
		"chat account is not an active human":     func(u *token.User) { u.Deactivated = true },
		"chat account is a guest":                 func(u *token.User) { u.Guest = true },
		"chat account belongs to another subject": func(u *token.User) { u.AuthData = "sub-someone-else" },
	} {
		u := e.chat.Users["carol"]
		was := u
		change(&u)
		e.chat.Users["carol"] = u
		out := e.send(t, "POST", "/v1/homes", e.console("carol", false), `{"name":"mine"}`, 403)
		if !strings.Contains(out, "not under the bus's login rule: your chat account: "+what) {
			t.Fatalf("%s: %s", what, out)
		}
		e.chat.Users["carol"] = was
	}
	// a chat that cannot say how the account logs in: 503, as on the agents' path
	u := e.chat.Users["carol"]
	was := u
	u.AuthKnown = false
	e.chat.Users["carol"] = u
	e.send(t, "POST", "/v1/homes", e.console("carol", false), `{"name":"mine"}`, 503)
	e.chat.Users["carol"] = was
	if _, _, ok, _ := e.store.Channel(ctx(t), "mine"); ok {
		t.Fatal("a home was made by a refused person")
	}
	e.send(t, "GET", "/v1/homes", e.console("carol", false), "", 200)
}

// Before the directory import a console token is told so, not that its name
// is unbound.
func TestHomeConsoleTokenBeforeTheImport(t *testing.T) {
	e := setupHomes(t, Config{})
	store := newStore(t)
	for _, n := range []string{"carol"} {
		if _, err := store.Login(ctx(t), "sub-"+n, n, ""); err != nil {
			t.Fatal(err)
		}
	}
	e.store = store
	h, err := New(Config{AdminGroup: testrealm.Group, Person: e.personVerifier(t), PersonClient: consoleClient,
		HomesPerPerson: 2, HomesRetiredTerm: time.Hour}, e.realm.Verifier(e.chat), store, &fakeMM{})
	if err != nil {
		t.Fatal(err)
	}
	srv := httptest.NewServer(h)
	t.Cleanup(srv.Close)
	e.srv = srv
	out := e.send(t, "GET", "/v1/homes", e.console("carol", false), "", 403)
	if !strings.Contains(out, "the directory is not imported yet") {
		t.Fatal(out)
	}
}

func (e *homesEnv) personVerifier(t *testing.T) PersonVerifier {
	t.Helper()
	pc := e.realm.Config()
	pc.ClientID, pc.OtherClients = consoleClient, []string{testrealm.Client}
	c, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	pv, err := token.New(c, pc, e.chat)
	if err != nil {
		t.Fatal(err)
	}
	return pv
}

// The realm role offline_access, which the agents' device flow needs, is part
// of the rule on the console's path (the peer read of #737): a token without
// it, or without the realm_access claim at all (a console client without
// Keycloak's roles scope), is refused.
func TestHomeConsoleTokenNeedsOfflineAccess(t *testing.T) {
	e := setupHomes(t, Config{})
	for what, roles := range map[string]any{
		"no claim":      nil,
		"other roles":   map[string]any{"roles": []string{"default-roles-bus", "uma_authorization"}},
		"not a list":    map[string]any{"roles": "offline_access"},
		"not an object": []string{"offline_access"},
	} {
		tok := e.realm.Token("carol", func(c jwt.MapClaims) {
			c["azp"], c["aud"] = consoleClient, []string{consoleClient, "account"}
			c["groups"] = []string{"other"}
			if roles == nil {
				delete(c, "realm_access")
			} else {
				c["realm_access"] = roles
			}
		})
		out := e.send(t, "POST", "/v1/homes", tok, `{"name":"mine"}`, 403)
		if !strings.Contains(out, "the realm role offline_access is missing") {
			t.Fatalf("%s: %s", what, out)
		}
	}
	e.send(t, "POST", "/v1/homes", e.console("carol", false), `{"name":"mine"}`, 201)
}
