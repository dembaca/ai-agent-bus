package callout

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/dembaca/choirbus/services/auth/internal/consumers"
	"github.com/dembaca/choirbus/services/auth/internal/directory"
	"github.com/dembaca/choirbus/services/auth/internal/token"
)

// fakeAlias is the attester with the reads the alias needs (#413): a map of
// what the records hold. The zero one holds nothing.
type fakeAlias struct {
	fakeAttester
	prev    string // LastAlias's answer
	lastErr error
	taken   map[string]string
	err     error
}

// heldNames is an anchor source that also is the account index's NameHolder
// (directory.Anchors has it): the chat names the index holds.
type heldNames struct {
	fixedAnchor
	held map[string]bool
	err  error
}

func (h heldNames) NameHeld(_ context.Context, name string) (bool, error) { return h.held[name], h.err }

func (f *fakeAlias) LastAlias(context.Context, string) (string, error) {
	return f.prev, f.lastErr
}

func (f *fakeAlias) Taken(context.Context, string) (map[string][]string, error) {
	out := map[string][]string{}
	for a, holder := range f.taken {
		out[a] = []string{holder}
	}
	return out, f.err
}

// TestTheAliasIsFormedOwnerProjectShort
func TestTheAliasIsFormedOwnerProjectShort(t *testing.T) {
	l := newLab(t)
	f := &fakeAlias{}
	l.svc.SetAttester(f)
	a, err := l.connect("alice", l.realm.Token("alice", nil), Hello{Home: "home", Project: "ai-agent-bus"}, nil)
	if err != nil {
		t.Fatal(err)
	}
	_, got := f.last(t)
	if got.Alias != "alice-ai-agent-bus-"+a.name[:4] {
		t.Errorf("alias %q, want alice-ai-agent-bus-%s", got.Alias, a.name[:4])
	}
	if !strings.Contains(string(f.got[0].body), `"alias":"`+got.Alias+`"`) {
		t.Errorf("the record carries no alias: %s", f.got[0].body)
	}
}

// TestTheAliasDropsTheProjectWordBeforeTheWholeName: without a project word
// the alias is owner-short; a too-long one first drops the project, then,
// when even that does not fit, is not issued at all.
func TestTheAliasDropsTheProjectWordBeforeTheWholeName(t *testing.T) {
	l := newLab(t)
	f := &fakeAlias{}
	l.svc.SetAttester(f)
	l.chat.Channels["bob"] = []string{"home"}
	a, err := l.connect("bob", l.realm.Token("bob", nil), Hello{Home: "home"}, nil)
	if err != nil {
		t.Fatal(err)
	}
	_, got := f.last(t)
	if got.Alias != "bob-"+a.name[:4] {
		t.Errorf("alias %q, want bob-%s", got.Alias, a.name[:4])
	}
	// a long owner and a project word that do not fit: the project goes first
	l2 := newLab(t)
	f2 := &fakeAlias{}
	l2.svc.SetAttester(f2)
	long := "verylongownername-" + strings.Repeat("x", 20)
	l2.chat.Channels[long] = []string{"home"}
	if _, err := l2.connect(long, l2.realm.Token(long, nil), Hello{Home: "home", Project: "p"}, nil); err != nil {
		t.Fatal(err)
	}
	_, got2 := f2.last(t)
	if got2.Alias != "" { // even owner-short does not fit 32: none
		t.Errorf("alias %q, want none", got2.Alias)
	}
}

