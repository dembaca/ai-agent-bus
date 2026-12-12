package callout

// RT-6.42 (ADR-016 step 2): the login service's part of people's posts on
// NATS: each agent reads a channel's people through a consumer of its own, the
// presence consumer carries the account records and the bridge's signal, only
// this service may write the account record, and an older token never replaces
// a newer one's.

import (
	"context"
	"encoding/json"
	"slices"
	"strings"
	"testing"
	"time"

	gojwt "github.com/golang-jwt/jwt/v5"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/dembaca/choirbus/services/auth/internal/directory"
	"github.com/dembaca/choirbus/services/auth/internal/testrealm"
	"github.com/dembaca/choirbus/services/auth/internal/token"
)

func filtersOfInfo(ci *nats.ConsumerInfo) []string {
	return append(append([]string{}, ci.Config.FilterSubjects...), ci.Config.FilterSubject)
}

// RT-6.42 step 8: one people consumer per granted channel, beside the
// channel's own, filtered on the people's subjects only: the bridge's
// <bus>.hu and the console's answers <bus>.ans (step 14, issue 285).
func TestEachGrantedChannelGetsAPeopleConsumer(t *testing.T) {
	c := newConsumerLab(t, nil)
	c.setup()
	bob, err := c.login("bob", newHost(), Hello{Home: "home", Guests: []string{"secret"}})
	if err != nil {
		t.Fatal(err)
	}
	for _, ch := range []string{"home", "secret"} {
		ci := c.info("BUS", bob.name+"_hu_"+ch)
		if ci == nil {
			t.Fatalf("no people consumer for %s", ch)
		}
		cfg := ci.Config
		if cfg.FilterSubject != "" || !slices.Equal(cfg.FilterSubjects, []string{"bus.hu." + ch + ".*", "bus.ans." + ch + ".*", "bus.remark." + ch + ".*"}) ||
			cfg.DeliverSubject != "deliver."+bob.name+".hu."+ch || cfg.AckPolicy != nats.AckNonePolicy ||
			cfg.DeliverPolicy != nats.DeliverNewPolicy || cfg.FlowControl || cfg.Heartbeat != 0 ||
			cfg.Metadata["agent"] != bob.name || cfg.Metadata["owner"] != "bob" {
			t.Errorf("%s: %+v", ch, cfg)
		}
		// the channel's own consumer does not read the people
		if f := c.info("BUS", bob.name+"_ch_"+ch).Config.FilterSubject; f != "bus.ch."+ch+".*" {
			t.Errorf("channel consumer filter %s", f)
		}
	}
	if n := len(c.consumersOf(bob)); n != 6 {
		t.Errorf("%d consumers: %v", n, c.consumersOf(bob))
	}
	// The presence consumer adds the anchor records (never the identity records,
	// which are the bridge's alone) and, per granted channel, the bridge's
	// signal; nothing for a channel that is not granted.
	f := strings.Join(filtersOfInfo(c.info("PRESENCE", bob.name+"_presence")), " ")
	for _, want := range []string{"presence.anchor.*.v1", "presence.bridge.home.v1", "presence.bridge.secret.v1"} {
		if !strings.Contains(f, want) {
			t.Errorf("presence filters lack %s: %s", want, f)
		}
	}
	if strings.Contains(f, "presence.identity") {
		t.Errorf("an agent's presence consumer reads the identity records (sub and LDAP id): %s", f)
	}
	if strings.Contains(f, "presence.bridge.*") {
		t.Errorf("presence reads the signal of every channel: %s", f)
	}
}

func TestAPeopleConsumerDeliversOnlyItsChannelsPeople(t *testing.T) {
	c := newConsumerLab(t, nil)
	c.setup()
	bob, err := c.login("bob", newHost(), Hello{Home: "home", Guests: []string{"secret"}})
	if err != nil {
		t.Fatal(err)
	}
	in := c.listen(bob, "deliver."+bob.name+".hu.home", "deliver."+bob.name+".ch.home")
	c.publish("bus.hu.home.alice", "a person")
	c.publish("bus.ch.home.agent-other", "an agent")
	c.publish("bus.hu.other.alice", "a person elsewhere")
	// a person's answer from the console (RT-6.42 step 14, issue 285): the
	// people's deliver subject, under its own stored subject; another home's
	// answer is not this consumer's
	c.publish("bus.ans.home.alice", `{"v":1,"kind":"answer"}`)
	c.publish("bus.ans.other.alice", "an answer elsewhere")
	got := map[string]string{}
	via := map[string]string{}
	for _, m := range take(in, time.Second) {
		got[m.Subject] = string(m.Data) // a push consumer keeps the stored message's subject
		via[m.Subject] = m.Sub.Subject
	}
	if len(got) != 3 || got["bus.hu.home.alice"] != "a person" || got["bus.ch.home.agent-other"] != "an agent" ||
		got["bus.ans.home.alice"] != `{"v":1,"kind":"answer"}` || via["bus.ans.home.alice"] != "deliver."+bob.name+".hu.home" {
		t.Fatalf("got %v via %v", got, via)
	}
}

