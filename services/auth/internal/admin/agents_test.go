package admin

// ADR-029: a home's agent settings over PUT /v1/homes/{name}/agents.

import (
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/golang-jwt/jwt/v5"

	"github.com/dembaca/choirbus/services/auth/internal/testrealm"
)

const agentsPath = "/v1/homes/mine/agents"

// day is the test clock's day plus n days, as a mandate's until.
func (e *homesEnv) day(n int) string { return e.now.AddDate(0, 0, n).UTC().Format("2006-01-02") }

// publicHome makes a home public, so that a person who is no member sees it
// (and gets 403, not 404).
func (e *homesEnv) publicHome(t *testing.T, name string) {
	t.Helper()
	c, rev, _, err := e.store.Channel(ctx(t), name)
	if err != nil {
		t.Fatal(err)
	}
	c.Public = true
	if _, err := e.store.PutChannel(ctx(t), c, rev); err != nil {
		t.Fatal(err)
	}
}

func TestAgentsOwnerSetsAndClears(t *testing.T) {
	e := setupHomes(t, Config{})
	e.create(t, e.carol, "mine")
	e.create(t, e.carol, "ops")
	until := e.day(20)
	body := `{"ask_mode":"coordinator","mandate":{"home":"ops","until":"` + until + `","note":"hold it"},"debug":{"categories":["crown","wake"],"for_sec":7200}}`
	e.send(t, "PUT", agentsPath, e.console("carol", false), body, 200)
	a := e.home(t, "mine").Agents
	if a == nil || a.AskMode != "coordinator" || a.AskModeBy == nil || a.AskModeBy.By != "carol" || a.AskModeBy.ByAnchor == "" ||
		a.Mandate == nil || a.Mandate.Home != "ops" || a.Mandate.Until != until || a.Mandate.Note != "hold it" || a.Mandate.By != "carol" ||
		a.Mandate.ByAnchor != a.AskModeBy.ByAnchor || !a.Mandate.At.Equal(*e.now) ||
		a.Debug == nil || strings.Join(a.Debug.Categories, ",") != "wake,crown" || !a.Debug.Until.Equal(e.now.Add(2*time.Hour)) {
		t.Fatalf("agents %+v", a)
	}
	// An absent field leaves the setting; the default end is an hour.
	e.send(t, "PUT", agentsPath, e.carol, `{"debug":{"categories":["asks"]}}`, 200)
	a = e.home(t, "mine").Agents
	if a.AskMode != "coordinator" || a.Mandate == nil || strings.Join(a.Debug.Categories, ",") != "asks" || !a.Debug.Until.Equal(e.now.Add(time.Hour)) {
		t.Fatalf("agents %+v", a)
	}
	// null and "" clear; the last one takes the record's agents away.
	e.send(t, "PUT", agentsPath, e.carol, `{"mandate":null,"ask_mode":""}`, 200)
	if a = e.home(t, "mine").Agents; a == nil || a.AskMode != "" || a.AskModeBy != nil || a.Mandate != nil || a.Debug == nil {
		t.Fatalf("agents %+v", a)
	}
	e.send(t, "PUT", agentsPath, e.carol, `{"debug":null}`, 200)
	if a = e.home(t, "mine").Agents; a != nil {
		t.Fatalf("agents %+v", a)
	}
}

func TestAgentsRoles(t *testing.T) {
	e := setupHomes(t, Config{})
	e.create(t, e.carol, "mine")
	e.publicHome(t, "mine")
	const body = `{"ask_mode":"direct"}`
	e.send(t, "PUT", agentsPath, e.bob, body, 403)                    // sees it, owns none
	e.send(t, "PUT", agentsPath, e.console("bob", false), body, 403)  // the console's token alike
	e.send(t, "PUT", agentsPath, e.console("alice", true), body, 403) // an administrator through the console: no administrator
	e.send(t, "PUT", "/v1/homes/none/agents", e.carol, body, 404)     // no such home
	e.send(t, "PUT", agentsPath, "bad", body, 401)
	if e.home(t, "mine").Agents != nil {
		t.Fatal("a refused act wrote")
	}
	e.send(t, "PUT", agentsPath, e.admin, body, 200) // the bus client's token of an administrator, any home
	if a := e.home(t, "mine").Agents; a == nil || a.AskModeBy.By != "alice" {
		t.Fatalf("agents %+v", a)
	}
	e.send(t, "PUT", agentsPath, e.carol, `{"ask_mode":""}`, 200) // the owner with the bus client's token
}

func TestAgentsAdministratorSeesAPrivateHomeOnTheBusClientOnly(t *testing.T) {
	e := setupHomes(t, Config{})
	e.create(t, e.carol, "mine")
	e.send(t, "PUT", agentsPath, e.console("alice", true), `{"ask_mode":"direct"}`, 404)
	e.send(t, "PUT", agentsPath, e.admin, `{"ask_mode":"direct"}`, 200)
}

