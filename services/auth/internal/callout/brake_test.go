package callout

// The emergency brake keyed by the Keycloak identity (#336): a line holds an
// anchor or, as "sub:<sub>", a Keycloak identity, neither of which a rename in
// Keycloak changes (RT-6.39 step 4); the sweep finds the consumers by the same
// keys (RT-6.35 step 5); and the console's login is held as its agents are
// (RT-6.43 step 1).

import (
	"context"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	gojwt "github.com/golang-jwt/jwt/v5"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/dembaca/choirbus/services/auth/internal/consumers"
	"github.com/dembaca/choirbus/services/auth/internal/directory"
	"github.com/dembaca/choirbus/services/auth/internal/testrealm"
	"github.com/dembaca/choirbus/services/auth/internal/token"
)

var brakeTick atomic.Int64

// setBrake writes the brake file with a later modification time each call, as
// an edit gives, even within one tick of the clock.
func setBrake(t *testing.T, path, text string) {
	t.Helper()
	if err := os.WriteFile(path, []byte(text), 0o600); err != nil {
		t.Fatal(err)
	}
	later := time.Now().Add(time.Duration(brakeTick.Add(1)) * time.Minute)
	if err := os.Chtimes(path, later, later); err != nil {
		t.Fatal(err)
	}
}

// byName turns the brake's old key, today's username, on or off for one test.
func byName(t *testing.T, on bool) {
	t.Helper()
	was := holdsByName.Load()
	holdsByName.Store(on)
	t.Cleanup(func() { holdsByName.Store(was) })
}

// RT-6.39 step 4: "sub:" lines compare as they are, other lines as anchors in
// lower case; a line that is neither is reported with its number once per
// reading and holds nobody; a missing file stops everyone.
func TestTheBrakeReadsSubsAndAnchors(t *testing.T) {
	path := filepath.Join(t.TempDir(), "brake")
	setBrake(t, path, "# comment\nsub:0b6f-AB_c=\nAlice  # stolen laptop\nsub:bad key!\nSUB:x\nnot a name!\n\n*nope\n")
	var warned []int
	b := NewBrake(path, func(n int, _ string) { warned = append(warned, n) })
	for range 2 {
		if by := b.Holds("0b6f-AB_c=", "", ""); by != BySub {
			t.Errorf("the sub: %q", by)
		}
	}
	if by := b.Holds("0B6F-ab_c=", "", ""); by != "" {
		t.Errorf("a sub in another case held: %q", by)
	}
	if by := b.Holds("", "ALICE", ""); by != ByAnchor {
		t.Errorf("the anchor: %q", by)
	}
	if !slices.Equal(warned, []int{4, 5, 6, 8}) {
		t.Errorf("warned about lines %v, want 4, 5, 6 and 8, once", warned)
	}
	byName(t, true)
	if by := b.Holds("sub-other", "other", "alice"); by != ByName {
		t.Errorf("today's username, while the old key counts: %q", by)
	}
	byName(t, false)
	if by := b.Holds("sub-other", "other", "alice"); by != "" {
		t.Errorf("today's username held after the old key: %q", by)
	}
	if !b.Keyed() || b.Stopped() != nil {
		t.Errorf("keyed %v, stopped %v", b.Keyed(), b.Stopped())
	}
	if off := NewBrake("", nil); off.Keyed() || off.Holds("x", "x", "x") != "" || off.Stopped() != nil {
		t.Error("a brake without a file holds")
	}
	_ = os.Remove(path)
	if b.Stopped() != ErrStopped || b.Holds("", "", "") != ByAll || !b.Keyed() {
		t.Error("a missing brake file does not stop everyone")
	}
}

// directoryLab is the lab with the channel directory as the app wires it.
func directoryLab(t *testing.T) (*lab, *directory.Store) {
	t.Helper()
	l := newLab(t)
	nc, _ := l.admin()
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	dir, err := directory.Open(ctx5(t), js, "", false)
	if err != nil {
		t.Fatal(err)
	}
	l.svc.SetAnchors(directory.Anchors{Store: dir})
	return l, dir
}