func TestTheDroppedChannelsPeopleConsumerGoesToo(t *testing.T) {
	c := newConsumerLab(t, nil)
	c.setup()
	host := newHost()
	bob, err := c.login("bob", host, Hello{Home: "home", Guests: []string{"secret"}})
	if err != nil {
		t.Fatal(err)
	}
	c.chat.Channels["bob"] = []string{"home"} // removed from secret
	if _, err := c.login("bob", host, Hello{Home: "home", Guests: []string{"secret"}}); err != nil {
		t.Fatal(err)
	}
	if c.info("BUS", bob.name+"_hu_secret") != nil {
		t.Error("the people consumer of the dropped channel is still there")
	}
	if c.info("BUS", bob.name+"_hu_home") == nil {
		t.Error("the people consumer of the kept channel is gone")
	}
	f := strings.Join(filtersOfInfo(c.info("PRESENCE", bob.name+"_presence")), " ")
	if strings.Contains(f, "bridge.secret") {
		t.Errorf("presence still reads the bridge's signal of secret: %s", f)
	}
}

func TestAByeRemovesThePeopleConsumersToo(t *testing.T) {
	c := newConsumerLab(t, nil)
	c.setup()
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	if err := c.mgr.WatchByes(ctx); err != nil {
		t.Fatal(err)
	}
	bob, err := c.login("bob", newHost(), Hello{Home: "home", Guests: []string{"secret"}})
	if err != nil {
		t.Fatal(err)
	}
	if err := bob.nc.Publish(bob.presence(), []byte(`{"status":"bye"}`)); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "bob's consumers removed by his bye", func() bool { return len(c.consumersOf(bob)) == 0 })
}

// RT-6.42 step 8: a person is vouched for by the bridge's publish right alone.
func TestNoAgentMayPublishIdentityRecordsOrTheBridgesSignal(t *testing.T) {
	c := newConsumerLab(t, nil)
	c.setup()
	bob, err := c.login("bob", newHost(), Hello{Home: "home", Guests: []string{"secret"}})
	if err != nil {
		t.Fatal(err)
	}
	for _, subj := range []string{
		"bus.hu.home.bob", "bus.hu.home." + bob.name, "bus.hu.home.-", "bus.hu.secret.alice",
		// a person's direct message to an agent (plan B piece 10): the bridge carries it,
		// the named agent reads it, nobody writes it
		"bus.hu.dm.bob.alice", "bus.hu.dm.bob.-", "bus.hu.dm.-.alice",
		// a person's answer from the console (issue 285): no agent may write it,
		// under a person's anchor, its owner's or its own name
		"bus.ans.home.alice", "bus.ans.home.bob", "bus.ans.home." + bob.name, "bus.ans.secret.alice",
		"presence.identity.bob.v1", "presence.identity.alice.v1", // the identity records (ADR-032 point 4)
		"presence.anchor.bob.v1", "presence.anchor.alice.v1", // and the hosts' anchor records
		"presence.bridge.home.v1", "presence.bridge.secret.v1",
	} {
		if err := bob.nc.Publish(subj, []byte("{}")); err != nil || !bob.denied(t) {
			t.Errorf("publish on %s was not refused (%v)", subj, err)
		}
	}
}

func accountLab(t *testing.T) (*lab, *fakeAttester, *directory.Store) {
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
	f := &fakeAttester{}
	l.svc.SetAttester(f)
	l.svc.SetAnchors(directory.Anchors{Store: dir})
	return l, f, dir
}

func (f *fakeAttester) records() (out []IdentityRecord) {
	f.mu.Lock()
	defer f.mu.Unlock()
	for _, p := range f.got {
		if strings.Contains(p.subject, ".identity.") {
			var r IdentityRecord
			if err := json.Unmarshal(p.body, &r); err == nil {
				out = append(out, r)
			}
		}
	}
	return out
}