func TestAgentsHaltedMaySetRetiredMayNot(t *testing.T) {
	e := setupHomes(t, Config{})
	e.create(t, e.carol, "mine")
	e.send(t, "POST", "/v1/homes/mine/halt", e.carol, `{}`, 200)
	e.send(t, "PUT", agentsPath, e.carol, `{"ask_mode":"coordinator"}`, 200)
	e.send(t, "POST", "/v1/homes/mine/retire", e.carol, "", 200)
	for _, tok := range []string{e.carol, e.console("carol", false), e.admin} {
		out := e.send(t, "PUT", agentsPath, tok, `{"ask_mode":"direct"}`, 409)
		if !strings.Contains(out, "retired") {
			t.Fatal(out)
		}
	}
}

func TestAgentsValidation(t *testing.T) {
	e := setupHomes(t, Config{})
	e.create(t, e.carol, "mine")
	e.create(t, e.carol, "ops")
	long := strings.Repeat("x", 5000)
	for _, body := range []string{
		``, `{}`, `[]`, `{"ask_mode":null}`, `{"ask_mode":"both"}`, `{"ask_mode":"none"}`, `{"ask_mode":"` + long + `"}`, `{"owner":"x"}`,
		`{"mandate":{}}`, `{"mandate":{"home":"Bad Name"}}`, `{"mandate":{"home":"ops","until":"31.12.2026"}}`,
		`{"mandate":{"home":"ops","until":"2026-02-30"}}`, `{"mandate":{"home":"ops","note":"` + strings.Repeat("ü", 201) + `"}}`,
		`{"mandate":{"home":"ops","note":"a\u0001b"}}`, `{"mandate":{"home":"ops","until":"` + e.day(-1) + `"}}`,
		`{"mandate":{"home":"ops","until":"` + e.day(31) + `"}}`, `{"mandate":{"home":"ops","extra":1}}`, `{"mandate":"ops"}`,
		`{"debug":{}}`, `{"debug":{"categories":[]}}`, `{"debug":{"categories":["full"]}}`, `{"debug":{"categories":["wake","wake"]}}`,
		`{"debug":{"categories":["` + long + `"]}}`, `{"debug":{"categories":["wake"],"for_sec":59}}`, `{"debug":{"categories":["wake"],"for_sec":86401}}`,
		`{"debug":{"categories":["wake"],"for_sec":-1}}`, `{"debug":{"categories":["wake"],"for_sec":99999999999999}}`, `{"debug":{"categories":["wake"],"until":"x"}}`,
	} {
		out := e.send(t, "PUT", agentsPath, e.carol, body, 400)
		if len(out) > 300 {
			t.Fatalf("%.40q: an answer of %d bytes", body, len(out))
		}
	}
	e.send(t, "PUT", agentsPath, e.carol, `{"debug":{"categories":["wake"],"for_sec":86400},"mandate":{"home":"ops","until":""}}`, 200)
	if e.home(t, "mine").Agents == nil {
		t.Fatal("nothing written")
	}
}

// mal has no identity record in the directory, so no anchor to name.
func TestAgentsNeedAnAnchor(t *testing.T) {
	e := setupHomes(t, Config{})
	mal := e.realm.Token("mal", func(c jwt.MapClaims) { c["groups"] = []string{"other", testrealm.MemberGroup} })
	e.create(t, mal, "malhome")
	out := e.send(t, "PUT", "/v1/homes/malhome/agents", mal, `{"ask_mode":"direct"}`, 409)
	if !strings.Contains(out, "anchor") || e.home(t, "malhome").Agents != nil {
		t.Fatal(out)
	}
	e.send(t, "PUT", "/v1/homes/malhome/agents", mal, `{"ask_mode":""}`, 200) // a clear needs no anchor
}

// An administrator's whole-record update (PUT /v1/directory/channels/{name})
// keeps the agent settings: its body cannot carry them, and they are not its
// to drop (ADR-029, as the halt and the offer).
func TestAnAdministratorsChannelUpdateKeepsTheAgentSettings(t *testing.T) {
	e := setupHomes(t, Config{})
	e.create(t, e.carol, "mine")
	e.send(t, "PUT", agentsPath, e.carol, `{"ask_mode":"coordinator"}`, 200)
	c, rev, _, err := e.store.Channel(ctx(t), "mine")
	if err != nil {
		t.Fatal(err)
	}
	tag := `"` + strconv.FormatUint(rev, 10) + `"`
	// a body naming the settings is no body of this route
	code, body, _ := e.do(t, "PUT", "/v1/directory/channels/mine", e.admin,
		`{"owner":"`+c.Owner+`","public":true,"agents":{"ask_mode":"direct"}}`, "If-Match", tag)
	if code != 400 {
		t.Fatalf("%d %s", code, body)
	}
	code, body, _ = e.do(t, "PUT", "/v1/directory/channels/mine", e.admin, `{"owner":"`+c.Owner+`","public":true}`, "If-Match", tag)
	if code != 200 {
		t.Fatalf("%d %s", code, body)
	}
	if a := e.home(t, "mine").Agents; a == nil || a.AskMode != "coordinator" || a.AskModeBy == nil {
		t.Fatalf("agents %+v", a)
	}
}

