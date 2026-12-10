package reader

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"

	"github.com/dembaca/choirbus/services/bridge/internal/homes"
	"github.com/dembaca/choirbus/services/bridge/internal/inbound"
	"github.com/dembaca/choirbus/services/bridge/internal/mirror"
	"github.com/dembaca/choirbus/services/bridge/internal/presence"
	"github.com/dembaca/choirbus/services/bridge/internal/store"
)

// The bridge's NATS user has exactly the rights the example configuration
// documents: its own named consumers, its own KV bucket, and no publish on the
// bus. This test runs the readers with that user against a real server.
func TestTheDocumentedBridgeRightsSufficeAndNoMore(t *testing.T) {
	dir := t.TempDir()
	conf := filepath.Join(dir, "nats.conf")
	// The example configuration's bridge user, with its placeholders filled for
	// the home this test mirrors. A password user stands in for the nkey: the
	// permissions are what is under test.
	publish, subscribe := documentedBridgeRights(t, "home")
	err := os.WriteFile(conf, []byte(fmt.Sprintf(`
port: -1
host: 127.0.0.1
jetstream { store_dir: %q }
accounts {
  BUS { jetstream: enabled, users: [
    { user: admin, password: pw },
    { user: bridge, password: pw, permissions: {
      publish: [ %s ]
      subscribe: [ %s ]
    } }
  ] }
}
`, filepath.Join(dir, "js"), quoted(publish), quoted(subscribe))), 0o600)
	if err != nil {
		t.Fatal(err)
	}
	opts, err := natsserver.ProcessConfigFile(conf)
	if err != nil {
		t.Fatal(err)
	}
	opts.NoLog, opts.NoSigs = true, true
	srv, err := natsserver.NewServer(opts)
	if err != nil {
		t.Fatal(err)
	}
	go srv.Start()
	if !srv.ReadyForConnections(5 * time.Second) {
		t.Fatal("nats-server not ready")
	}
	t.Cleanup(srv.Shutdown)

	admin, err := nats.Connect(srv.ClientURL(), nats.UserInfo("admin", "pw"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(admin.Close)
	ajs, _ := jetstream.New(admin)
	ctx := context.Background()
	if _, err := ajs.CreateStream(ctx, jetstream.StreamConfig{Name: "BUS", Subjects: []string{"bus.>"},
		NoAck: true, Storage: jetstream.MemoryStorage}); err != nil {
		t.Fatal(err)
	}
	if _, err := ajs.CreateStream(ctx, jetstream.StreamConfig{Name: "PRESENCE", Subjects: []string{"presence.>"},
		NoAck: true, Storage: jetstream.MemoryStorage}); err != nil {
		t.Fatal(err)
	}
	st, err := ajs.Stream(ctx, "BUS")
	if err != nil {
		t.Fatal(err)
	}

	denied := make(chan error, 16)
	// the bridge's own inbox prefix, as connect() sets it: the shared _INBOX.>
	// would read the login service's answers (164534's delta)
	bridgeNC, err := nats.Connect(srv.ClientURL(), nats.UserInfo("bridge", "pw"),
		nats.CustomInboxPrefix("_INBOX_bridge"),
		nats.ErrorHandler(func(_ *nats.Conn, _ *nats.Subscription, err error) { denied <- err }))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(bridgeNC.Close)
	bjs, err := jetstream.New(bridgeNC)
	if err != nil {
		t.Fatal(err)
	}
	// The three ways a broad right would let the bridge read what it must not
	// (164534's cross-model probes): a consumer of its own name with a DM
	// filter, the short create form with a body that names one, and a bucket
	// whose source is a DM filter.
	if err := probe(ctx, func(c context.Context) error {
		_, err := bjs.CreateStream(c, jetstream.StreamConfig{Name: "KV_BUS_BRIDGE",
			Subjects: []string{"$KV.BUS_BRIDGE.>"},
			Sources:  []*jetstream.StreamSource{{Name: "BUS", FilterSubject: "bus.dm.>"}}})
		return err
	}); err == nil {
		t.Fatal("the bridge created a stream that reads the DMs")
	}
	if err := probe(ctx, func(c context.Context) error {
		_, err := bjs.CreateOrUpdateConsumer(c, "BUS", jetstream.ConsumerConfig{
			Name: "evil", FilterSubject: "bus.dm.>", AckPolicy: jetstream.AckNonePolicy})
		return err
	}); err == nil {
		t.Fatal("the bridge created a consumer over the DMs")
	}
	if err := bridgeNC.Publish("$JS.API.CONSUMER.CREATE.BUS.bridge_home",
		[]byte(`{"stream_name":"BUS","config":{"name":"bridge_home","filter_subject":"bus.dm.>"}}`)); err != nil {
		t.Fatal(err)
	}
	_ = bridgeNC.Flush()
	deniedOn(t, denied, "$JS.API.CONSUMER.CREATE.BUS.bridge_home")

	// The operator makes the bucket (direct get off) and the push consumers;
	// the bridge only binds to the bucket and subscribes to what is delivered.
	if err := store.CreateBucket(ctx, ajs); err != nil {
		t.Fatal(err)
	}
	if _, err := ajs.CreateOrUpdateConsumer(ctx, "BUS", jetstream.ConsumerConfig{
		Name: "bridge_home", Durable: "bridge_home",
		FilterSubjects: []string{"bus.ch.home.*", "bus.hu.home.*", "bus.ans.home.*"},
		DeliverSubject: "deliver.bridge.home", DeliverPolicy: jetstream.DeliverNewPolicy,
		AckPolicy: jetstream.AckExplicitPolicy, AckWait: 2 * time.Second, MaxAckPending: 8,
	}); err != nil {
		t.Fatal(err)
	}
	if _, err := ajs.CreateOrUpdateConsumer(ctx, "PRESENCE", jetstream.ConsumerConfig{
		Name: presence.ConsumerName, Durable: presence.ConsumerName, FilterSubject: "presence.*.*",
		DeliverSubject: "deliver.bridge.presence", DeliverPolicy: jetstream.DeliverLastPerSubjectPolicy,
		AckPolicy: jetstream.AckNonePolicy,
	}); err != nil {
		t.Fatal(err)
	}
	kv, err := store.Open(ctx, bridgeNC, "BUS_BRIDGE")
	if err != nil {
		t.Fatalf("the bridge may not bind to its bucket: %v", err)
	}

	s := &sink{got: make(chan [3]string, 4), react: make(chan string, 4)}
	m := &mirror.Mirror{Home: "home", Prefix: "x_", Log: slog.New(slog.NewTextHandler(io.Discard, nil)),
		Sink: s, Store: kv, Links: mirror.LinksNone{}, Owners: noOwners{}, Usernames: noOwners{}, Answers: kv}
	r := &Reader{Home: "home", Deliver: "deliver.bridge.home", Stream: "BUS", Log: m.Log, Mirror: m,
		Store: kv, Prefix: "bus", PropsPrefix: "x_", Ready: make(chan struct{})}
	cancel, done := startWith(t, context.Background(), bridgeNC, r)
	defer cancel()
	if err := admin.Publish("bus.ch.home.agent-a", []byte(`{"v":1,"kind":"post","text":"hello"}`)); err != nil {
		t.Fatal(err)
	}
	_ = admin.Flush()
	select {
	case got := <-s.got:
		if !strings.Contains(got[0], "hello") {
			t.Fatalf("mirror: %+v", got)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("no mirror with the documented rights")
	}
	// RT-6.42 step 14: a person's answer from the console comes through the
	// consumer's third filter and is noted in the ask's thread, with no right
	// beyond the delivery and the ack
	if err := admin.Publish("bus.ans.home.alice", answerBody(1, "go")); err != nil {
		t.Fatal(err)
	}
	_ = admin.Flush()
	select {
	case got := <-s.got:
		if !strings.HasPrefix(got[0], "answered in the console by `alice`: go at ") || got[1] != "mm-n1:home:1" {
			t.Fatalf("the console note: %+v", got)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("no console note with the documented rights")
	}
	// and the check of that third filter reads its home's consumer's info
	// with the documented right, finding all three filters; another
	// consumer's info is refused
	var flog logs
	verdicts := make(chan bool, 1)
	fc := &FilterCheck{Home: "home", Stream: "BUS", Prefix: "bus", Log: slog.New(slog.NewTextHandler(&flog, nil)),
		Missing: func(_ string, missing bool) { verdicts <- missing }}
	fc.Once(ctx, bridgeNC)
	if missing := verdict(t, verdicts); missing || flog.String() != "" {
		t.Fatalf("the filter check with the documented rights: missing %v, log %s", missing, flog.String())
	}
	for _, other := range []string{"$JS.API.CONSUMER.INFO.PRESENCE.bridge_presence"} {
		if err := bridgeNC.Publish(other, nil); err != nil {
			t.Fatal(err)
		}
		_ = bridgeNC.Flush()
		deniedOn(t, denied, other)
	}
	// and its ack lands: the consumer has nothing pending
	deadline := time.Now().Add(3 * time.Second)
	for {
		if pending := consumerPending(t, st, "bridge_home"); pending == 0 {
			break
		} else if time.Now().After(deadline) {
			t.Fatalf("%d messages unacked: the bridge may not ack", pending)
		}
		time.Sleep(20 * time.Millisecond)
	}
	snap := presence.New()
	pr := &presence.Reader{Log: m.Log, Deliver: "deliver.bridge.presence", Into: snap,
		Ready: make(chan struct{})}
	pcancel, pdone := startPresence(t, context.Background(), bridgeNC, pr)
	defer pcancel()
	if err := admin.Publish("presence.alice.agent-a", []byte(`{"v":1,"status":"online","bot":"b1"}`)); err != nil {
		t.Fatal(err)
	}
	_ = admin.Flush()
	deadline = time.Now().Add(3 * time.Second)
	for {
		if _, ok := snap.Get("agent-a"); ok {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("presence not read with the documented rights")
		}
		time.Sleep(20 * time.Millisecond)
	}
	// and the bus is read-only: a publish there is refused
	if err := bridgeNC.Publish("bus.ch.home.agent-b", []byte("x")); err != nil {
		t.Fatal(err)
	}
	_ = bridgeNC.Flush()
	deniedOn(t, denied, "bus.ch.home.agent-b")
	// nor may it answer an ask as a person
	if err := bridgeNC.Publish("bus.ans.home.alice", answerBody(1, "go")); err != nil {
		t.Fatal(err)
	}
	_ = bridgeNC.Flush()
	deniedOn(t, denied, "bus.ans.home.alice")
	// People onto NATS (RT-6.42 steps 4, 7 and 3): a person's event in a home
	// and the home's signal pass, in that home alone, the login service's
	// callout naming each carried home (#318); an agent's post or a DM stays
	// refused; the seen bucket binds; the account records arrive through
	// bridge_accounts, and the bridge's ack lands there.
	if err := bridgeNC.Publish("bus.hu.home.alice", []byte(`{"v":1}`)); err != nil {
		t.Fatal(err)
	}
	if err := bridgeNC.Publish("presence.bridge.home.v1", []byte(`{"v":1}`)); err != nil {
		t.Fatal(err)
	}
	_ = bridgeNC.Flush()
	storedOn(t, ajs, "BUS", "bus.hu.home.alice")
	storedOn(t, ajs, "PRESENCE", "presence.bridge.home.v1")
	if err := bridgeNC.Publish("bus.hu.other.alice", []byte(`{"v":1}`)); err != nil {
		t.Fatal(err)
	}
	_ = bridgeNC.Flush()
	deniedOn(t, denied, "bus.hu.other.alice") // a home it does not carry
	for _, subject := range []string{"bus.ch.other.alice", "bus.dm.alice.bob"} {
		if err := bridgeNC.Publish(subject, []byte("x")); err != nil {
			t.Fatal(err)
		}
		_ = bridgeNC.Flush()
		deniedOn(t, denied, subject)
	}
	if err := store.CreateSeenBucket(ctx, ajs); err != nil {
		t.Fatal(err)
	}
	if _, err := store.OpenSeen(ctx, bridgeNC, "BUS_BRIDGE_SEEN"); err != nil {
		t.Fatalf("the bridge may not bind to its seen bucket: %v", err)
	}
	// the account records: the bridge makes its consumer itself, with only the
	// documented create right; a consumer of another filter is refused
	if err := probe(ctx, func(c context.Context) error {
		_, err := bjs.CreateOrUpdateConsumer(c, "PRESENCE", jetstream.ConsumerConfig{
			Name: "evil", FilterSubject: "presence.attest.*.v1", AckPolicy: jetstream.AckNonePolicy})
		return err
	}); err == nil {
		t.Fatal("the bridge created a consumer of the attestations")
	}
	// nor may it change another consumer through the create API with its filter
	if err := bridgeNC.Publish("$JS.API.CONSUMER.CREATE.PRESENCE.bridge_presence."+inbound.AccountsFilter,
		[]byte(`{"stream_name":"PRESENCE","config":{"name":"bridge_presence","filter_subject":"`+
			inbound.AccountsFilter+`","deliver_subject":"deliver.bridge.x"}}`)); err != nil {
		t.Fatal(err)
	}
	_ = bridgeNC.Flush()
	deniedOn(t, denied, "$JS.API.CONSUMER.CREATE.PRESENCE.bridge_presence.")
	uid := "aaaaaaaaaaaaaaaaaaaaaaaaaa"
	// the binding's proof (#266) comes through the same consumer
	if err := admin.Publish("presence.account.mattermost."+uid+".auth.v1", []byte(`{"v":1,"account":"`+uid+
		`","auth_service":"openid","auth_data":"sub-alice","iat":1}`)); err != nil {
		t.Fatal(err)
	}
	if err := admin.Publish("presence.account.mattermost."+uid+".v1", []byte(`{"v":1,"account":"`+uid+
		`","anchor":"alice","name":"alice","approver":true,"token_iat":1,"iat":1,"exp":2}`)); err != nil {
		t.Fatal(err)
	}
	_ = admin.Flush()
	for round := range 2 { // a start, and a restart within the first one's threshold
		acc := &inbound.Accounts{Log: m.Log, Deliver: "deliver.bridge.accounts", Stream: "PRESENCE",
			Ready: make(chan struct{}), Heartbeat: 100 * time.Millisecond, Inactive: 500 * time.Millisecond}
		actx, acancel := context.WithCancel(ctx)
		go func() { _ = acc.Run(actx, bridgeNC) }()
		<-acc.Ready
		deadline = time.Now().Add(5 * time.Second)
		for acc.Bound(uid, "openid", "sub-alice") != "alice" || !acc.CaughtUp() {
			if time.Now().After(deadline) {
				t.Fatalf("start %d: the account record and its proof with the documented rights: %q", round,
					acc.Bound(uid, "openid", "sub-alice"))
			}
			time.Sleep(20 * time.Millisecond)
		}
		acancel()
	}
	// plan B's switches: its own consumer, deliver all, again at a restart
	if err := admin.Publish("presence.planb.home.v1", []byte(`{"v":1,"channel":"home","pieces":[4]}`)); err != nil {
		t.Fatal(err)
	}
	_ = admin.Flush()
	for round := range 2 {
		sw := &presence.Switches{}
		pbr := &presence.PlanBReader{Log: m.Log, Deliver: "deliver.bridge.planb", Stream: "PRESENCE", Into: sw,
			CaughtUp: make(chan struct{}), Heartbeat: 100 * time.Millisecond, Inactive: 500 * time.Millisecond}
		pctx, pcancel := context.WithCancel(ctx)
		go func() { _ = pbr.Run(pctx, bridgeNC) }()
		select {
		case <-pbr.CaughtUp:
		case <-time.After(10 * time.Second):
			t.Fatalf("start %d: the plan B records were not read with the documented rights", round)
		}
		if !sw.On(4, "home") {
			t.Fatalf("start %d: piece 4 is off", round)
		}
		pcancel()
	}
	// plan B piece 9's crown claims: its own consumer, last per subject, again
	// at a restart
	if err := admin.Publish("presence.crown.home.agent-a", []byte(`{"v":1}`)); err != nil {
		t.Fatal(err)
	}
	_ = admin.Flush()
	for round := range 2 {
		cl := &presence.Claims{}
		cr := &presence.ClaimsReader{Log: m.Log, Deliver: "deliver.bridge.crown", Stream: "PRESENCE", Into: cl,
			CaughtUp: make(chan struct{}), Heartbeat: 100 * time.Millisecond, Inactive: 500 * time.Millisecond}
		cctx, ccancel := context.WithCancel(ctx)
		go func() { _ = cr.Run(cctx, bridgeNC) }()
		select {
		case <-cr.CaughtUp:
		case <-time.After(10 * time.Second):
			t.Fatalf("start %d: the crown claims were not read with the documented rights", round)
		}
		if got := cl.Claimants("home"); len(got) != 1 || got[0] != "agent-a" {
			t.Fatalf("start %d: the claimants with the documented rights: %v", round, got)
		}
		ccancel()
	}
	// The reply subject of a request is not checked against publish
	// permissions (the server refuses only replies to $JS. since 2.15), so the
	// bridge's answers can land on any subject. With direct get off, the answer
	// carries wrapped JSON, not a key's value: noise, never a post or an
	// attestation (164534's cross-model probe).
	if err := bridgeNC.Publish("$KV.BUS_BRIDGE.attack1", []byte(`{"v":1,"kind":"post","text":"forged"}`)); err != nil {
		t.Fatal(err)
	}
	if err := bridgeNC.PublishMsg(&nats.Msg{Subject: "$JS.API.STREAM.MSG.GET.KV_BUS_BRIDGE",
		Reply: "presence.attest.victim.v1",
		Data:  []byte(`{"last_by_subj":"$KV.BUS_BRIDGE.attack1"}`)}); err != nil {
		t.Fatal(err)
	}
	if err := bridgeNC.PublishMsg(&nats.Msg{Subject: "$KV.BUS_BRIDGE.attack2",
		Reply: "presence.attest.victim2.v1",
		Data:  []byte(`{"v":1,"kind":"post","text":"forged"}`)}); err != nil {
		t.Fatal(err)
	}
	_ = bridgeNC.Flush()
	for _, subject := range []string{"presence.attest.victim.v1", "presence.attest.victim2.v1"} {
		body := storedOn(t, ajs, "PRESENCE", subject)
		if _, _, err := presence.Decode(body); err == nil {
			t.Fatalf("%s stored a valid presence: %s", subject, body)
		}
	}
	// The pull is the replay: a pulled message is stored again under its
	// original subject, so a bridge that may pull can re-issue a human's "go".
	// The bridge has no message-next right, and the stream does not grow.
	before, err := st.Info(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if err := bridgeNC.PublishMsg(&nats.Msg{Subject: "$JS.API.CONSUMER.MSG.NEXT.BUS.bridge_home",
		Reply: "bus.ch.home.zz", Data: []byte(`{"batch":10}`)}); err != nil {
		t.Fatal(err)
	}
	_ = bridgeNC.Flush()
	deniedOn(t, denied, "$JS.API.CONSUMER.MSG.NEXT.BUS.bridge_home")
	time.Sleep(200 * time.Millisecond)
	after, err := st.Info(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if after.State.LastSeq != before.State.LastSeq || after.State.Msgs != before.State.Msgs {
		t.Fatalf("a pull replayed the home: %d messages, last seq %d, was %d/%d",
			after.State.Msgs, after.State.LastSeq, before.State.Msgs, before.State.LastSeq)
	}
	// and a direct get is not granted at all
	if err := bridgeNC.Publish("$JS.API.DIRECT.GET.KV_BUS_BRIDGE.$KV.BUS_BRIDGE.attack1", nil); err != nil {
		t.Fatal(err)
	}
	_ = bridgeNC.Flush()
	deniedOn(t, denied, "DIRECT.GET")
	cancel()
	pcancel()
	<-done
	<-pdone
}

// storedOn waits until the stream holds a message on subject and returns it.
func storedOn(t *testing.T, js jetstream.JetStream, stream, subject string) []byte {
	t.Helper()
	st, err := js.Stream(context.Background(), stream)
	if err != nil {
		t.Fatalf("stream %s: %v", stream, err)
	}
	deadline := time.Now().Add(5 * time.Second)
	for {
		info, err := st.Info(context.Background())
		if err != nil {
			t.Fatal(err)
		}
		for seq := info.State.FirstSeq; seq <= info.State.LastSeq; seq++ {
			msg, err := st.GetMsg(context.Background(), seq)
			if err != nil || msg.Subject != subject {
				continue
			}
			return msg.Data
		}
		if time.Now().After(deadline) {
			t.Fatalf("nothing on %s", subject)
		}
		time.Sleep(50 * time.Millisecond)
	}
}

// startWith runs a BUS reader on a given connection, waiting for its
// subscription: a push consumer counts a delivery with no listener as delivered.
func startWith(t *testing.T, ctx context.Context, nc *nats.Conn, r *Reader) (context.CancelFunc, chan error) {
	t.Helper()
	cctx, cancel := context.WithCancel(ctx)
	done := make(chan error, 1)
	go func() {
		done <- r.Run(cctx, nc, func(context.Context) (string, error) { return "chan", nil })
	}()
	select {
	case <-r.Ready:
	case err := <-done:
		t.Fatalf("the reader did not subscribe: %v", err)
	case <-time.After(5 * time.Second):
		t.Fatal("the reader did not subscribe")
	}
	return cancel, done
}

func startPresence(t *testing.T, ctx context.Context, nc *nats.Conn, r *presence.Reader) (context.CancelFunc, chan error) {
	t.Helper()
	cctx, cancel := context.WithCancel(ctx)
	done := make(chan error, 1)
	go func() { done <- r.Run(cctx, nc) }()
	select {
	case <-r.Ready:
	case err := <-done:
		t.Fatalf("the presence reader did not subscribe: %v", err)
	case <-time.After(5 * time.Second):
		t.Fatal("the presence reader did not subscribe")
	}
	return cancel, done
}

// documentedBridgeRights reads the bridge user's publish and subscribe lists
// from the example server configuration, so this test fails when the code and
// the rights the lab is told to grant drift apart.
func documentedBridgeRights(t *testing.T, home string) (publish, subscribe []string) {
	t.Helper()
	// The bridge's rights are its credential's from the login service's callout
	// (#318, RT-6.39 step 7): the fixture its test writes from the code, for the
	// home <HOME>.
	raw, err := os.ReadFile("../../../auth/internal/callout/testdata/bridge_rights.json")
	if err != nil {
		t.Fatalf("the bridge's rights (the login service's callout, #318): %v", err)
	}
	var rights struct{ Publish, Subscribe []string }
	if err := json.Unmarshal(raw, &rights); err != nil {
		t.Fatalf("the bridge's rights: %v", err)
	}
	conf, err := os.ReadFile("../../../auth/nats-server.example.conf")
	if err != nil {
		t.Fatalf("the example configuration: %v", err)
	}
	// the home's consumer the login service makes carries the console's
	// answers too (RT-6.42 step 14), so the bridge notes them
	if !strings.Contains(string(conf), `--filter 'bus.ans.<HOME>.*'`) {
		t.Fatal("the example configuration's bridge_<HOME> has no bus.ans filter")
	}
	publish, subscribe = rights.Publish, rights.Subscribe
	if len(publish) < 5 || len(subscribe) == 0 {
		t.Fatalf("the bridge user's lists: %v / %v", publish, subscribe)
	}
	for _, list := range [][]string{publish, subscribe} {
		for j := range list {
			list[j] = strings.ReplaceAll(list[j], "<HOME>", home)
		}
	}
	// #542: the STATS go on NATS alone, and the bridge copies no STATS home into
	// Mattermost: none of its rights reaches a STATS line or the STATS stream.
	for _, subject := range append(append([]string{}, publish...), subscribe...) {
		for _, stats := range []string{"stats.agent-a", "stats.import.bot", "$JS.API.CONSUMER.CREATE.STATS",
			"$JS.API.CONSUMER.CREATE.STATS.c.stats.agent-a", "$JS.API.STREAM.MSG.GET.STATS",
			"$JS.API.DIRECT.GET.STATS"} {
			if natsserver.SubjectsCollide(subject, stats) {
				t.Fatalf("the bridge's right %q reaches %s", subject, stats)
			}
		}
	}
	// and it stays narrow: no consumer API of its own but the create of its own
	// consumers (each filter fixed), no direct get, no whole-stream publish, no
	// bus subscribe.
	for _, subject := range publish {
		if strings.HasPrefix(subject, "$JS.API.CONSUMER.CREATE") &&
			subject != "$JS.API.CONSUMER.CREATE.PRESENCE."+inbound.AccountsConsumer+"."+inbound.AccountsFilter &&
			subject != "$JS.API.CONSUMER.CREATE.PRESENCE."+presence.PlanBConsumer+"."+presence.PlanBFilter &&
			subject != "$JS.API.CONSUMER.CREATE.PRESENCE."+presence.MembersConsumer+"."+presence.MembersFilter &&
			subject != "$JS.API.CONSUMER.CREATE.PRESENCE."+presence.AttestConsumer+"."+presence.AttestFilter &&
			subject != "$JS.API.CONSUMER.CREATE.PRESENCE."+presence.ClaimsConsumer+"."+presence.ClaimsFilter &&
			subject != "$JS.API.CONSUMER.CREATE.PRESENCE."+homes.Consumer+"."+homes.Filter {
			t.Errorf("the bridge may create consumers by %s", subject)
		}
		// the info of its home's consumer alone, for the filter check (RT-6.42
		// step 14), named per home by the login service's callout (#318)
		if strings.HasPrefix(subject, "$JS.API.CONSUMER.INFO") && subject != "$JS.API.CONSUMER.INFO.BUS.bridge_"+home {
			t.Errorf("the bridge may read consumer info by %s", subject)
		}
		for _, broad := range []string{"$JS.API.CONSUMER.DELETE",
			"$JS.API.CONSUMER.MSG.NEXT", "$JS.API.STREAM.CREATE", "DIRECT.GET"} {
			if strings.Contains(subject, broad) {
				t.Errorf("the bridge may %s: %s", broad, subject)
			}
		}
		if subject == "bus.>" || subject == "presence.>" {
			t.Errorf("the bridge may publish on the bus: %s", subject)
		}
	}
	for _, subject := range subscribe {
		if subject == "bus.>" || subject == "presence.>" || strings.HasPrefix(subject, "bus.") ||
			strings.HasPrefix(subject, "presence.") {
			t.Errorf("the bridge may read the bus directly: %s", subject)
		}
		if subject == "_INBOX.>" {
			t.Error("the bridge may read every inbox: _INBOX.>")
		}
	}
	return publish, subscribe
}

// listIn returns the quoted entries of the first [ ... ] after field.
func listIn(block, field string) []string {
	i := strings.Index(block, field)
	if i < 0 {
		return nil
	}
	rest := block[i+len(field):]
	end := strings.Index(rest, "]")
	if end < 0 {
		return nil
	}
	rest = rest[:end]
	var out []string
	for {
		a := strings.Index(rest, `"`)
		if a < 0 {
			return out
		}
		rest = rest[a+1:]
		b := strings.Index(rest, `"`)
		if b < 0 {
			return out
		}
		out = append(out, rest[:b])
		rest = rest[b+1:]
	}
}

// quoted renders a list as one config line of quoted entries.
func quoted(list []string) string {
	parts := make([]string, len(list))
	for i, v := range list {
		parts[i] = `"` + v + `"`
	}
	return strings.Join(parts, ", ")
}

// probe runs one request that must not reach the server (its right is absent),
// on a context of its own so the timeout of one probe cannot cancel the next.
func probe(ctx context.Context, f func(context.Context) error) error {
	c, cancel := context.WithTimeout(ctx, 3*time.Second)
	defer cancel()
	return f(c)
}

// deniedOn waits for a refusal naming want, skipping refusals of earlier probes.
func deniedOn(t *testing.T, denied chan error, want string) {
	t.Helper()
	deadline := time.After(3 * time.Second)
	for {
		select {
		case err := <-denied:
			if strings.Contains(err.Error(), want) {
				return
			}
		case <-deadline:
			t.Fatalf("no refusal naming %s", want)
		}
	}
}

// consumerPending is how many messages of a named consumer wait for an ack.
func consumerPending(t *testing.T, st jetstream.Stream, name string) int {
	t.Helper()
	lister := st.ListConsumers(context.Background())
	for info := range lister.Info() {
		if info.Name == name {
			return info.NumAckPending
		}
	}
	if err := lister.Err(); err != nil {
		t.Fatal(err)
	}
	t.Fatalf("no consumer %s", name)
	return 0
}
