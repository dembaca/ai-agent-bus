package admin

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"slices"
	"strconv"
	"strings"
	"testing"

	"github.com/dembaca/choirbus/services/auth/internal/directory"
)

// The members change by username (RT-6.40 step 5): the owner's call names
// people by their chat username, the service resolves each by the strict
// reader, all or nothing, and the answer gives each name with its sub.

const homePath = "/v1/directory/channels/home"

// byName sets up a private channel "home" owned by carol and people who
// logged in with a proven chat account: sub-<name> holds <name>.
func byName(t *testing.T, cfg Config, names ...string) *env {
	t.Helper()
	cfg.Burst = 1000
	e := setup(t, cfg)
	for _, n := range names {
		person(t, e, "sub-"+n, n)
	}
	// Written straight into the store: an administrator no longer creates a
	// home for another person (that is an offer, ADR-023 point 5).
	if _, err := e.store.PutChannel(ctx(t), directory.Channel{Name: "home", Owner: "sub-carol"}, 0); err != nil {
		t.Fatal(err)
	}
	return e
}

func person(t *testing.T, e *env, sub, name string) {
	t.Helper()
	if _, err := e.store.Login(ctx(t), sub, name, ""); err != nil {
		t.Fatal(err)
	}
	if _, err := e.store.ClaimAccount(ctx(t), sub, "mattermost", name); err != nil {
		t.Fatal(err)
	}
}

// patch sends a members change by carol, the owner, over the current revision.
func (e *env) patch(t *testing.T, tok, body string) (int, string) {
	t.Helper()
	_, _, h := e.do(t, "GET", homePath, e.admin, "")
	code, out, _ := e.do(t, "PATCH", homePath+"/members", tok, body, "If-Match", h.Get("ETag"))
	return code, out
}

func (e *env) members(t *testing.T) []string {
	t.Helper()
	c, _, _, err := e.store.Channel(ctx(t), "home")
	if err != nil {
		t.Fatal(err)
	}
	return c.Members
}

type refusedBody struct {
	Error   string        `json:"error"`
	Refused []nameRefusal `json:"refused"`
}

func refusals(t *testing.T, body string) refusedBody {
	t.Helper()
	var r refusedBody
	if err := json.Unmarshal([]byte(body), &r); err != nil {
		t.Fatalf("no refusal list: %s", body)
	}
	return r
}

func wantRefused(t *testing.T, what string, code int, body string, name, wantCode, reason string) {
	t.Helper()
	want(t, what, code, 422, body)
	for _, no := range refusals(t, body).Refused {
		if no.Name == name {
			if no.Code != wantCode || !strings.Contains(no.Reason, reason) {
				t.Fatalf("%s: %s refused as %q %q, want %q %q", what, name, no.Code, no.Reason, wantCode, reason)
			}
			return
		}
	}
	t.Fatalf("%s: %s not among the refusals: %s", what, name, body)
}

func TestMembersAddByName(t *testing.T) {
	var logs bytes.Buffer
	e := byName(t, Config{Log: slog.New(slog.NewTextHandler(&logs, nil))}, "bob")
	code, body := e.patch(t, e.carol, `{"add_names":["bob"]}`)
	want(t, "add bob", code, 200, body)
	var got membersReply
	if err := json.Unmarshal([]byte(body), &got); err != nil {
		t.Fatal(err)
	}
	// the answer names the name with the sub it resolved to, the sub show lists
	if len(got.AddedNames) != 1 || got.AddedNames[0] != (nameSub{"bob", "sub-bob"}) || !slices.Equal(got.Members, []string{"sub-bob"}) {
		t.Fatalf("answer: %s", body)
	}
	if m := e.members(t); !slices.Equal(m, []string{"sub-bob"}) {
		t.Fatalf("the directory stores %v, want the sub", m)
	}
	// the log traces the change: the owner, the channel, the name and its sub
	line := ""
	for _, l := range strings.Split(logs.String(), "\n") {
		if strings.Contains(l, "event=\"members changed\"") {
			line = l
		}
	}
	for _, w := range []string{"sub=sub-carol", "channel=home", "add_names:map[bob:sub-bob]"} {
		if !strings.Contains(line, w) {
			t.Fatalf("the log line lacks %q: %q", w, logs.String())
		}
	}
}