// RT-6.39 step 4: renamed in Keycloak, alice keeps her anchor and her `sub`,
// and the brake holds her by either; her new username holds her only while the
// old key counts, logged as such with the line that keeps holding her.
func TestTheBrakeHoldsAnIdentityAcrossARename(t *testing.T) {
	l, _ := directoryLab(t)
	if _, err := l.connect("alice", l.realm.Token("alice", nil), Hello{Home: "home"}, nil); err != nil {
		t.Fatalf("alice's first login: %v", err)
	}
	l.chat.Users["alice2"] = token.User{Username: "alice2", ID: testrealm.ChatID("alice2"), AuthKnown: true,
		AuthService: token.OpenIDService, AuthData: "sub-alice"}
	l.chat.Channels["alice2"] = []string{"home"}
	renamed := func() error {
		t.Helper()
		// The agent's name hashes the anchor, alice, not the new username.
		_, err := l.connect("alice", l.realm.Token("alice2", func(c gojwt.MapClaims) { c["sub"] = "sub-alice" }),
			Hello{Home: "home"}, nil)
		return err
	}
	if err := renamed(); err != nil {
		t.Fatalf("renamed, without the brake: %v", err)
	}
	byName(t, false)
	for _, c := range []struct{ line, by string }{{"alice\n", ByAnchor}, {"sub:sub-alice\n", BySub}} {
		setBrake(t, l.brake, c.line)
		if renamed() == nil {
			t.Fatalf("%q: the renamed identity connected", c.line)
		}
		if !strings.Contains(l.logs.String(), `"by":"`+c.by+`"`) {
			t.Errorf("%q: no hold by %s in the log", c.line, c.by)
		}
	}
	setBrake(t, l.brake, "alice2\n")
	if err := renamed(); err != nil {
		t.Fatalf("held by the new username after the old key: %v", err)
	}
	byName(t, true)
	if renamed() == nil {
		t.Fatal("not held by today's username while the old key counts")
	}
	logs := l.logs.String()
	if !strings.Contains(logs, "held by the username alone") || !strings.Contains(logs, `"anchor":"alice"`) ||
		!strings.Contains(logs, `"line":"sub:sub-alice"`) {
		t.Errorf("the hold by name alone is not logged with the anchor and the line: %s", logs)
	}
}

// RT-6.39 step 4: a new identity whose free username a line holds is refused
// before anything is written while the old key counts; once it is gone, its
// first anchor is written (the name was free) and then held.
func TestABrakedNewIdentityIsRefusedBeforeAnythingIsWritten(t *testing.T) {
	l, dir := directoryLab(t)
	if err := dir.MarkImported(ctx5(t), time.Now()); err != nil {
		t.Fatal(err)
	}
	for _, n := range []string{"dave", "erin"} {
		l.chat.Users[n] = token.User{Username: n, ID: testrealm.ChatID(n), AuthKnown: true,
			AuthService: token.OpenIDService, AuthData: "sub-" + n}
		l.chat.Channels[n] = []string{"home"}
	}
	setBrake(t, l.brake, "dave\nerin\n")
	byName(t, true)
	if _, err := l.connect("dave", l.realm.Token("dave", nil), Hello{Home: "home"}, nil); err == nil {
		t.Fatal("dave connected")
	}
	if _, _, ok, err := dir.Identity(ctx5(t), "sub-dave"); err != nil || ok {
		t.Fatalf("dave's identity written before the refusal: %v %v", ok, err)
	}
	if !strings.Contains(l.logs.String(), "a new identity, whose first anchor is this name when it is free") {
		t.Errorf("the hold of a new identity by its name does not say so: %s", l.logs.String())
	}
	byName(t, false)
	if _, err := l.connect("erin", l.realm.Token("erin", nil), Hello{Home: "home"}, nil); err == nil {
		t.Fatal("erin connected")
	}
	if id, _, ok, err := dir.Identity(ctx5(t), "sub-erin"); err != nil || !ok || id.Anchor != "erin" {
		t.Fatalf("erin's first anchor %+v %v %v", id, ok, err)
	}
	if !strings.Contains(l.logs.String(), `"by":"anchor","owner":"erin","sub":"sub-erin","anchor":"erin"`) {
		t.Errorf("erin's hold by her first anchor not logged: %s", l.logs.String())
	}
}