// RT-6.42 step 3, ADR-032 point 4: a login publishes the identity's record:
// its `sub`, its anchor, its LDAP id where the token has one, the approver flag
// of the token, the token's issue time and the credential's expiry; no
// Mattermost in it.
func TestALoginWritesTheIdentityRecord(t *testing.T) {
	l, f, _ := accountLab(t)
	before := time.Now().Unix()
	iat := time.Now().Add(-time.Minute).Unix()
	if _, err := l.connect("alice", l.realm.Token("alice", func(c gojwt.MapClaims) { c["iat"] = iat; c["ldap_id"] = "8d1f" }), Hello{Home: "home"}, nil); err != nil {
		t.Fatal(err)
	}
	var subject, body string
	f.mu.Lock()
	for _, p := range f.got {
		if strings.Contains(p.subject, ".identity.") {
			subject, body = p.subject, string(p.body)
		}
	}
	f.mu.Unlock()
	if subject != "presence.identity.alice.v1" {
		t.Fatalf("subject %q", subject)
	}
	if strings.Contains(body, "mattermost") || strings.Contains(body, "account") {
		t.Errorf("Mattermost in the record: %s", body)
	}
	// The hosts' record carries the anchor and the flag, never the person's sub or LDAP id.
	var host string
	f.mu.Lock()
	for _, p := range f.got {
		if p.subject == "presence.anchor.alice.v1" {
			host = string(p.body)
		}
	}
	f.mu.Unlock()
	var ar AnchorRecord
	dec := json.NewDecoder(strings.NewReader(host))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&ar); err != nil || ar.V != 1 || ar.Anchor != "alice" || !ar.Approver || ar.TokenIat != iat ||
		strings.Contains(host, "sub-alice") || strings.Contains(host, "8d1f") {
		t.Errorf("the hosts' record %q: %+v %v", host, ar, err)
	}
	rs := f.records()
	if len(rs) != 1 {
		t.Fatalf("%d records", len(rs))
	}
	r := rs[0]
	if r.V != 1 || r.Sub != "sub-alice" || r.Anchor != "alice" || r.LDAPID != "8d1f" || !r.Approver || r.TokenIat != iat ||
		r.Iat < before || r.Exp-r.Iat != int64(Lifetime/time.Second) {
		t.Errorf("record %+v", r)
	}
}

// RT-6.42 step 3: the record's Iat is the check time and Exp is Lifetime after
// it, whatever the clock reads again while the credential is encoded (the JWT
// library stamps its own iat then). A clock one second behind the real one
// makes that second read differ every time, so the test needs no luck with a
// second boundary and no sleep (issue 179).
func TestTheIdentityRecordLifetimeDoesNotDependOnASecondBoundary(t *testing.T) {
	l, f, _ := accountLab(t)
	l.svc.now = func() time.Time { return time.Now().Add(-time.Second) }
	if _, err := l.connect("alice", l.realm.Token("alice", nil), Hello{Home: "home"}, nil); err != nil {
		t.Fatal(err)
	}
	rs := f.records()
	if len(rs) != 1 {
		t.Fatalf("%d records", len(rs))
	}
	if r := rs[0]; r.Exp-r.Iat != int64(Lifetime/time.Second) {
		t.Errorf("record %+v: exp-iat %d, want %d", r, r.Exp-r.Iat, int64(Lifetime/time.Second))
	}
}

func TestTheRecordSaysNoApproverWhenTheTokenHasNoGroup(t *testing.T) {
	l, f, _ := accountLab(t)
	if _, err := l.connect("alice", l.realm.Token("alice", func(c gojwt.MapClaims) { c["groups"] = []string{testrealm.MemberGroup} }), Hello{Home: "home"}, nil); err != nil {
		t.Fatal(err)
	}
	if rs := f.records(); len(rs) != 1 || rs[0].Approver {
		t.Errorf("records %+v", rs)
	}
}

// RT-6.42 step 3: an older but still valid token never replaces the newer
// one's record, so it cannot flip the flag back after a removal from the group.
func TestAnOlderTokenNeverReplacesTheRecord(t *testing.T) {
	l, f, dir := accountLab(t)
	now := time.Now().Unix()
	login := func(iat int64, groups bool) {
		t.Helper()
		tok := l.realm.Token("alice", func(c gojwt.MapClaims) {
			c["iat"] = iat
			if !groups {
				c["groups"] = []string{testrealm.MemberGroup} // still a member, no longer an approver
			}
		})
		if _, err := l.connect("alice", tok, Hello{Home: "home"}, nil); err != nil {
			t.Fatal(err)
		}
	}
	login(now-60, true)
	login(now-10, false) // removed from the group since
	login(now-60, true)  // the old token, still valid, replayed
	rs := f.records()
	if len(rs) != 2 || !rs[0].Approver || rs[1].Approver || rs[1].TokenIat != now-10 {
		t.Fatalf("records %+v", rs)
	}
	// The same token again renews the record.
	login(now-10, false)
	if rs := f.records(); len(rs) != 3 || rs[2].Approver {
		t.Fatalf("records %+v", rs)
	}
	// The guard is the directory's: it keeps the newest iat per identity.
	if ok, err := dir.NewestToken(ctx5(t), "sub-alice", now-20, false); err != nil || ok {
		t.Errorf("an older iat passes the guard: %v %v", ok, err)
	}
}