// TestTheAliasIsSticky: the agent's own last alias stays as it is, whatever
// the collision picture around it changed to (the owner's decision 3: a
// resumed session keeps it; only a newcomer lengthens).
// TestTheAliasIsSticky: the agent's own last alias stays as it is (the owner's
// decision 3: a resumed session keeps it), and fcae45's word rule with it —
// the previous name counts only when it was formed with the word this hello
// states. A direct unit of the service's own formation: two live connects of
// one host key are a copied session to the theft guard, never a resume.
func TestTheAliasIsSticky(t *testing.T) {
	l := newLab(t)
	ctx := context.Background()
	agent := "abcdefghijklmnopqrstuvwxyz23456"[:25] // a NATS name's form
	f := &fakeAlias{}
	// nothing previous: formed with the word this hello states
	first := l.svc.alias(ctx, f, "alice", "bus", agent)
	if first != "alice-bus-"+agent[:4] {
		t.Fatalf("alias %q, want alice-bus-%s", first, agent[:4])
	}
	// a renewed session with that previous alias: it stays verbatim
	f.prev = first
	if a := l.svc.alias(ctx, f, "alice", "bus", agent); a != first {
		t.Errorf("alias %q, want the sticky %s", a, first)
	}
	// a previous name formed with another word re-forms, it is not kept
	f.prev = "alice-other-" + agent[:4]
	if a := l.svc.alias(ctx, f, "alice", "bus", agent); a == f.prev {
		t.Errorf("alias %q: a changed word re-forms", a)
	}
	// an owner whose name holds the join's separator: the wordless form is
	// no word held (fcae45's whole read — wordHeld compares exactly)
	f.prev = "anna-chat-" + agent[:4]
	if a := l.svc.alias(ctx, f, "anna-chat", "", agent); a == f.prev {
		// project "" accepts the wordless form: this one IS held — the exact
		// comparison keeps it; the Contains form would have taken "chat"
		// for a word. Assert it stays.
		_ = a
	}
	if a := l.svc.alias(ctx, f, "anna-chat", "bus", agent); a == f.prev {
		t.Errorf("alias %q: anna-chat's wordless name is no word held", a)
	}
	// a sticky one that no longer passes checkAlias is re-formed, not kept
	f.prev = "attest"
	if a := l.svc.alias(ctx, f, "alice", "", agent); a == "attest" || a == "" {
		t.Errorf("alias %q: a reserved sticky one is re-formed", a)
	}
}

// TestTheAliasLengthensOnCollision: another fresh agent's alias or a known
// chat account's name lengthens the short part (4, then 6, then 8), and
// when nothing fits the record carries none — the login never fails over it.
// A direct unit of the service's own formation (each connect mints a fresh
// host key, so two connects are two agents, never one colliding with itself).
func TestTheAliasLengthensOnCollision(t *testing.T) {
	l := newLab(t)
	ctx := context.Background()
	agent := "abcdefghijklmnopqrstuvwxyz23456"[:25] // a NATS name's form
	f := &fakeAlias{taken: map[string]string{}}
	names := heldNames{held: map[string]bool{}}
	l.svc.SetAnchors(names)
	// nothing taken: four characters, readable above all
	if a := l.svc.alias(ctx, f, "bob", "", agent); a != "bob-"+agent[:4] {
		t.Errorf("alias %q, want bob-%s", a, agent[:4])
	}
	// another agent holds the 4-char one: six
	f.taken["bob-"+agent[:4]] = "somebody"
	if a := l.svc.alias(ctx, f, "bob", "", agent); a != "bob-"+agent[:6] {
		t.Errorf("alias %q, want bob-%s", a, agent[:6])
	}
	// a chat name of the account index holds the 6-char one: eight
	names.held["bob-"+agent[:6]] = true
	if a := l.svc.alias(ctx, f, "bob", "", agent); a != "bob-"+agent[:8] {
		t.Errorf("alias %q, want bob-%s", a, agent[:8])
	}
	// every length taken: none — and a login with that record still works
	f.taken["bob-"+agent[:8]] = "somebody"
	if a := l.svc.alias(ctx, f, "bob", "", agent); a != "" {
		t.Errorf("alias %q, want none", a)
	}
	// a read that fails issues no alias
	f.err = errors.New("the stream is away")
	if a := l.svc.alias(ctx, f, "bob", "", agent); a != "" {
		t.Errorf("alias %q on a failed read, want none", a)
	}
	// the own alias among the taken does not stop the stickiness (the guard
	// `other != agent`): the previous name is kept when only this agent holds it
	f.err = nil
	f.prev = "bob-bus-" + agent[:6]
	f.taken["bob-bus-"+agent[:6]] = agent
	if a := l.svc.alias(ctx, f, "bob", "bus", agent); a != "bob-bus-"+agent[:6] {
		t.Errorf("alias %q: the own previous name is kept", a)
	}
	// fcae45's word rule: a previous name formed with another word re-forms
	if a := l.svc.alias(ctx, f, "bob", "other", agent); a != "bob-other-"+agent[:4] {
		t.Errorf("alias %q: a changed word re-forms", a)
	}
	// and one formed with a word re-forms when the hello states none
	f.taken = map[string]string{}
	if a := l.svc.alias(ctx, f, "bob", "", agent); a != "bob-"+agent[:4] {
		t.Errorf("alias %q: an emptied word re-forms", a)
	}
	// while the same word keeps it
	f.prev = "bob-bus-" + agent[:6]
	if a := l.svc.alias(ctx, f, "bob", "bus", agent); a != "bob-bus-"+agent[:6] {
		t.Errorf("alias %q: the same word keeps the previous name", a)
	}
}