// An older client's body, Keycloak ids alone, works as before; a name and
// its own sub in one call, or a name twice, add the identity once.
func TestMembersOldBodyAndDuplicates(t *testing.T) {
	e := byName(t, Config{}, "bob", "dave")
	code, body := e.patch(t, e.carol, `{"add":["sub-dave"]}`)
	want(t, "old body", code, 200, body)
	if strings.Contains(body, "added_names") {
		t.Fatalf("an answer without names names some: %s", body)
	}
	code, body = e.patch(t, e.carol, `{"add":["sub-bob"],"add_names":["bob","bob","dave"]}`)
	want(t, "duplicates", code, 200, body)
	var got membersReply
	_ = json.Unmarshal([]byte(body), &got)
	if !slices.Equal(e.members(t), []string{"sub-bob", "sub-dave"}) || len(got.AddedNames) != 2 {
		t.Fatalf("members %v, answer %s", e.members(t), body)
	}
}

func TestMembersNothingToChangeIsRefused(t *testing.T) {
	e := byName(t, Config{})
	for _, b := range []string{`{}`, `{"add":[],"remove":[],"add_names":[],"remove_names":[]}`} {
		code, body := e.patch(t, e.carol, b)
		want(t, "empty "+b, code, 400, body)
	}
}

// The bound holds before any lookup: one call cannot walk the account index.
func TestMembersNamesPerCallAreBounded(t *testing.T) {
	e := byName(t, Config{})
	names := make([]string, maxNamesPerCall+1)
	for i := range names {
		names[i] = fmt.Sprintf("n%d", i)
	}
	b, _ := json.Marshal(membersBody{AddNames: names[:60], RemoveNames: names[60:]})
	code, body := e.patch(t, e.carol, string(b))
	want(t, "101 names", code, 400, body)
	if !strings.Contains(body, "at most 100 names per call") {
		t.Fatalf("answer: %s", body)
	}
}

func TestMembersUnknownNameIsRefused(t *testing.T) {
	e := byName(t, Config{})
	code, body := e.patch(t, e.carol, `{"add_names":["zed"]}`)
	wantRefused(t, "unknown", code, body, "zed", "no_account", "no account holds zed")
}

// A name whose index entry and identity record disagree (a move stopped
// half way) resolves to nobody.
func TestMembersMovingNameIsRefused(t *testing.T) {
	e := byName(t, Config{}, "bob")
	if _, err := e.store.Login(ctx(t), "sub-bob2", "x", ""); err != nil {
		t.Fatal(err)
	}
	restore := directory.SetAccountStepForTest(func(at string) error {
		if at == "key moved" {
			return errors.New("stopped")
		}
		return nil
	})
	if _, err := e.store.ClaimAccount(ctx(t), "sub-bob2", "mattermost", "bob"); err == nil {
		t.Fatal("the move did not stop")
	}
	restore()
	code, body := e.patch(t, e.carol, `{"add_names":["bob"]}`)
	wantRefused(t, "moving", code, body, "bob", "moving", "bob is moving between identities; try again after its next login, or use --sub")
}

// The form is checked before the lookup, by the ASCII rule: upper case, a
// blank, a control character and a look-alike of another script.
func TestMembersNameFormIsRefused(t *testing.T) {
	e := byName(t, Config{}, "bob")
	for _, n := range []string{"Bob", "bo b", "bo\x01b", "аlice", "", ".bob"} {
		b, _ := json.Marshal(membersBody{AddNames: []string{n}})
		code, body := e.patch(t, e.carol, string(b))
		wantRefused(t, fmt.Sprintf("%q", n), code, body, strconv.QuoteToASCII(n), "bad_name", "is no bus username")
	}
}