// Without the directory there is no guard, and so no record: an identity record
// could otherwise be replaced by an older token's.
func TestWithoutAGuardNoRecordIsWritten(t *testing.T) {
	l := newLab(t)
	f := &fakeAttester{}
	l.svc.SetAttester(f)
	l.svc.SetAnchors(fixedAnchor("alice"))
	if _, err := l.connect("alice", l.realm.Token("alice", nil), Hello{Home: "home"}, nil); err != nil {
		t.Fatal(err)
	}
	if rs := f.records(); len(rs) != 0 {
		t.Errorf("records %+v", rs)
	}
}

func TestAFailedRecordRefusesTheLoginLikeAFailedAttestation(t *testing.T) {
	l, f, _ := accountLab(t)
	f.failOn = ".identity."
	if _, err := l.connect("alice", l.realm.Token("alice", nil), Hello{Home: "home"}, nil); err == nil {
		t.Fatal("the login passed without its identity record")
	}
}

// gatedAttester blocks the publish of the record with `gate` set until
// `release` closes, and records the order of the records' publishes.
type gatedAttester struct {
	fakeAttester
	gateIat int64
	entered chan struct{}
	release chan struct{}
}

func (g *gatedAttester) Publish(ctx context.Context, subject string, body []byte) error {
	var r IdentityRecord
	if json.Unmarshal(body, &r) == nil && r.TokenIat == g.gateIat && strings.Contains(subject, ".identity.") {
		close(g.entered)
		<-g.release
	}
	return g.fakeAttester.Publish(ctx, subject, body)
}

// RT-6.42 step 3: the guard and the write are one step per identity. An older
// token that passed the guard and is slow to publish does not overwrite the
// newer token's record written meanwhile: the newer login waits for it.
func TestTheGuardAndTheWriteAreOneStepPerIdentity(t *testing.T) {
	l, _, dir := accountLab(t)
	g := &gatedAttester{gateIat: 100, entered: make(chan struct{}), release: make(chan struct{})}
	guard := directory.Anchors{Store: dir}
	yes := true
	rec := func(iat int64) {
		id := token.Identity{Subject: "sub-alice", Owner: "alice", IssuedAt: time.Unix(iat, 0)}
		if _, err := l.svc.identityRecord(ctx5(t), g, guard, id, &yes, "alice", iat, iat+900); err != nil {
			t.Error(err)
		}
	}
	done := make(chan struct{})
	go func() { rec(100); close(done) }()
	<-g.entered
	newer := make(chan struct{})
	go func() { rec(200); close(newer) }()
	select {
	case <-newer:
		t.Fatal("the newer login did not wait for the older one's write")
	case <-time.After(300 * time.Millisecond):
	}
	close(g.release)
	<-done
	<-newer
	rs := g.records()
	if len(rs) != 2 || rs[1].TokenIat != 200 {
		t.Fatalf("the last record is not the newest token's: %+v", rs)
	}
}

// The identity record's subject is the person's, not the agent's: agents of
// one person logging in at once (here against the real stream, which reads
// the record back) are all let in.
func TestSeveralAgentsOfOnePersonLoggingInAtOnceAreAllLetIn(t *testing.T) {
	c := newConsumerLab(t, nil)
	c.setup()
	nc, js := c.lab.admin()
	_ = js
	jsc, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	dir, err := directory.Open(ctx5(t), jsc, "", false)
	if err != nil {
		t.Fatal(err)
	}
	c.lab.svc.SetAnchors(directory.Anchors{Store: dir})
	c.lab.svc.SetAttester(NATSAttester{NC: nc, Stream: "PRESENCE"})
	const n = 6
	errs := make(chan error, n)
	for range n {
		go func() {
			_, err := c.login("bob", newHost(), Hello{Home: "home"})
			errs <- err
		}()
	}
	for range n {
		if err := <-errs; err != nil {
			t.Errorf("a login was refused: %v", err)
		}
	}
	m, err := c.js.GetLastMsg("PRESENCE", "presence.identity.bob.v1")
	if err != nil {
		t.Fatal(err)
	}
	var r IdentityRecord
	if err := json.Unmarshal(m.Data, &r); err != nil || r.Sub != "sub-bob" || r.Anchor != "bob" {
		t.Errorf("record %s: %v", m.Data, err)
	}
}

// guardedAnchor is an anchor that is also a guard that lets every token pass:
// for tests that need a record without the directory's bucket.
type guardedAnchor string

func (g guardedAnchor) Anchor(context.Context, string, string) (string, error) { return string(g), nil }

func (guardedAnchor) NewestToken(context.Context, string, int64, bool) (bool, error) {
	return true, nil
}

func (guardedAnchor) TokenApprover(context.Context, string) (bool, error) { return false, nil }