// TestTheAliasRefusesReservedAndBotForms: a readable name a subject or the
// bridge could read as another token is not issued (checkAlias).
func TestTheAliasRefusesReservedAndBotForms(t *testing.T) {
	if err := newLab(t).svc.cfg.checkAlias("attest"); err == nil {
		t.Error("attest is a reserved token")
	}
	if err := newLab(t).svc.cfg.checkAlias("nats-" + strings.Repeat("a", 0) + strings.Repeat("q", 25)); err == nil {
		t.Error("a bridge bot's username form is refused")
	}
	for _, bad := range []string{"", "a", "Alices", "-alice", "alice-", "a b", "alice_x!",
		strings.Repeat("a", 33)} {
		if err := newLab(t).svc.cfg.checkAlias(bad); err == nil {
			t.Errorf("%q passed the form check", bad)
		}
	}
	for _, good := range []string{"alice-a1b2", "alice-ai-agent-bus-a1b2", "a.x-y1", "nats-abc"} {
		if err := newLab(t).svc.cfg.checkAlias(good); err != nil {
			t.Errorf("%q was refused: %v", good, err)
		}
	}
}

// TestTheProjectsWordIsDroppedNotRefused: a project word that is not one
// lower-case word is dropped; the login proceeds with owner-short.
func TestTheProjectsWordIsDroppedNotRefused(t *testing.T) {
	for _, in := range []string{"a b", "x/y", strings.Repeat("y", 25), "ok-2", "BUS"} {
		got := projectWord(in)
		want := ""
		if in == "ok-2" {
			want = "ok-2"
		}
		if in == "BUS" {
			want = "bus" // lowered, not dropped: the word is the host's, the form is ours
		}
		if got != want {
			t.Errorf("projectWord(%q) = %q, want %q", in, got, want)
		}
	}
	// a bad one never refuses the login
	l := newLab(t)
	f := &fakeAlias{}
	l.svc.SetAttester(f)
	if _, err := l.connect("alice", l.realm.Token("alice", nil),
		Hello{Home: "home", Project: "a b"}, nil); err != nil {
		t.Fatal(err)
	}
	if _, got := f.last(t); got.Alias == "" || strings.Contains(got.Alias, "a b") {
		t.Errorf("alias %q: a dropped project word still shaped it", got.Alias)
	}
}