// A refused name is echoed and logged cut and escaped, never whole.
func TestMembersLongNameIsCutInAnswerAndLog(t *testing.T) {
	var logs bytes.Buffer
	e := byName(t, Config{Log: slog.New(slog.NewTextHandler(&logs, nil))})
	long := "A" + strings.Repeat("\u0430", 10000)
	b, _ := json.Marshal(membersBody{AddNames: []string{long}})
	code, body := e.patch(t, e.carol, string(b))
	want(t, "long", code, 422, body)
	r := refusals(t, body)
	if len(r.Refused) != 1 || len(r.Refused[0].Name) > 80 || !strings.HasPrefix(r.Refused[0].Name, `"A\u0430`) || !strings.HasSuffix(r.Refused[0].Name, `..."`) {
		t.Fatalf("refusal: %+v", r.Refused)
	}
	if len(body) > 600 || logs.Len() > 2000 || strings.Contains(logs.String(), "\u0430") {
		t.Fatalf("echoed whole: answer %d bytes, log %d bytes", len(body), logs.Len())
	}
}

// A call that both adds and removes one identity, by names or by a sub and
// a name, is refused and changes nothing.
func TestMembersContradictoryCallIsRefused(t *testing.T) {
	e := byName(t, Config{}, "bob")
	code, body := e.patch(t, e.carol, `{"add_names":["bob"]}`)
	want(t, "add", code, 200, body)
	for _, tc := range []struct{ body, names string }{
		{`{"add_names":["bob"],"remove_names":["bob"]}`, "adds and removes bob;"},
		{`{"add":["sub-bob"],"remove_names":["bob"]}`, "adds and removes bob and sub-bob;"},
		{`{"add_names":["bob"],"remove":["sub-bob"]}`, "adds and removes bob and sub-bob;"},
	} {
		code, body = e.patch(t, e.carol, tc.body)
		want(t, tc.body, code, 400, body)
		if !strings.Contains(body, tc.names) {
			t.Fatalf("%s: %s", tc.body, body)
		}
	}
	if !slices.Equal(e.members(t), []string{"sub-bob"}) {
		t.Fatalf("changed: %v", e.members(t))
	}
}

// All or nothing: one refused name keeps every other out, and the answer
// names each refused name.
func TestMembersOneRefusalChangesNothing(t *testing.T) {
	e := byName(t, Config{}, "bob")
	code, body := e.patch(t, e.carol, `{"add":["sub-x"],"add_names":["bob","zed","Zed"]}`)
	want(t, "mixed", code, 422, body)
	if r := refusals(t, body); len(r.Refused) != 2 || strings.Contains(body, "sub-bob") {
		t.Fatalf("refusals: %s", body)
	}
	if m := e.members(t); len(m) != 0 {
		t.Fatalf("changed: %v", m)
	}
}

// Who does not own the channel learns nothing of a name: the answer is the
// same whether the name resolves or not, before any lookup.
func TestMembersByNameOnlyByTheOwner(t *testing.T) {
	e := byName(t, Config{}, "bob")
	for who, tok := range map[string]string{"admin, not owner": e.admin, "bob, who does not see it": e.bob} {
		code1, body1 := e.patch(t, tok, `{"add_names":["bob"]}`)
		code2, body2 := e.patch(t, tok, `{"add_names":["zed"]}`)
		if code1 != code2 || body1 != body2 || code1 == 200 || code1 == 422 {
			t.Fatalf("%s: %d %s / %d %s", who, code1, body1, code2, body2)
		}
	}
}

// MaxMembers is counted after the names are resolved.
func TestMembersMaxCountsResolvedNames(t *testing.T) {
	e := byName(t, Config{}, "bob", "dave")
	subs := make([]string, directory.MaxMembers-1)
	for i := range subs {
		subs[i] = fmt.Sprintf("s%04d", i)
	}
	b, _ := json.Marshal(membersBody{Add: subs})
	code, body := e.patch(t, e.carol, string(b))
	want(t, "fill", code, 200, body)
	code, body = e.patch(t, e.carol, `{"add_names":["bob"]}`)
	want(t, "the last place", code, 200, body)
	code, body = e.patch(t, e.carol, `{"add_names":["dave"]}`)
	want(t, "one over", code, 400, body)
	code, body = e.patch(t, e.carol, `{"add_names":["bob"]}`)
	want(t, "a member again", code, 200, body)
}