// RT-6.35 step 5: an agent's consumers carry its anchor and `sub`, and the
// sweep removes them by either; a consumer made before 0.111.0 carries
// neither and is removed by its owner, also once the old key is gone.
func TestTheBrakeSweepsByIdentity(t *testing.T) {
	c := newConsumerLab(t, func(cfg *consumers.Config) { cfg.BrakeInterval = 50 * time.Millisecond })
	c.setup()
	byName(t, false)
	alice, err := c.login("alice", newHost(), Hello{Home: "home"})
	if err != nil {
		t.Fatal(err)
	}
	bob, err := c.login("bob", newHost(), Hello{Home: "home"})
	if err != nil {
		t.Fatal(err)
	}
	md := c.info("PRESENCE", alice.name+"_presence").Config.Metadata
	if md["anchor"] != "alice" || md["sub"] != "sub-alice" || md["owner"] != "alice" {
		t.Fatalf("alice's presence consumer's metadata %v", md)
	}
	old := "agent-older"
	if _, err := c.js.AddConsumer("BUS", &nats.ConsumerConfig{Durable: old + "_dm", DeliverSubject: "deliver." + old + ".dm",
		AckPolicy: nats.AckNonePolicy, FilterSubject: "bus.dm." + old + ".*",
		Metadata: map[string]string{"agent": old, "owner": "carol"}}); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	c.mgr.WatchBrake(ctx, NewBrake(c.brake, nil))
	setBrake(t, c.brake, "sub:sub-alice\n")
	waitFor(t, "alice's consumers removed by her sub", func() bool { return len(c.consumersOf(alice)) == 0 })
	if len(c.consumersOf(bob)) != 4 || c.info("BUS", old+"_dm") == nil {
		t.Fatal("others' consumers removed")
	}
	setBrake(t, c.brake, "carol\n")
	waitFor(t, "the older consumer removed by its owner", func() bool { return c.info("BUS", old+"_dm") == nil })
	setBrake(t, c.brake, "bob\n")
	waitFor(t, "bob's consumers removed by his anchor", func() bool { return len(c.consumersOf(bob)) == 0 })
	if logs := c.logs.String(); !strings.Contains(logs, `"by":"sub"`) || !strings.Contains(logs, `"by":"anchor"`) {
		t.Errorf("the removals do not say their key: %s", logs)
	}
}

// RT-6.35 step 5: a consumer made before 0.111.0 gets its identity in place at
// the agent's next login, so it keeps its position.
func TestAnOlderConsumerGetsItsIdentityInPlace(t *testing.T) {
	c := newConsumerLab(t, nil)
	c.setup()
	host := newHost()
	pub, _ := host.PublicKey()
	agent := DefaultNamePrefix + name("bob", pub, "")
	durable := agent + "_dm"
	if _, err := c.js.AddConsumer("BUS", &nats.ConsumerConfig{Durable: durable, DeliverSubject: "deliver." + agent + ".dm",
		AckPolicy: nats.AckNonePolicy, DeliverPolicy: nats.DeliverNewPolicy, InactiveThreshold: consumers.DefaultInactiveThreshold,
		FilterSubjects: []string{"bus.dm." + agent + ".*", "bus.hu.dm." + agent + ".*", "bus.relay.dm." + agent + ".*"},
		Metadata:       map[string]string{"agent": agent, "owner": "bob"}}); err != nil {
		t.Fatal(err)
	}
	before := c.info("BUS", durable).Created
	if _, err := c.login("bob", host, Hello{Home: "home"}); err != nil {
		t.Fatal(err)
	}
	ci := c.info("BUS", durable)
	if ci == nil || !ci.Created.Equal(before) || ci.Config.Metadata["anchor"] != "bob" || ci.Config.Metadata["sub"] != "sub-bob" {
		t.Fatalf("consumer %+v (made %v, before %v)", ci, ci.Created, before)
	}
	if !strings.Contains(c.logs.String(), "identity added") {
		t.Errorf("no update in the log: %s", c.logs.String())
	}
	// Another identity is no update in place: the consumer is made anew with bob's. (The
	// presence consumer is updated in place at every login, its metadata with it, as before.)
	cfg := c.info("BUS", durable).Config
	cfg.Metadata = map[string]string{"agent": agent, "owner": "bob", "anchor": "someone", "sub": "sub-someone"}
	if _, err := c.js.UpdateConsumer("BUS", &cfg); err != nil {
		t.Fatal(err)
	}
	before = c.info("BUS", durable).Created
	if _, err := c.login("bob", host, Hello{Home: "home"}); err != nil {
		t.Fatal(err)
	}
	if ci := c.info("BUS", durable); ci == nil || ci.Created.Equal(before) || ci.Config.Metadata["anchor"] != "bob" ||
		ci.Config.Metadata["sub"] != "sub-bob" {
		t.Fatalf("a consumer of another identity kept in place: %+v", ci)
	}
}