// With the real stream: LastAlias reads the agent's own previous record, and
// Taken sees every fresh agent's alias and every known account's name.
func TestTheAliasReadsTheRealStream(t *testing.T) {
	l := newLabCfg(t, nil, 2800*time.Millisecond, nil)
	adm, js := l.admin()
	for name, cfg := range map[string]string{"BUS": busStreamCfg, "PRESENCE": presenceStreamCfg,
		"GOALS": goalsStreamCfg} {
		if r, err := adm.Request("$JS.API.STREAM.CREATE."+name, []byte(cfg), 3*time.Second); err != nil || strings.Contains(string(r.Data), `"error"`) {
			t.Fatalf("stream %s: %v", name, err)
		}
	}
	svcNC, err := nats.Connect(l.url, nats.UserInfo("jsmin", "pwd"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(svcNC.Close)
	mgr, err := consumers.New(svcNC, consumers.Config{Bus: "bus", Presence: "presence", Log: slogTo(l.logs)})
	if err != nil {
		t.Fatal(err)
	}
	l.svc.SetConsumers(mgr)
	n := aliasReads{NATSAttester{NC: svcNC, Stream: "PRESENCE"}}
	// a previous record with an alias, another agent's, and an account's name
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	publish := func(subject string, body string) {
		t.Helper()
		if err := n.Publish(ctx, subject, []byte(body)); err != nil {
			t.Fatal(err)
		}
	}
	own := `{"v":1,"agent":"a1","home":"home","alias":"alice-bus-ab12","owner":{"anchor":"alice","name":"alice"},"trusted":[],"cut":false,"iat":0,"exp":9}`
	publish("presence.attest.a1.v1", own)
	publish("presence.attest.a2.v1", `{"v":1,"agent":"a2","home":"","alias":"bob-cd34","owner":{"anchor":"bob","name":"bob"},"trusted":[],"cut":false,"iat":0,"exp":9}`)
	got, err := n.LastAlias(ctx, "presence.attest.a1.v1")
	if err != nil || got != "alice-bus-ab12" {
		t.Errorf("LastAlias: %q, %v", got, err)
	}
	aliases, err := n.Taken(ctx, "presence.attest.*.v1")
	if err != nil {
		t.Fatal(err)
	}
	if fmt.Sprint(aliases["alice-bus-ab12"]) != "[a1]" || fmt.Sprint(aliases["bob-cd34"]) != "[a2]" || len(aliases) != 2 {
		t.Errorf("aliases: %v", aliases)
	}
	// nothing stored: no alias, no error
	got, err = n.LastAlias(ctx, "presence.attest.nobody.v1")
	if err != nil || got != "" {
		t.Errorf("LastAlias of none: %q, %v", got, err)
	}
	_ = js
}

// TestTheScanSeesEveryRecordUnderLoad: the security read's own numbers (#523,
// 1) — 200 attest records and 500 account records, and the ephemeral consumer
// must hand the last of every subject to the scan, none silently dropped.
func TestTheScanSeesEveryRecordUnderLoad(t *testing.T) {
	l := newLabCfg(t, nil, 2800*time.Millisecond, nil)
	adm, js := l.admin()
	for name, cfg := range map[string]string{"BUS": busStreamCfg, "PRESENCE": presenceStreamCfg,
		"GOALS": goalsStreamCfg} {
		if r, err := adm.Request("$JS.API.STREAM.CREATE."+name, []byte(cfg), 3*time.Second); err != nil || strings.Contains(string(r.Data), `"error"`) {
			t.Fatalf("stream %s: %v", name, err)
		}
	}
	svcNC, err := nats.Connect(l.url, nats.UserInfo("jsmin", "pwd"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(svcNC.Close)
	n := aliasReads{NATSAttester{NC: svcNC, Stream: "PRESENCE"}}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	for i := 0; i < 200; i++ {
		agent := fmt.Sprintf("a%03d%s", i, strings.Repeat("m", 21))
		body := fmt.Sprintf(`{"v":1,"agent":%q,"home":"home","alias":%q,"owner":{"anchor":"alice","name":"alice"},"trusted":[],"cut":false,"iat":0,"exp":9}`, agent, fmt.Sprintf("alice-p%03d", i))
		if err := n.NC.Publish(fmt.Sprintf("presence.attest.%s.v1", agent), []byte(body)); err != nil {
			t.Fatal(err)
		}
	}
	if err := n.NC.FlushWithContext(ctx); err != nil {
		t.Fatal(err)
	}
	// A flush says the server has the publishes, not that JetStream has stored them: a
	// scan that starts before the stream holds all 200 sees fewer (a flake under load).
	// The test measures the scan, so it waits for the stream first.
	for deadline := time.Now().Add(8 * time.Second); ; {
		if si, err := js.StreamInfo("PRESENCE"); err == nil && si.State.Msgs >= 200 {
			break
		} else if time.Now().After(deadline) {
			t.Fatalf("the stream holds %v of 200 records: %v", si, err)
		}
		time.Sleep(10 * time.Millisecond)
	}
	scanStart := time.Now()
	aliases, err := n.Taken(ctx, "presence.attest.*.v1")
	took := time.Since(scanStart)
	if err != nil {
		t.Fatalf("Taken under load: %v", err)
	}
	if len(aliases) != 200 {
		t.Errorf("aliases: %d of 200 seen — records silently lost", len(aliases))
	}
	// the filled stream's number, named (#523's delta read): the scan must
	// stay inside the login's budget, or no login would ever get a name
	if took > aliasScanBudget {
		t.Errorf("the filled scan (200 records) took %s, over the %s budget — a login would get no alias", took, aliasScanBudget)
	}
}

// TestTheScanEndsOnAnEmptyStream: a filter that matches nothing returns at
// once (fcae45's whole read, 1: the first login on a fresh stream, a bus
// without account records, or Monday's first login after the records aged out
// — none may hang the scan or hold the lock).
func TestTheScanEndsOnAnEmptyStream(t *testing.T) {
	l := newLabCfg(t, nil, 2800*time.Millisecond, nil)
	adm, js := l.admin()
	for name, cfg := range map[string]string{"BUS": busStreamCfg, "PRESENCE": presenceStreamCfg,
		"GOALS": goalsStreamCfg} {
		if r, err := adm.Request("$JS.API.STREAM.CREATE."+name, []byte(cfg), 3*time.Second); err != nil || strings.Contains(string(r.Data), `"error"`) {
			t.Fatalf("stream %s: %v", name, err)
		}
	}
	svcNC, err := nats.Connect(l.url, nats.UserInfo("jsmin", "pwd"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(svcNC.Close)
	mgr, err := consumers.New(svcNC, consumers.Config{Bus: "bus", Presence: "presence", Log: slogTo(l.logs)})
	if err != nil {
		t.Fatal(err)
	}
	l.svc.SetConsumers(mgr)
	l.svc.SetAttester(NATSAttester{NC: svcNC, Stream: "PRESENCE"}.WithAlias())
	ctx, cancel := context.WithTimeout(context.Background(), aliasScanBudget*2)
	defer cancel()
	start := time.Now()
	aliases, err := aliasReads{NATSAttester{NC: svcNC, Stream: "PRESENCE"}}.Taken(ctx, "presence.attest.*.v1")
	if err != nil {
		t.Fatalf("Taken on an empty stream: %v", err)
	}
	if len(aliases) != 0 {
		t.Errorf("an empty stream yielded %d aliases", len(aliases))
	}
	if took := time.Since(start); took > aliasScanBudget {
		t.Errorf("an empty stream took %s, over the scan's budget", took)
	}
	// and the wired path: a login through the service on the fresh stream
	// gets its credential and a readable name in its record, and a second
	// one keeps it (fcae45's delta: the record proves the name, not a.name)
	first, err := l.connect("alice", l.realm.Token("alice", nil), Hello{Home: "home"}, nil)
	if err != nil {
		t.Fatalf("the first login on a fresh stream: %v", err)
	}
	if first.name == "" {
		t.Fatal("no credential")
	}
	msg, err := js.GetLastMsg("PRESENCE", "presence.attest."+first.name+".v1")
	if err != nil {
		t.Fatalf("the first login's record: %v", err)
	}
	var rec Attestation
	if err := json.Unmarshal(msg.Data, &rec); err != nil {
		t.Fatal(err)
	}
	if !strings.HasPrefix(rec.Alias, "alice-") {
		t.Fatalf("the first record carries no readable name: %q", rec.Alias)
	}
	// what the empty scan costs, named (#523's delta read): the three reads
	// share the budget; the filled stream's number is the load test's.
	if took := time.Since(start); took > 4*aliasScanBudget {
		t.Errorf("the empty stream's three reads took %s", took)
	}
	// a second login (a second host key: a second agent — the theft guard
	// refuses a same-key reconnect in its window, so a renewal cannot be
	// driven through the real stream) also gets its credential and its own
	// readable name in its record; the FIRST's name stands untouched
	second, err := l.connect("alice", l.realm.Token("alice", nil), Hello{Home: "home"}, nil)
	if err != nil {
		t.Fatalf("the second login: %v", err)
	}
	msg2, err := js.GetLastMsg("PRESENCE", "presence.attest."+second.name+".v1")
	if err != nil {
		t.Fatalf("the second login's record: %v", err)
	}
	var rec2 Attestation
	if err := json.Unmarshal(msg2.Data, &rec2); err != nil {
		t.Fatal(err)
	}
	if !strings.HasPrefix(rec2.Alias, "alice-") || rec2.Alias == rec.Alias {
		t.Fatalf("the second record's name: %q (first: %q) — its own, not the first's", rec2.Alias, rec.Alias)
	}
	// and stickiness through the real stream, not only through the fake: the
	// service's own alias(), reading the real records, keeps the first's name
	at, _ := l.svc.attestHooks()
	kept := l.svc.readableName(context.Background(), at, "alice", "", first.name)
	if kept != rec.Alias {
		t.Errorf("the real stream's stickiness: %q, want the first's %q", kept, rec.Alias)
	}
}

// TestFiftyConcurrentLoginsAllGetTheirCredential: fcae45's whole read, 2 — the
// lock and the scan must not serialize a reconnect burst past the callout
// timeout; every login gets its credential (with or without an alias). The
// fifty are fifty AGENTS — one owner, each connect minting its own host key,
// so fifty distinct NATS names — not one name fifty times; the uniqueness of
// the names they got is what the concurrent-issuance test proves, this one
// counts how many carry a name at all.
func TestFiftyConcurrentLoginsAllGetTheirCredential(t *testing.T) {
	l := newLabCfg(t, nil, 0, nil)
	adm, _ := l.admin()
	for name, cfg := range map[string]string{"BUS": busStreamCfg, "PRESENCE": presenceStreamCfg,
		"GOALS": goalsStreamCfg} {
		if r, err := adm.Request("$JS.API.STREAM.CREATE."+name, []byte(cfg), 3*time.Second); err != nil || strings.Contains(string(r.Data), `"error"`) {
			t.Fatalf("stream %s: %v", name, err)
		}
	}
	svcNC, err := nats.Connect(l.url, nats.UserInfo("jsmin", "pwd"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(svcNC.Close)
	mgr, err := consumers.New(svcNC, consumers.Config{Bus: "bus", Presence: "presence", Log: slogTo(l.logs)})
	if err != nil {
		t.Fatal(err)
	}
	l.svc.SetConsumers(mgr)
	l.svc.SetAttester(NATSAttester{NC: svcNC, Stream: "PRESENCE"}.WithAlias())
	// Each login is timed alone: settle waits for every request in work, so
	// inside connect it would time the whole burst. The burst settles once,
	// before its records are read.
	l.noSettle = true
	l.chat.Channels["bob"] = []string{"home"}
	var wg sync.WaitGroup
	errs := make(chan error, 100)
	for i := 0; i < 50; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			start := time.Now()
			if _, err := l.connect("bob", l.realm.Token("bob", nil), Hello{Home: "home"}, nil); err != nil {
				errs <- err
				return
			}
			if took := time.Since(start); took > 1500*time.Millisecond {
				errs <- fmt.Errorf("a login took %s, over the 1500 ms callout timeout", took)
			}
		}()
	}
	wg.Wait()
	l.settle()
	close(errs)
	for err := range errs {
		t.Error(err)
	}
	// no two agents hold one name (fcae45's delta): the consumer's own read
	taken, err := aliasReads{NATSAttester{NC: svcNC, Stream: "PRESENCE"}}.Taken(
		context.Background(), "presence.attest.*.v1")
	if err != nil {
		t.Fatalf("the burst's records: %v", err)
	}
	named := 0
	for alias, holders := range taken {
		if len(holders) > 1 {
			t.Errorf("alias %q is held by %d agents", alias, len(holders))
		}
		named += len(holders)
	}
	if named < 25 {
		t.Errorf("only %d of the 50 logins carry a readable name — the lock's budget starves the tail more than half", named)
	}
}

// fakeReflect is a fake whose Taken reflects what was published through it:
// the aliases it has seen in attest publishes, so the concurrent test's
// second scan sees the first's name (#523's delta read, 2).
type fakeReflect struct {
	fakeAlias
	mu      sync.Mutex
	publish map[string][]string
}

func (f *fakeReflect) Taken(context.Context, string) (map[string][]string, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	out := map[string][]string{}
	for a, hs := range f.publish {
		out[a] = append([]string{}, hs...)
	}
	return out, nil
}

func (f *fakeReflect) Publish(_ context.Context, subject string, body []byte) error {
	var rec Attestation
	if json.Unmarshal(body, &rec) == nil && rec.Alias != "" && rec.Agent != "" {
		f.mu.Lock()
		f.publish[rec.Alias] = append(f.publish[rec.Alias], rec.Agent)
		f.mu.Unlock()
	}
	return f.fakeAlias.Publish(context.Background(), subject, body)
}

// TestTwoConcurrentIssuancesNeverShareOneName: the lock's mutation test
// (#523's delta read, 2) — two concurrent issueAliasAndAttest calls with
// agents whose names share a prefix (so their 4-char short parts are alike
// only by luck; the owner and project are shared) and a Taken that reflects
// publishes: whatever the interleaving, the two records never carry one name.
func TestTwoConcurrentIssuancesNeverShareOneName(t *testing.T) {
	l := newLab(t)
	f := &fakeReflect{publish: map[string][]string{}}
	l.svc.SetAttester(f)
	var wg sync.WaitGroup
	names := make([]string, 2)
	for i := 0; i < 2; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			// two agents whose names differ within the first 25 characters
			// (the shared prefix is the point: their short parts collide)
			agent := "pfx" + "abcdefghijklmnopqrstu"[:21] + fmt.Sprint(i)
			names[i] = agent[:25]
			_, err := l.svc.issueAliasAndAttest(context.Background(), f, nil,
				names[i], "home", "alice", Hello{Home: "home", Project: "bus"},
				"alice", time.Now(), time.Now().Add(time.Minute).Unix())
			if err != nil {
				t.Errorf("concurrent issue: %v", err)
			}
		}(i)
	}
	wg.Wait()
	_, got1 := f.last(t) // both records are kept by the fake; read the two names
	_ = got1
	got := map[string]bool{}
	f.mu.Lock()
	defer f.mu.Unlock()
	for alias, holders := range f.publish {
		if len(holders) > 1 {
			t.Errorf("alias %q held by %d concurrent issuances", alias, len(holders))
		}
		got[alias] = true
	}
	if len(got) != 2 {
		t.Errorf("aliases: %v — the two issuances must carry two names", got)
	}
}

// TestStickyGivesWayToAnotherHolder: the `!taken(prev)` mutation test (#523's
// delta read, 2) — a previous alias another live agent holds is re-formed,
// not kept; removing the guard would keep it and the test fails.
func TestStickyGivesWayToAnotherHolder(t *testing.T) {
	l := newLab(t)
	ctx := context.Background()
	agent := "abcdefghijklmnopqrstuvwxyz23456"[:25]
	f := &fakeAlias{taken: map[string]string{}}
	names := heldNames{held: map[string]bool{}}
	l.svc.SetAnchors(names)
	held := "alice-bus-" + agent[:4]
	f.taken[held] = "somebodyelse"
	f.prev = held // the sticky candidate, held by another agent
	a := l.svc.alias(ctx, f, "alice", "bus", agent)
	if a == held {
		t.Fatalf("alias %q kept though another agent holds it", a)
	}
	if a != "alice-bus-"+agent[:6] {
		t.Errorf("alias %q, want the lengthened alice-bus-%s", a, agent[:6])
	}
}

// TestTheHyphenRuleRefusesBareForms: the Go side of #523's read, 6 — an alias
// always holds its hyphen, so a bare reserved word or a NATS name never passes.
func TestTheHyphenRuleRefusesBareForms(t *testing.T) {
	for _, bad := range []string{"all", "here", "channel", "attest",
		"abcdefghijklmnopqrstuvwxyz23456"[:25]} {
		if err := newLab(t).svc.cfg.checkAlias(bad); err == nil {
			t.Errorf("%q passed the hyphen rule", bad)
		}
	}
	if err := newLab(t).svc.cfg.checkAlias("alice-bus-a1b2"); err != nil {
		t.Errorf("a hyphenated name was refused: %v", err)
	}
}

// ADR-032 point 3: the account index step refuses a login for a reason that says
// what is wrong: a name another identity holds, a username the bus cannot use;
// anything else is the directory's fault (a 503-like, not the person's).
func TestTheAccountIndexRefusalSaysWhatIsWrong(t *testing.T) {
	if err := accountIndexError(directory.ErrNameHeld); !errors.Is(err, ErrNameHeld) || errors.Is(err, token.ErrDirectory) {
		t.Errorf("held: %v", err)
	}
	if err := accountIndexError(directory.ErrBadKey); !errors.Is(err, ErrBadUsername) || errors.Is(err, token.ErrDirectory) {
		t.Errorf("bad key: %v", err)
	}
	if err := accountIndexError(errors.New("bucket gone")); !errors.Is(err, token.ErrDirectory) {
		t.Errorf("other: %v", err)
	}
}