// A halt and a retirement end the mandate (ADR-023 point 6) and keep the
// other settings; a lift brings the mandate not back.
func TestAgentsAHaltEndsTheMandate(t *testing.T) {
	e := setupHomes(t, Config{})
	e.create(t, e.carol, "mine")
	e.create(t, e.carol, "ops")
	e.send(t, "PUT", agentsPath, e.carol, `{"ask_mode":"coordinator","mandate":{"home":"ops"}}`, 200)
	e.send(t, "POST", "/v1/homes/mine/halt", e.carol, `{}`, 200)
	if a := e.home(t, "mine").Agents; a == nil || a.Mandate != nil || a.AskMode != "coordinator" {
		t.Fatalf("agents %+v", a)
	}
	e.send(t, "DELETE", "/v1/homes/mine/halt", e.carol, "", 200)
	if a := e.home(t, "mine").Agents; a == nil || a.Mandate != nil {
		t.Fatalf("agents %+v", a)
	}
	// a mandate alone leaves no settings behind
	e.send(t, "PUT", agentsPath, e.carol, `{"ask_mode":"","mandate":{"home":"ops"}}`, 200)
	e.send(t, "POST", "/v1/homes/mine/retire", e.carol, "", 200)
	if a := e.home(t, "mine").Agents; a != nil {
		t.Fatalf("agents %+v", a)
	}
}

// RT-6.26 step 8: the mandate names a home the setter can see that is
// neither halted nor retired, one answer for one that does not exist and one
// out of sight; a halted home takes no mandate until the lift; the bounds of
// until are today and 30 days ahead.
func TestAgentsTheMandatesTarget(t *testing.T) {
	e := setupHomes(t, Config{HomesPerPerson: 10})
	e.create(t, e.carol, "mine")
	e.create(t, e.bob, "secret") // bob's, private: carol is no member
	e.create(t, e.carol, "gone")
	e.send(t, "POST", "/v1/homes/gone/retire", e.carol, "", 200)
	e.create(t, e.carol, "paused")
	e.send(t, "POST", "/v1/homes/paused/halt", e.carol, `{}`, 200)
	unseen := e.send(t, "PUT", agentsPath, e.carol, `{"mandate":{"home":"secret"}}`, 400)
	none := e.send(t, "PUT", agentsPath, e.carol, `{"mandate":{"home":"nosuch"}}`, 400)
	if unseen != none {
		t.Fatalf("a private home is told apart: %s / %s", unseen, none)
	}
	e.send(t, "PUT", agentsPath, e.carol, `{"mandate":{"home":"gone"}}`, 409)
	e.send(t, "PUT", agentsPath, e.carol, `{"mandate":{"home":"paused"}}`, 409)
	e.send(t, "PUT", agentsPath, e.admin, `{"mandate":{"home":"secret","until":"`+e.day(30)+`"}}`, 200) // an administrator sees every home
	e.send(t, "POST", "/v1/homes/mine/halt", e.carol, `{}`, 200)
	e.send(t, "PUT", agentsPath, e.carol, `{"mandate":{"home":"secret"}}`, 409) // halted: after the lift
	e.send(t, "PUT", agentsPath, e.carol, `{"debug":{"categories":["wake"]}}`, 200)
	if a := e.home(t, "mine").Agents; a == nil || a.Mandate != nil {
		t.Fatalf("agents %+v", a)
	}
}

// ADR-023 point 6 and ADR-029: a mandate ends when the home's Mattermost
// binding goes and when the home changes owner.
func TestAgentsTheMandateEndsOnUnbindAndOnANewOwner(t *testing.T) {
	e := setupHomes(t, Config{HomesBridges: []string{"mattermost"}, HomesPerPerson: 10})
	e.send(t, "POST", "/v1/homes", e.carol, `{"name":"mine","bridges":["mattermost"]}`, 201)
	e.create(t, e.carol, "ops")
	set := `{"ask_mode":"coordinator","mandate":{"home":"ops"}}`
	e.send(t, "PUT", agentsPath, e.carol, set, 200)
	e.send(t, "PUT", "/v1/homes/mine/bridges", e.carol, `{"bridges":[]}`, 200)
	if a := e.home(t, "mine").Agents; a == nil || a.Mandate != nil || a.AskMode != "coordinator" {
		t.Fatalf("after the unbind: %+v", a)
	}
	e.send(t, "PUT", agentsPath, e.carol, set, 200)
	e.send(t, "POST", "/v1/homes/mine/handover", e.carol, `{"to":"bob"}`, 200)
	e.send(t, "POST", "/v1/homes/mine/accept", e.bob, "", 200)
	if a := e.home(t, "mine").Agents; a == nil || a.Mandate != nil || a.AskMode != "coordinator" {
		t.Fatalf("after the handover: %+v", a)
	}
}