// RT-6.43 step 1: the brake holds a person's console login by the `sub` and
// the anchor, and by today's username only while the old key counts; the
// sweep removes the login's consumers.
func TestTheBrakeHoldsAConsoleLogin(t *testing.T) {
	c, _ := personLab(t)
	key := newHost()
	if _, err := c.operator(c.consoleToken("ann", nil), key); err != nil {
		t.Fatal(err)
	}
	pres, stats := consumers.PersonConsumerNames("person-ann~k", loginToken(key))
	md := c.info("PRESENCE", pres).Config.Metadata
	if md["anchor"] != "ann.k" || md["sub"] != "sub-ann" {
		t.Fatalf("the login's presence consumer's metadata %v", md)
	}
	login := func() error {
		t.Helper()
		_, err := c.operator(c.consoleToken("ann", nil), newHost())
		return err
	}
	byName(t, false)
	setBrake(t, c.brake, "ann\n") // her username, not her anchor
	if err := login(); err != nil {
		t.Fatalf("held by the username after the old key: %v", err)
	}
	byName(t, true)
	if login() == nil {
		t.Fatal("not held by today's username while the old key counts")
	}
	if logs := c.logs.String(); !strings.Contains(logs, "held by the username alone") ||
		!strings.Contains(logs, `"anchor":"ann.k","line":"sub:sub-ann"`) {
		t.Errorf("the console's hold by name alone is not logged with the anchor and the line: %s", logs)
	}
	byName(t, false)
	for _, line := range []string{"ann.k\n", "sub:sub-ann\n"} {
		setBrake(t, c.brake, line)
		if login() == nil {
			t.Fatalf("%q: the console logged in", line)
		}
	}
	if err := c.mgr.SweepBrake(ctx5(t), NewBrake(c.brake, nil)); err != nil {
		t.Fatal(err)
	}
	if c.info("PRESENCE", pres) != nil || c.info("STATS", stats) != nil {
		t.Fatal("the held login's consumers stayed")
	}
	if login() == nil {
		t.Fatal("the console logged in after the sweep")
	}
	// A console consumer from before 0.111.0, without an identity: the global stop removes it too.
	older := "person-ann~k_" + loginToken(newHost()) + "_stats"
	if _, err := c.js.AddConsumer("STATS", &nats.ConsumerConfig{Durable: older, DeliverSubject: "deliver.person.x.stats",
		AckPolicy: nats.AckNonePolicy, MemoryStorage: true, InactiveThreshold: consumers.PersonInactiveThreshold,
		Metadata: map[string]string{"person": "person-ann~k", "person_login": "x"}}); err != nil {
		t.Fatal(err)
	}
	setBrake(t, c.brake, "ann.k\nsub:sub-ann\n")
	if err := c.mgr.SweepBrake(ctx5(t), NewBrake(c.brake, nil)); err != nil || c.info("STATS", older) == nil {
		t.Fatalf("an older console consumer swept by a key it does not carry: %v", err)
	}
	setBrake(t, c.brake, "*\n")
	if err := c.mgr.SweepBrake(ctx5(t), NewBrake(c.brake, nil)); err != nil || c.info("STATS", older) != nil {
		t.Fatalf("the global stop left an older console consumer: %v", err)
	}
}