func TestMembersRemoveByName(t *testing.T) {
	e := byName(t, Config{}, "bob", "dave")
	code, body := e.patch(t, e.carol, `{"add_names":["bob","dave"]}`)
	want(t, "add", code, 200, body)
	code, body = e.patch(t, e.carol, `{"remove_names":["bob"]}`)
	want(t, "remove", code, 200, body)
	var got membersReply
	_ = json.Unmarshal([]byte(body), &got)
	if len(got.RemovedNames) != 1 || got.RemovedNames[0] != (nameSub{"bob", "sub-bob"}) || !slices.Equal(e.members(t), []string{"sub-dave"}) {
		t.Fatalf("members %v, answer %s", e.members(t), body)
	}
}

// A membership is the identity's: a name that moved on resolves to its new
// holder, who is no member, and a person who left has no account; both are
// removed by --sub, with the sub show lists.
func TestMembersRemoveAfterTheNameMovedOrLeft(t *testing.T) {
	e := byName(t, Config{}, "bob", "dave")
	code, body := e.patch(t, e.carol, `{"add_names":["bob","dave"]}`)
	want(t, "add", code, 200, body)
	if _, err := e.store.Login(ctx(t), "sub-new", "x", ""); err != nil {
		t.Fatal(err)
	}
	if _, err := e.store.ClaimAccount(ctx(t), "sub-new", "mattermost", "bob"); err != nil {
		t.Fatal(err)
	}
	code, body = e.patch(t, e.carol, `{"remove_names":["bob"]}`)
	wantRefused(t, "moved", code, body, "bob", "not_member", "bob is no member by that name; if the name moved to another identity, use --sub")
	_, rev, _, _, err := e.store.Account(ctx(t), "mattermost", "dave")
	if err != nil {
		t.Fatal(err)
	}
	if _, _, err := e.store.DropAccount(ctx(t), "mattermost", "dave", rev); err != nil {
		t.Fatal(err)
	}
	code, body = e.patch(t, e.carol, `{"remove_names":["dave"]}`)
	wantRefused(t, "left", code, body, "dave", "no_account", "if the person left, remove them with --sub and the sub show lists")
	if !slices.Equal(e.members(t), []string{"sub-bob", "sub-dave"}) {
		t.Fatalf("changed: %v", e.members(t))
	}
	code, body = e.patch(t, e.carol, `{"remove":["sub-bob","sub-dave"]}`)
	want(t, "by sub", code, 200, body)
}

// A password account's claim (RT-6.40 step 7) is no name until an admin
// confirmed it, even when the index holds the name; a claim an admin dropped
// leaves no trace, so its name reads as no account.
func TestMembersPendingClaimDoesNotResolve(t *testing.T) {
	e := byName(t, Config{}, "eve")
	if err := e.store.AddPending(ctx(t), "eve", "home"); err != nil {
		t.Fatal(err)
	}
	if err := e.store.AddPending(ctx(t), "fay", "home"); err != nil {
		t.Fatal(err)
	}
	code, body := e.patch(t, e.carol, `{"add_names":["eve","fay"]}`)
	wantRefused(t, "pending, indexed", code, body, "eve", "pending", "eve is claimed but not confirmed by an administrator")
	wantRefused(t, "pending", code, body, "fay", "pending", "fay is claimed but not confirmed by an administrator")
	ps, err := e.store.PendingEntries(ctx(t))
	if err != nil {
		t.Fatal(err)
	}
	for _, p := range ps {
		switch p.Name {
		case "eve":
			err = e.store.ConfirmPending(ctx(t), "eve", "sub-alice", p.Revision)
		case "fay":
			err = e.store.DeletePending(ctx(t), "fay", p.Revision)
		}
		if err != nil {
			t.Fatal(err)
		}
	}
	code, body = e.patch(t, e.carol, `{"add_names":["fay"]}`)
	wantRefused(t, "dropped claim", code, body, "fay", "no_account", "no account holds fay")
	code, body = e.patch(t, e.carol, `{"add_names":["eve"]}`)
	want(t, "confirmed and indexed", code, 200, body)
	if !slices.Equal(e.members(t), []string{"sub-eve"}) {
		t.Fatalf("members %v", e.members(t))
	}
}
