package callout

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/pem"
	"fmt"
	"math/big"
	"net"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
	"github.com/nats-io/nkeys"

	"github.com/dembaca/choirbus/services/auth/internal/consumers"
	"github.com/dembaca/choirbus/services/auth/internal/directory"
	"github.com/dembaca/choirbus/services/auth/internal/homes"
	"github.com/dembaca/choirbus/services/auth/internal/notices"
	"github.com/dembaca/choirbus/services/auth/internal/testrealm"
)

const exampleConf = "../../nats-server.example.conf"

// selfSigned writes a certificate for 127.0.0.1 and its key, for the example
// configuration's tls block.
func selfSigned(t *testing.T) (certFile, keyFile string) {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	tmpl := &x509.Certificate{
		SerialNumber:          big.NewInt(1),
		Subject:               pkix.Name{CommonName: "example"},
		NotBefore:             time.Now().Add(-time.Minute),
		NotAfter:              time.Now().Add(time.Hour),
		KeyUsage:              x509.KeyUsageDigitalSignature | x509.KeyUsageCertSign,
		ExtKeyUsage:           []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
		IPAddresses:           []net.IP{net.ParseIP("127.0.0.1")},
		IsCA:                  true,
		BasicConstraintsValid: true,
	}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, tmpl, &key.PublicKey, key)
	if err != nil {
		t.Fatal(err)
	}
	keyDER, err := x509.MarshalECPrivateKey(key)
	if err != nil {
		t.Fatal(err)
	}
	dir := t.TempDir()
	certFile, keyFile = filepath.Join(dir, "cert.pem"), filepath.Join(dir, "key.pem")
	if err := os.WriteFile(certFile, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der}), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(keyFile, pem.EncodeToMemory(&pem.Block{Type: "EC PRIVATE KEY", Bytes: keyDER}), 0o600); err != nil {
		t.Fatal(err)
	}
	return certFile, keyFile
}

// exampleKeys are the keys and the certificate exampleConfig fills in.
type exampleKeys struct {
	issuer, xkey, svcUser, jsUser, bridgeUser, metricsUser                      nkeys.KeyPair
	issuerPub, xkeyPub, svcPub, jsPub, bridgePub, metricsPub, certFile, keyFile string
}

// exampleConfig fills the example's placeholders with keys made here and
// parses it as the server does.
func exampleConfig(t *testing.T) (*server.Options, exampleKeys) {
	t.Helper()
	raw, err := os.ReadFile(exampleConf)
	if err != nil {
		t.Fatal(err)
	}
	text := string(raw)
	var k exampleKeys
	k.issuer, _ = nkeys.CreateAccount()
	k.issuerPub, _ = k.issuer.PublicKey()
	k.xkey, _ = nkeys.CreateCurveKeys()
	k.xkeyPub, _ = k.xkey.PublicKey()
	k.svcUser, _ = nkeys.CreateUser()
	k.svcPub, _ = k.svcUser.PublicKey()
	k.jsUser, _ = nkeys.CreateUser()
	k.jsPub, _ = k.jsUser.PublicKey()
	k.bridgeUser, _ = nkeys.CreateUser()
	k.bridgePub, _ = k.bridgeUser.PublicKey()
	k.metricsUser, _ = nkeys.CreateUser()
	k.metricsPub, _ = k.metricsUser.PublicKey()
	k.certFile, k.keyFile = selfSigned(t)
	issuerPub, xkeyPub, svcPub, jsPub, bridgePub, metricsPub := k.issuerPub, k.xkeyPub, k.svcPub, k.jsPub, k.bridgePub, k.metricsPub
	certFile, keyFile := k.certFile, k.keyFile
	for placeholder, value := range map[string]string{
		"<ISSUER_ACCOUNT_PUBLIC_KEY>":   issuerPub,
		"<XKEY_PUBLIC_KEY>":             xkeyPub,
		"<SERVICE_USER_PUBLIC_NKEY>":    svcPub,
		"<JS_USER_PUBLIC_NKEY>":         jsPub,
		"<BRIDGE_USER_PUBLIC_NKEY>":     bridgePub,
		"<CONSOLE_METRICS_PUBLIC_NKEY>": metricsPub,
		"<HOME>":                        "home",
		"<PATH_TO_SERVER_CERT>":         certFile,
		"<PATH_TO_SERVER_KEY>":          keyFile,
		"<PATH_TO_CLIENT_CA>":           certFile,
		"<JETSTREAM_STORE_DIR>":         t.TempDir(),
	} {
		if !strings.Contains(text, placeholder) {
			t.Errorf("the example has no %s", placeholder)
		}
		text = strings.ReplaceAll(text, placeholder, value)
	}
	if m := regexp.MustCompile(`<[A-Z_]+>`).FindString(text); m != "" {
		t.Fatalf("a placeholder this test does not know: %s", m)
	}
	conf := filepath.Join(t.TempDir(), "nats.conf")
	if err := os.WriteFile(conf, []byte(text), 0o600); err != nil {
		t.Fatal(err)
	}
	opts, err := server.ProcessConfigFile(conf)
	if err != nil {
		t.Fatalf("the example does not parse: %v", err)
	}
	return opts, k
}

// restricts says whether a publish or subscribe rule limits its user: an
// allow list without ">", or a deny of every subject (">"). Without one the
// user may publish or subscribe to any subject of its account (#172); an
// allow list holding ">" allows everything, and a deny list of single
// subjects still allows all the rest. An empty publish allow list counts (the
// server then allows no subject, allow_responses aside), an empty subscribe
// allow list does not (the server then builds none).
func restricts(p *server.SubjectPermission, publish bool) bool {
	if p == nil {
		return false
	}
	if !slices.Contains(p.Allow, ">") && (len(p.Allow) > 0 || (publish && p.Allow != nil)) {
		return true
	}
	return slices.Contains(p.Deny, ">")
}

func TestRestricts(t *testing.T) {
	for _, c := range []struct {
		name    string
		p       *server.SubjectPermission
		publish bool
		want    bool
	}{
		{"no rule", nil, true, false},
		{"an allow list", &server.SubjectPermission{Allow: []string{"a.>"}}, true, true},
		{"an allow list with >", &server.SubjectPermission{Allow: []string{"a.>", ">"}}, true, false},
		{"an allow list with > on subscribe", &server.SubjectPermission{Allow: []string{">"}}, false, false},
		{"> allowed but denied", &server.SubjectPermission{Allow: []string{">"}, Deny: []string{">"}}, true, true},
		{"an empty publish allow list", &server.SubjectPermission{Allow: []string{}}, true, true},
		{"an empty subscribe allow list", &server.SubjectPermission{Allow: []string{}}, false, false},
		{"a deny of everything", &server.SubjectPermission{Deny: []string{">"}}, true, true},
		{"a deny of single subjects", &server.SubjectPermission{Deny: []string{"a.b"}}, false, false},
	} {
		if got := restricts(c.p, c.publish); got != c.want {
			t.Errorf("%s (publish %v): %v, want %v", c.name, c.publish, got, c.want)
		}
	}
}

// Every user of the example names what it may publish and what it may
// subscribe to (#172): a user without both may do the other on any subject of
// its account. It covers the nkey users and the users with a password of
// every account (opts.Nkeys, opts.Users) and the leaf node users
// (opts.LeafNode.Users). The single user or token of an authorization,
// leafnodes, websocket or mqtt block has no rules of its own to check, so
// the example may set none. A user added later fails here, not only the
// users the test below pins one by one.
func TestEveryExampleUserHasPublishAndSubscribeRules(t *testing.T) {
	opts, _ := exampleConfig(t)
	if len(opts.Nkeys)+len(opts.Users) == 0 {
		t.Fatal("the example has no users")
	}
	for block, set := range map[string]bool{
		"authorization": opts.Username != "" || opts.Authorization != "",
		"leafnodes":     opts.LeafNode.Username != "" || opts.LeafNode.Nkey != "",
		"websocket":     opts.Websocket.Username != "" || opts.Websocket.Token != "",
		"mqtt":          opts.MQTT.Username != "" || opts.MQTT.Token != "",
	} {
		if set {
			t.Errorf("the %s block sets a single user or token, which has no publish and subscribe rules", block)
		}
	}
	check := func(who string, acc *server.Account, p *server.Permissions) {
		where := "no account"
		if acc != nil {
			where = acc.Name
		}
		if p == nil {
			t.Errorf("%s (%s) has no permissions: it may publish and subscribe to anything", who, where)
			return
		}
		if !restricts(p.Publish, true) {
			t.Errorf("%s (%s) has no publish rule: it may publish anything (%+v)", who, where, p.Publish)
		}
		if !restricts(p.Subscribe, false) {
			t.Errorf("%s (%s) has no subscribe rule: it may subscribe to anything (%+v)", who, where, p.Subscribe)
		}
	}
	for _, u := range opts.Nkeys {
		check("nkey user "+u.Nkey, u.Account, u.Permissions)
	}
	for _, u := range opts.Users {
		check("user "+u.Username, u.Account, u.Permissions)
	}
	for _, u := range opts.LeafNode.Users {
		check("leaf node user "+u.Username, u.Account, u.Permissions)
	}
}

// mayPublish says whether a user with these permissions may publish on
// subj, as the server decides it: an allow list (none: every subject) less
// the deny list.
func mayPublish(p *server.Permissions, subj string) bool {
	if p == nil || p.Publish == nil {
		return true
	}
	match := func(filter string) bool { return server.SubjectMatchesFilter(subj, filter) }
	return (p.Publish.Allow == nil || slices.ContainsFunc(p.Publish.Allow, match)) &&
		!slices.ContainsFunc(p.Publish.Deny, match)
}

// A flow-control reply as nats-server 2.15 names it, $JS.FC.<stream>.<consumer>.<id>,
// and under its feature flag js_ack_fc_v2
// $JS.FC.<domain>.<account hash>.<stream>.<consumer>.<id>: the domain is "_"
// when the server sets none, the account hash eight characters of the
// account name's SHA-256 (accountHash). The two leading wildcards of the
// example's v2 grant stand for those two.
func fcV1(stream string) string { return "$JS.FC." + stream + ".c.Ab3x" }
func fcV2(stream string) string {
	return "$JS.FC._." + accountHash("BUS") + "." + stream + ".c.Ab3x"
}

// accountHash is the server's account hash (getHash in its events.go): the
// first eight bytes of the name's SHA-256, each in base 62.
func accountHash(name string) string {
	const digits = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
	b := sha256.Sum256([]byte(name))
	out := make([]byte, 8)
	for i := range out {
		out[i] = digits[int(b[i]%62)]
	}
	return string(out)
}

// startExample starts a server from the example's options and connects the
// login service's JetStream user; denied gets every asynchronous error.
func startExample(t *testing.T, opts *server.Options, k exampleKeys) (*nats.Conn, chan error) {
	t.Helper()
	opts.Host, opts.Port = "127.0.0.1", -1
	opts.NoLog, opts.NoSigs = true, true
	srv, err := server.NewServer(opts)
	if err != nil {
		t.Fatalf("the server refuses the example: %v", err)
	}
	go srv.Start()
	if !srv.ReadyForConnections(5 * time.Second) {
		t.Fatal("nats-server not ready")
	}
	t.Cleanup(srv.Shutdown)
	denied := make(chan error, 64)
	nc, err := nats.Connect(srv.ClientURL(), nats.RootCAs(k.certFile), nats.TLSHandshakeFirst(),
		nats.Nkey(k.jsPub, func(nonce []byte) ([]byte, error) { return k.jsUser.Sign(nonce) }),
		nats.ErrorHandler(func(_ *nats.Conn, _ *nats.Subscription, err error) { denied <- err }))
	if err != nil {
		t.Fatalf("the JetStream user cannot connect: %v", err)
	}
	t.Cleanup(nc.Close)
	return nc, denied
}

// noViolation fails when the server refused a publish of nc within wait.
func noViolation(t *testing.T, nc *nats.Conn, denied chan error, wait time.Duration) {
	t.Helper()
	if err := nc.Flush(); err != nil {
		t.Fatal(err)
	}
	select {
	case err := <-denied:
		t.Fatalf("the server refused the JetStream user: %v", err)
	case <-time.After(wait):
	}
}

// The login service's JetStream user may answer the flow control of its
// ordered consumers (RT-6.35 step 6: the bye watch on PRESENCE, the key
// listings of the channel directory and of the theft notices), in both of
// the server's forms, and of no other consumer; no other user of the example
// may publish any $JS.FC. subject, no right is wider ($JS.FC.>, $JS.>, >),
// and neither form reaches outside $JS.FC. or another stream. A server
// started from the example refuses a reply on another stream's consumer in
// either form.
func TestOnlyTheLoginServicesJetStreamUserAnswersFlowControl(t *testing.T) {
	opts, k := exampleConfig(t)
	streams := []string{consumers.PresenceStream, "KV_" + directory.DefaultBucket, notices.Stream}
	var want, answered []string
	for _, s := range streams {
		want = append(want, "$JS.FC."+s+".*.*", "$JS.FC.*.*."+s+".*.*")
		answered = append(answered, fcV1(s), fcV2(s))
	}
	// a server with a JetStream domain names it in place of "_"
	answered = append(answered, "$JS.FC.hub."+accountHash("BUS")+".PRESENCE.c.Ab3x")
	refused := []string{"$JS.FC.PRESENCE.bye.Ab3x.more", "$JS.FC.PRESENCE.bye", "$JS.FC.x",
		"$JS.FC._." + accountHash("BUS") + ".PRESENCE.c", "$JS.FC._.PRESENCE.c.Ab3x",
		"$JS.FC._." + accountHash("BUS") + ".PRESENCE.c.Ab3x.more",
		"$JS.ACK.PRESENCE.bye.1.1.1.1.0", "$JS.ACK._." + accountHash("BUS") + ".PRESENCE.bye.1.1.1.1.0",
		"$JS.API._." + accountHash("BUS") + ".PRESENCE.c.Ab3x", "$KV._." + accountHash("BUS") + ".PRESENCE.c.Ab3x"}
	for _, s := range []string{consumers.BusStream, consumers.StatsStream, consumers.GoalsStream, consumers.AskCardsStream, "KV_OTHER"} {
		refused = append(refused, fcV1(s), fcV2(s))
	}
	for _, p := range want {
		for _, outside := range []string{"$JS.ACK.>", "$JS.API.>", "$KV.>", "_INBOX.>"} {
			if server.SubjectsCollide(p, outside) {
				t.Errorf("%s reaches %s", p, outside)
			}
		}
	}
	if len(opts.Users) != 0 {
		t.Errorf("the example has password users, which this test does not read: %d", len(opts.Users))
	}
	for _, u := range opts.Nkeys {
		var fc []string
		if u.Permissions != nil && u.Permissions.Publish != nil {
			for _, a := range u.Permissions.Publish.Allow {
				if server.SubjectsCollide(a, "$JS.FC.>") {
					fc = append(fc, a)
				}
			}
		}
		js := u.Nkey == k.jsPub
		if js && !slices.Equal(fc, want) {
			t.Errorf("the JetStream user's flow-control rights %v, want exactly %v", fc, want)
		}
		if !js && (len(fc) != 0 || slices.ContainsFunc(answered, func(s string) bool { return mayPublish(u.Permissions, s) })) {
			t.Errorf("user %s may answer flow control: %v", u.Nkey, fc)
		}
		for _, s := range answered {
			if js && !mayPublish(u.Permissions, s) {
				t.Errorf("the JetStream user may not publish %s", s)
			}
		}
		for _, s := range refused {
			if mayPublish(u.Permissions, s) {
				t.Errorf("user %s (JetStream user: %v) may publish %s", u.Nkey, js, s)
			}
		}
	}

	// The server agrees: the JetStream user's replies on the three go
	// through in both forms, one on another stream's consumer is a
	// permissions violation in either.
	nc, denied := startExample(t, opts, k)
	for _, s := range answered {
		if err := nc.Publish(s, nil); err != nil {
			t.Fatal(err)
		}
	}
	noViolation(t, nc, denied, 300*time.Millisecond)
	for _, s := range []string{fcV1(consumers.BusStream), fcV2(consumers.BusStream)} {
		if err := nc.Publish(s, nil); err != nil {
			t.Fatal(err)
		}
		_ = nc.Flush()
		select {
		case err := <-denied:
			if !strings.Contains(err.Error(), "Permissions Violation") || !strings.Contains(err.Error(), s) {
				t.Errorf("refused with %v", err)
			}
		case <-time.After(3 * time.Second):
			t.Errorf("a flow-control reply on BUS went through: %s", s)
		}
	}
}

// The v2 grant's wildcard in place of the account hash answers no consumer
// of another account: an account is a subject space of its own, and a
// publish reaches only subscriptions of the publisher's account (none of the
// example's accounts exports or imports $JS.FC.). A listener in BUS sees the
// JetStream user's replies, one in another account sees none, also not those
// that name that account's hash.
func TestAFlowControlReplyStaysInItsAccount(t *testing.T) {
	opts, k := exampleConfig(t)
	var bus *server.Account
	for _, a := range opts.Accounts {
		if a.Name == "BUS" {
			bus = a
		}
	}
	if bus == nil {
		t.Fatal("the example has no account BUS")
	}
	other := server.NewAccount("OTHER")
	opts.Accounts = append(opts.Accounts, other)
	listen := func(name string, acc *server.Account) {
		opts.Users = append(opts.Users, &server.User{Username: name, Password: "pwd", Account: acc,
			Permissions: &server.Permissions{Publish: &server.SubjectPermission{Deny: []string{">"}},
				Subscribe: &server.SubjectPermission{Allow: []string{">"}}}})
		opts.AuthCallout.AuthUsers = append(opts.AuthCallout.AuthUsers, name)
	}
	listen("buslisten", bus)
	listen("otherlisten", other)
	nc, denied := startExample(t, opts, k)
	seen := map[string]chan string{}
	for _, name := range []string{"buslisten", "otherlisten"} {
		c, err := nats.Connect(nc.ConnectedUrl(), nats.RootCAs(k.certFile), nats.TLSHandshakeFirst(), nats.UserInfo(name, "pwd"))
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		t.Cleanup(c.Close)
		ch := make(chan string, 16)
		if _, err := c.Subscribe("$JS.FC.>", func(m *nats.Msg) { ch <- m.Subject }); err != nil {
			t.Fatal(err)
		}
		if err := c.Flush(); err != nil {
			t.Fatal(err)
		}
		seen[name] = ch
	}
	sent := []string{fcV1(consumers.PresenceStream), fcV2(consumers.PresenceStream),
		"$JS.FC._." + accountHash("OTHER") + ".PRESENCE.c.Ab3x"}
	for _, s := range sent {
		if err := nc.Publish(s, nil); err != nil {
			t.Fatal(err)
		}
	}
	noViolation(t, nc, denied, 300*time.Millisecond)
	for range sent {
		select {
		case <-seen["buslisten"]:
		case <-time.After(3 * time.Second):
			t.Fatal("the listener in BUS missed a reply")
		}
	}
	select {
	case s := <-seen["otherlisten"]:
		t.Errorf("a reply of BUS reached the account OTHER: %s", s)
	case <-time.After(300 * time.Millisecond):
	}
}

// The login service's ordered consumers run through a server started from
// the example as its JetStream user (RT-6.35 step 6): one like the bye
// watch's on PRESENCE over 1.5 MiB, and the channel directory's key listing
// over 30,000 keys, each delivered whole and without a permissions
// violation; once in the flow-control form nats-server 2.15 uses and once
// with its feature flag js_ack_fc_v2. Without the rights the server asks for
// flow control, refuses the reply, and the consumer stalls (the listing
// comes back short with no error).
func TestTheLoginServicesOrderedConsumersRunWithTheExamplesRights(t *testing.T) {
	for _, v2 := range []bool{false, true} {
		t.Run(fmt.Sprintf("js_ack_fc_v2=%v", v2), func(t *testing.T) {
			opts, k := exampleConfig(t)
			opts.FeatureFlags = map[string]bool{server.FeatureFlagJsAckFormatV2: v2}
			nc, denied := startExample(t, opts, k)
			mgr, err := consumers.New(nc, consumers.Config{Bus: "bus", Presence: "presence", Log: slogTo(&syncBuffer{})})
			if err != nil {
				t.Fatal(err)
			}
			if err := mgr.EnsureStreams(ctx5(t)); err != nil {
				t.Fatalf("EnsureStreams: %v", err)
			}
			orderedOnPresence(t, nc, denied)
			keysOfTheDirectory(t, nc, denied)
		})
	}
}

// orderedOnPresence reads 1.5 MiB of presence records through an ordered
// consumer, as the bye watch (Manager.WatchByes) reads PRESENCE, and is slow
// at the first message so the server's window fills and it asks for flow
// control.
func orderedOnPresence(t *testing.T, nc *nats.Conn, denied chan error) {
	t.Helper()
	const records = 1536
	js, err := nc.JetStream()
	if err != nil {
		t.Fatal(err)
	}
	// PRESENCE is made with no_ack: plain publishes, then its count.
	payload := []byte(strings.Repeat("x", 1024))
	for i := range records {
		if err := nc.Publish(fmt.Sprintf("presence.person.p%d.v1", i), payload); err != nil {
			t.Fatal(err)
		}
	}
	if err := nc.Flush(); err != nil {
		t.Fatal(err)
	}
	for wait := time.Now().Add(30 * time.Second); ; time.Sleep(50 * time.Millisecond) {
		si, err := js.StreamInfo(consumers.PresenceStream)
		if err != nil {
			t.Fatal(err)
		}
		if si.State.Msgs >= records {
			break
		}
		if time.Now().After(wait) {
			t.Fatalf("PRESENCE holds %d of %d records", si.State.Msgs, records)
		}
	}
	got := make(chan struct{}, records)
	first := true
	sub, err := js.Subscribe("presence.person.*.v1", func(*nats.Msg) {
		if first {
			first = false
			time.Sleep(500 * time.Millisecond)
		}
		got <- struct{}{}
	}, nats.BindStream(consumers.PresenceStream), nats.OrderedConsumer(), nats.DeliverAll())
	if err != nil {
		t.Fatalf("the ordered consumer: %v", err)
	}
	defer func() { _ = sub.Unsubscribe() }()
	deadline := time.After(60 * time.Second)
	for n := 0; n < records; n++ {
		select {
		case <-got:
		case err := <-denied:
			t.Fatalf("after %d of %d records: %v", n, records, err)
		case <-deadline:
			t.Fatalf("the ordered consumer stalled after %d of %d records", n, records)
		}
	}
	noViolation(t, nc, denied, 100*time.Millisecond)
}

// storeAll publishes n messages to JetStream in batches of 256 and waits
// for every acknowledgement.
func storeAll(t *testing.T, js nats.JetStreamContext, n int, msg func(int) (string, []byte)) {
	t.Helper()
	for i := 0; i < n; {
		for end := min(i+256, n); i < end; i++ {
			subj, data := msg(i)
			if _, err := js.PublishAsync(subj, data); err != nil {
				t.Fatal(err)
			}
		}
		select {
		case <-js.PublishAsyncComplete():
		case <-time.After(30 * time.Second):
			t.Fatalf("not stored after %d of %d messages", i, n)
		}
	}
}

// keysOfTheDirectory lists 30,000 keys of the channel directory's bucket
// with kv.Keys, an ordered consumer, as the directory's pending listing does.
func keysOfTheDirectory(t *testing.T, nc *nats.Conn, denied chan error) {
	t.Helper()
	const keys = 30000
	njs, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := directory.Open(ctx5(t), njs, "", false); err != nil {
		t.Fatalf("directory: %v", err)
	}
	js, err := nc.JetStream()
	if err != nil {
		t.Fatal(err)
	}
	storeAll(t, js, keys, func(i int) (string, []byte) {
		return fmt.Sprintf("$KV.%s.k%d", directory.DefaultBucket, i), []byte("1")
	})
	kv, err := njs.KeyValue(ctx5(t), directory.DefaultBucket)
	if err != nil {
		t.Fatal(err)
	}
	// Without the right the listing stalls until its context ends and then
	// comes back short with no error; the refused reply shows first.
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()
	type listing struct {
		keys []string
		err  error
	}
	done := make(chan listing, 1)
	go func() { l, err := kv.Keys(ctx); done <- listing{l, err} }()
	select {
	case err := <-denied:
		t.Fatalf("the directory's key listing: %v", err)
	case l := <-done:
		if l.err != nil {
			t.Fatalf("Keys: %v", l.err)
		}
		if len(l.keys) != keys {
			t.Fatalf("Keys listed %d of %d", len(l.keys), keys)
		}
	}
	noViolation(t, nc, denied, 100*time.Millisecond)
}

// The example configuration in services/auth carries no key, and with its
// placeholders filled a server starts from it: the callout is set as the
// README says, and the JetStream user has exactly the documented minimal
// rights and can make the streams with them.
func TestTheExampleServerConfiguration(t *testing.T) {
	raw, err := os.ReadFile(exampleConf)
	if err != nil {
		t.Fatal(err)
	}
	text := string(raw)
	// No nkey (public or seed) and nothing that looks like a password.
	if m := regexp.MustCompile(`\b[A-Z2-7]{56,}\b`).FindString(text); m != "" {
		t.Fatalf("the example holds a key: %s", m)
	}
	if regexp.MustCompile(`(?i)\b(password|token|seed)\s*[:=]`).MatchString(text) {
		t.Fatal("the example sets a password, token or seed")
	}
	opts, k := exampleConfig(t)
	issuerPub, xkeyPub, svcPub, jsPub, bridgePub, metricsPub := k.issuerPub, k.xkeyPub, k.svcPub, k.jsPub, k.bridgePub, k.metricsPub
	jsUser, certFile := k.jsUser, k.certFile

	co := opts.AuthCallout
	if co == nil {
		t.Fatal("no auth_callout")
	}
	if co.Issuer != issuerPub || co.Account != "AUTH" || co.XKey != xkeyPub {
		t.Errorf("auth_callout: %+v", co)
	}
	if want := []string{svcPub, jsPub, bridgePub, metricsPub}; !slices.Equal(co.AuthUsers, want) {
		t.Errorf("auth_users %v, want the login service's two users, the bridge's and the metrics service's", co.AuthUsers)
	}
	if opts.TLSConfig == nil {
		t.Error("no tls")
	}
	if !opts.TLSHandshakeFirst || opts.TLSHandshakeFirstFallback != 0 {
		t.Errorf("tls: handshake_first %v (fallback %v), want true without fallback",
			opts.TLSHandshakeFirst, opts.TLSHandshakeFirstFallback)
	}
	if len(opts.Users) != 0 {
		t.Errorf("%d users with a password", len(opts.Users))
	}
	if len(opts.Nkeys) != 4 {
		t.Fatalf("%d nkey users, want the login service's two, the bridge's and the metrics service's", len(opts.Nkeys))
	}
	for _, u := range opts.Nkeys {
		switch u.Nkey {
		case svcPub:
			if u.Account == nil || u.Account.Name != "AUTH" {
				t.Errorf("the callout's user is not in AUTH: %+v", u.Account)
			}
			// The requests, and one answer to each on the reply subject the
			// server set (allow_responses); nothing else (#172).
			p := u.Permissions
			if p == nil || p.Publish == nil || p.Subscribe == nil || p.Response == nil {
				t.Fatalf("the callout's user lacks rights: %+v", p)
			}
			if len(p.Publish.Allow) != 0 || !slices.Equal(p.Publish.Deny, []string{">"}) {
				t.Errorf("the callout's user publishes %v (deny %v), want nothing but answers",
					p.Publish.Allow, p.Publish.Deny)
			}
			if !slices.Equal(p.Subscribe.Allow, []string{Subject}) || len(p.Subscribe.Deny) != 0 {
				t.Errorf("the callout's user subscribes to %v (deny %v), want %s", p.Subscribe.Allow, p.Subscribe.Deny, Subject)
			}
			if want := (server.ResponsePermission{MaxMsgs: 1, Expires: 2 * time.Minute}); *p.Response != want {
				t.Errorf("the callout's user answers %+v, want %+v", *p.Response, want)
			}
		case bridgePub:
			if u.Account == nil || u.Account.Name != "BUS" {
				t.Errorf("the bridge's user is not in BUS: %+v", u.Account)
			}
			// Read-only on the bus, its own consumers and its bucket, which the
			// operator makes: it may create no stream (a source would read what
			// it must not), and no consumer but its own.
			pub := strings.Join(u.Permissions.Publish.Allow, " ")
			for _, want := range []string{"$JS.ACK.BUS.*.>",
				// its homes' consumers' filters, checked for bus.ans (RT-6.42 step 14)
				"$JS.API.CONSUMER.INFO.BUS.*",
				"$JS.ACK.PRESENCE.bridge_presence.>", "$KV.BUS_BRIDGE.>",
				"$JS.API.STREAM.MSG.GET.KV_BUS_BRIDGE",
				// people onto NATS (RT-6.42)
				"bus.hu.*.*", "bus.hu.dm.*.*", "presence.bridge.*.v1", "presence.bot.*.v1",
				// a new home's chat id, reported to the login service, and a
				// bound home's people, asked of it (#318)
				"bridge.chatid.mattermost.*", "bridge.members.mattermost.*",
				// the DM relay's replies (#460, RT-6.47)
				"bus.relay.dm.*.*",
				// the crown claims, its own consumer (plan B piece 9, RT-6.38)
				"$JS.API.CONSUMER.CREATE.PRESENCE.bridge_crown.presence.crown.*.*",
				"$JS.API.CONSUMER.CREATE.PRESENCE.bridge_accounts.presence.account.mattermost.>",
				// plan B's switches per channel, its own consumer (RT-6.39 step 5)
				"$JS.API.CONSUMER.CREATE.PRESENCE.bridge_planb.presence.planb.*.v1",
				// the memberships the history read checks, its own consumer
				// (RT-6.37, RT-6.42 step 11)
				"$JS.API.CONSUMER.CREATE.PRESENCE.bridge_members.presence.member.*.*",
				// the attestations the permission DMs check, its own consumer
				// (plan B piece 10, RT-6.13)
				"$JS.API.CONSUMER.CREATE.PRESENCE.bridge_attest.presence.attest.*.v1",
				// the home records, its own consumer (#318, ADR-023 point 4)
				"$JS.API.CONSUMER.CREATE.PRESENCE.bridge_homes.presence.home.*.v1",
				"$KV.BUS_BRIDGE_SEEN.>",
				"$JS.API.STREAM.INFO.KV_BUS_BRIDGE_SEEN", "$JS.API.STREAM.MSG.GET.KV_BUS_BRIDGE_SEEN",
				// the bridge's own slash command records (issue #151 step 3),
				// which only it writes: no stream create, no direct get.
				"$JS.API.STREAM.INFO.KV_BUS_BRIDGE_RECORDS",
				"$JS.API.STREAM.MSG.GET.KV_BUS_BRIDGE_RECORDS", "$KV.BUS_BRIDGE_RECORDS.>",
				// the request scaffold (ADR-014 phase 5): the answer goes to
				// deliver.<agent>.req.<request id>, and nowhere else on deliver
				"deliver.*.req.*",
				// its two requests to the login service (#318)
				homes.MembersSubject + ".*", homes.ChatIDSubject + ".*"} {
				if !strings.Contains(pub, want) {
					t.Errorf("the bridge's rights lack %s: %+v", want, u.Permissions.Publish.Allow)
				}
			}
			// Its rights on the bus itself, exactly: the people's subjects of the
			// homes (a wildcard until the callout issues them per home, #318), a
			// person's DM to one agent and the DM relay's replies (#460, RT-6.47),
			// none wider (no bus.relay.>, no bus.dm.>, no bus.ch, no bus.>).
			var busRights []string
			for _, r := range u.Permissions.Publish.Allow {
				if strings.HasPrefix(r, "bus.") {
					busRights = append(busRights, r)
				}
			}
			slices.Sort(busRights)
			if want := []string{"bus.hu.*.*", "bus.hu.dm.*.*", "bus.relay.dm.*.*"}; !slices.Equal(busRights, want) {
				t.Errorf("the bridge's rights on the bus are %v, want exactly %v", busRights, want)
			}
			// The request answer's subject, exactly once (ADR-014 phase 5).
			if n := strings.Count(pub, "deliver.*.req.*"); n != 1 {
				t.Errorf("the bridge's request answer right appears %d times: %+v", n, u.Permissions.Publish.Allow)
			}
			// The records bucket's three rights, each exactly once: read, write,
			// and no stream create or direct get (issue #151 step 3).
			for _, want := range []string{"$JS.API.STREAM.INFO.KV_BUS_BRIDGE_RECORDS",
				"$JS.API.STREAM.MSG.GET.KV_BUS_BRIDGE_RECORDS", "$KV.BUS_BRIDGE_RECORDS.>"} {
				if n := strings.Count(pub, want); n != 1 {
					t.Errorf("the bridge's records right %s appears %d times: %+v", want, n, u.Permissions.Publish.Allow)
				}
			}
			// no direct get (its answer carries a key's value onto a reply
			// subject the server does not check), no stream create, and no
			// stream info (its subjects filter lists who writes DMs to whom)
			for _, unwanted := range []string{"bus.>", "$JS.API.STREAM.CREATE",
				"DIRECT.GET", "$JS.API.STREAM.INFO.BUS", "$JS.API.STREAM.INFO.PRESENCE",
				"$JS.API.CONSUMER.DELETE", "$JS.API.CONSUMER.MSG.NEXT",
				"$JS.API.STREAM.MSG.GET.PRESENCE"} {
				if strings.Contains(pub, unwanted) {
					t.Errorf("the bridge may %s: %+v", unwanted, u.Permissions.Publish.Allow)
				}
			}
			// one consumer create, its filter fixed in the subject (RT-6.42)
			for _, subject := range u.Permissions.Publish.Allow {
				if strings.HasPrefix(subject, "$JS.API.CONSUMER.CREATE") &&
					subject != "$JS.API.CONSUMER.CREATE.PRESENCE.bridge_crown.presence.crown.*.*" &&
					subject != "$JS.API.CONSUMER.CREATE.PRESENCE.bridge_accounts.presence.account.mattermost.>" &&
					subject != "$JS.API.CONSUMER.CREATE.PRESENCE.bridge_planb.presence.planb.*.v1" &&
					subject != "$JS.API.CONSUMER.CREATE.PRESENCE.bridge_members.presence.member.*.*" &&
					subject != "$JS.API.CONSUMER.CREATE.PRESENCE.bridge_attest.presence.attest.*.v1" &&
					subject != "$JS.API.CONSUMER.CREATE.PRESENCE.bridge_homes.presence.home.*.v1" {
					t.Errorf("the bridge may create consumers by %s", subject)
				}
			}
			sub := strings.Join(u.Permissions.Subscribe.Allow, " ")
			if !strings.Contains(sub, "_INBOX_bridge.>") || !strings.Contains(sub, "deliver.bridge.>") ||
				!strings.Contains(sub, "req.>") ||
				strings.Contains(sub, "_INBOX.>") ||
				strings.Contains(sub, "bus.>") || strings.Contains(sub, "presence.>") {
				t.Errorf("the bridge subscribes to %q", sub)
			}
		case metricsPub:
			if u.Account == nil || u.Account.Name != "BUS" {
				t.Errorf("the metrics user is not in BUS: %+v", u.Account)
			}
			// The subscribe-only narrowing, pinned (a NATS permissions
			// block without publish means allow-all publish): the seed's
			// holder may publish nothing, subscribe exactly the two
			// deliver subjects (#158, the probe in #168's review).
			if u.Permissions == nil || len(u.Permissions.Publish.Allow) != 0 {
				t.Error("the metrics user may publish")
			}
			deny := false
			for _, d := range u.Permissions.Publish.Deny {
				deny = deny || d == ">"
			}
			if !deny {
				t.Error("the metrics user's deny-all publish is missing")
			}
			if want := []string{"deliver.metrics.presence", "deliver.metrics.stats"}; len(u.Permissions.Subscribe.Allow) != 2 || u.Permissions.Subscribe.Allow[0] != want[0] || u.Permissions.Subscribe.Allow[1] != want[1] {
				t.Errorf("the metrics user's subscribe subjects: %v", u.Permissions.Subscribe.Allow)
			}
		case jsPub:
			if u.Account == nil || u.Account.Name != "BUS" {
				t.Errorf("the JetStream user is not in BUS: %+v", u.Account)
			}
			// The rights services/auth/README.md documents, and the ones
			// TestTheDocumentedMinimalRightsSuffice runs the manager with.
			var pub []string
			for _, s := range []string{consumers.BusStream, consumers.PresenceStream} {
				pub = append(pub, "$JS.API.STREAM.CREATE."+s, "$JS.API.STREAM.INFO."+s,
					"$JS.API.CONSUMER.*."+s, "$JS.API.CONSUMER.*."+s+".>")
				if s == consumers.PresenceStream {
					// the bye watch's ordered consumer answers flow control
					pub = append(pub, "$JS.FC."+s+".*.*", "$JS.FC.*.*."+s+".*.*")
				}
			}
			pub = append(pub, "$JS.API.STREAM.CREATE."+consumers.StatsStream, "$JS.API.STREAM.INFO."+consumers.StatsStream,
				// the STATS history (RT-6.45): the in-place update and the import
				"$JS.API.STREAM.UPDATE."+consumers.StatsStream, consumers.DefaultStatsPrefix+"."+consumers.ImportToken+".*")
			// the operators' consumers on STATS (RT-6.43)
			pub = append(pub, "$JS.API.CONSUMER.*."+consumers.StatsStream, "$JS.API.CONSUMER.*."+consumers.StatsStream+".>")
			// the homes' goal records (RT-6.46), which the bridge writes, and
			// the agents' consumers on them
			pub = append(pub, "$JS.API.STREAM.CREATE."+consumers.GoalsStream, "$JS.API.STREAM.INFO."+consumers.GoalsStream,
				"$JS.API.CONSUMER.*."+consumers.GoalsStream, "$JS.API.CONSUMER.*."+consumers.GoalsStream+".>")
			// the ask cards (#667), which the agents write, and each console
			// login's consumer on them
			pub = append(pub, "$JS.API.STREAM.CREATE."+consumers.AskCardsStream, "$JS.API.STREAM.INFO."+consumers.AskCardsStream,
				"$JS.API.CONSUMER.*."+consumers.AskCardsStream, "$JS.API.CONSUMER.*."+consumers.AskCardsStream+".>",
				"presence.person.*.v1")
			kv := "KV_" + directory.DefaultBucket
			pub = append(pub, "$JS.API.INFO", "$JS.API.STREAM.CREATE."+kv, "$JS.API.STREAM.INFO."+kv,
				"$JS.API.DIRECT.GET."+kv+".>", "$KV."+directory.DefaultBucket+".>",
				// the directory's key listings: an ordered consumer, made and removed
				"$JS.API.CONSUMER.CREATE."+kv+".>", "$JS.API.CONSUMER.DELETE."+kv+".*", "$JS.FC."+kv+".*.*", "$JS.FC.*.*."+kv+".*.*",
				"$JS.API.STREAM.MSG.GET.PRESENCE", "presence.attest.*.v1", "presence.notice.*.*.v1",
				"presence.account.mattermost.*.v1", "presence.account.mattermost.*.auth.v1",
				// plan B's switches per channel (RT-6.39 step 5)
				"presence.planb.*.v1",
				// each agent's channel record (RT-6.39 step 6)
				"presence.directory.*.v1",
				// each agent's home state record (RT-6.50 step 8), each channel's
				// home record for the bridge (#318) and the answers to the
				// bridge's requests, in its own inbox
				"presence.homestate.*.v1", "presence.home.*.v1", "_INBOX_bridge.>",
				// the theft notices for the console (RT-6.34): their bucket and
				// each console login's consumer on it
				"$JS.API.STREAM.CREATE."+notices.Stream, "$JS.API.STREAM.INFO."+notices.Stream,
				"$JS.API.DIRECT.GET."+notices.Stream+".>", "$KV."+notices.Bucket+".>",
				"$JS.API.CONSUMER.*."+notices.Stream, "$JS.API.CONSUMER.*."+notices.Stream+".>",
				// the listing that keeps an owner under the cap, an ordered consumer
				"$JS.FC."+notices.Stream+".*.*", "$JS.FC.*.*."+notices.Stream+".*.*")
			p := u.Permissions
			if p == nil || p.Publish == nil || p.Subscribe == nil {
				t.Fatalf("the JetStream user has no permissions: %+v", p)
			}
			if !slices.Equal(p.Publish.Allow, pub) || len(p.Publish.Deny) != 0 {
				t.Errorf("publish %v (deny %v), want %v", p.Publish.Allow, p.Publish.Deny, pub)
			}
			// the replies, the owners' confirmations (RT-6.34) and the bridge's
			// two requests (#318)
			if !slices.Equal(p.Subscribe.Allow, []string{"_INBOX.>", notices.ConfirmPrefix + ".*.*",
				homes.MembersSubject + ".*", homes.ChatIDSubject + ".*"}) || len(p.Subscribe.Deny) != 0 {
				t.Errorf("subscribe %v (deny %v)", p.Subscribe.Allow, p.Subscribe.Deny)
			}
		default:
			t.Errorf("an unexpected user %s", u.Nkey)
		}
	}

	// A server takes it: the callout's account and users exist, JetStream is
	// on in the tenant's account only, and the JetStream user makes both
	// streams over TLS.
	opts.Host, opts.Port = "127.0.0.1", -1
	opts.NoLog, opts.NoSigs = true, true
	srv, err := server.NewServer(opts)
	if err != nil {
		t.Fatalf("the server refuses the example: %v", err)
	}
	go srv.Start()
	if !srv.ReadyForConnections(5 * time.Second) {
		t.Fatal("nats-server not ready")
	}
	t.Cleanup(srv.Shutdown)
	for name, want := range map[string]bool{"BUS": true, "AUTH": false} {
		acc, err := srv.LookupAccount(name)
		if err != nil {
			t.Fatalf("account %s: %v", name, err)
		}
		if acc.JetStreamEnabled() != want {
			t.Errorf("JetStream in %s: %v, want %v", name, acc.JetStreamEnabled(), want)
		}
	}
	nc, err := nats.Connect(srv.ClientURL(), nats.RootCAs(certFile), nats.TLSHandshakeFirst(),
		nats.Nkey(jsPub, func(nonce []byte) ([]byte, error) { return jsUser.Sign(nonce) }))
	if err != nil {
		t.Fatalf("the JetStream user cannot connect: %v", err)
	}
	t.Cleanup(nc.Close)
	logs := &syncBuffer{}
	mgr, err := consumers.New(nc, consumers.Config{Bus: "bus", Presence: "presence", Log: slogTo(logs)})
	if err != nil {
		t.Fatal(err)
	}
	if err := mgr.EnsureStreams(ctx5(t)); err != nil {
		t.Fatalf("EnsureStreams: %v", err)
	}
	// The STATS stream (RT-6.43) is made with the example's rights, and found
	// again at the next start.
	if err := mgr.EnsureStreams(ctx5(t)); err != nil {
		t.Fatalf("EnsureStreams on existing streams: %v", err)
	}
	if _, err := nc.Request("$JS.API.STREAM.INFO."+consumers.StatsStream, nil, 2*time.Second); err != nil {
		t.Fatalf("STATS: %v", err)
	}
	// The STATS history (RT-6.45): the update, an imported line and the
	// import's reading, with the example's rights.
	stats := mgr.Stats()
	if err := stats.Update(ctx5(t)); err != nil {
		t.Fatalf("STATS update: %v", err)
	}
	if err := stats.Put(ctx5(t), "bot-x", []byte(`{"v":"0.85.0"}`), nil); err != nil {
		t.Fatalf("STATS import: %v", err)
	}
	if err := stats.ReadAll(ctx5(t), func() {}, func(string, []byte, nats.Header) error { return nil }); err != nil {
		t.Fatalf("STATS read: %v", err)
	}
	// The channel directory (ADR-016): the same user makes its bucket, opens
	// it again, writes and reads it with exactly these rights.
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	// The GOALS stream (RT-6.46) and the ASKCARDS stream (#667) are made with
	// the example's rights too (EnsureStreams above).
	for range 2 { // made, then found
		dir, err := directory.Open(ctx5(t), js, "", false)
		if err != nil {
			t.Fatalf("directory: %v", err)
		}
		if id, err := (directory.Anchors{Store: dir}).Anchor(ctx5(t), "0b6f3c1e-sub", "alice"); err != nil || id != "alice" {
			t.Fatalf("anchor %q, %v", id, err)
		}
	}
	// The theft notices for the console (RT-6.34): the same user makes their
	// bucket, finds it again, keeps notices (the cap's listing included), makes
	// a console login's consumers and takes the owners' confirmations.
	var kept *notices.Store
	for range 2 {
		if kept, err = notices.Open(ctx5(t), js, slogTo(logs)); err != nil {
			t.Fatalf("notices: %v", err)
		}
	}
	for range 2 {
		if _, err := kept.Add(ctx5(t), "alice", "session", "copied", "", time.Now()); err != nil {
			t.Fatalf("a notice kept: %v", err)
		}
	}
	if err := mgr.EnsurePerson(ctx5(t), "person-alice", consumers.Identity{Anchor: "alice"}, loginToken(newHost()), []string{"home"}, 8); err != nil {
		t.Fatalf("a console login's consumers: %v", err)
	}
	served, stopServe := context.WithCancel(context.Background())
	defer stopServe()
	if err := kept.Serve(served, nc); err != nil {
		t.Fatalf("the confirmations: %v", err)
	}
	time.Sleep(200 * time.Millisecond)
	if err := nc.LastError(); err != nil {
		t.Fatalf("the JetStream user: %v", err)
	}

	// The callout with the example's rights for its user (#172): the login
	// service gets the request and answers it, and an agent logs in.
	realm, chat := testrealm.New(t), testrealm.NewChat("alice")
	chat.Channels["alice"] = []string{"home"}
	brake := filepath.Join(t.TempDir(), "brake")
	if err := os.WriteFile(brake, []byte("# nobody stopped\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	svc, err := New(Config{Account: "BUS", Lobby: "lobby"}.WithDefaults(), k.issuer, k.xkey, realm.Verifier(chat), chat,
		NewBrake(brake, nil), slogTo(logs))
	if err != nil {
		t.Fatal(err)
	}
	refused := make(chan error, 8)
	svcNC, err := nats.Connect(srv.ClientURL(), nats.RootCAs(certFile), nats.TLSHandshakeFirst(),
		nats.Nkey(svcPub, k.svcUser.Sign),
		nats.ErrorHandler(func(_ *nats.Conn, _ *nats.Subscription, err error) { refused <- err }))
	if err != nil {
		t.Fatalf("the callout's user cannot connect: %v", err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { _ = svc.Serve(ctx, svcNC); close(done) }()
	t.Cleanup(func() { cancel(); <-done; svcNC.Close() })
	if err := svcNC.Flush(); err != nil {
		t.Fatal(err)
	}
	host := newHost()
	hostPub, _ := host.PublicKey()
	hello, _ := jsonMarshal(Hello{Token: realm.Token("alice", nil), Home: "home"})
	agentDenied := make(chan error, 4)
	agentNC, err := nats.Connect(srv.ClientURL(), nats.RootCAs(certFile), nats.TLSHandshakeFirst(),
		nats.Nkey(hostPub, host.Sign), nats.Token(string(hello)), nats.MaxReconnects(0),
		nats.ErrorHandler(func(_ *nats.Conn, _ *nats.Subscription, err error) { agentDenied <- err }))
	if err != nil {
		t.Fatalf("an agent cannot log in through the callout: %v (log: %s)", err, logs.String())
	}
	// The bridge's slash command records are the bridge's: an agent's credential
	// holds no KV right (issue #151 step 3).
	if err := agentNC.Publish("$KV.BUS_BRIDGE_RECORDS.modes", []byte("{}")); err != nil {
		t.Fatal(err)
	}
	_ = agentNC.Flush()
	select {
	case err := <-agentDenied:
		if want := `Permissions Violation for Publish to "$KV.BUS_BRIDGE_RECORDS.modes"`; !strings.Contains(err.Error(), want) {
			t.Errorf("agent publish: %v, want a permissions violation", err)
		}
	case <-time.After(2 * time.Second):
		t.Error("an agent may write the bridge's records")
	}
	// The console's answers (issue 285, RT-6.42 step 14): only a person's
	// credential may publish <bus>.ans.<home>.<anchor>; no agent, not the
	// bridge, not the JetStream user and not the metrics user, whatever the
	// last token.
	refusesAnswers := func(who string, nc *nats.Conn, denied chan error) {
		t.Helper()
		for _, subject := range []string{"bus.ans.home.alice", "bus.ans.home.bridge", "bus.ans.dm.alice.bob"} {
			if err := nc.Publish(subject, []byte(`{"v":1}`)); err != nil {
				t.Fatal(err)
			}
			_ = nc.Flush()
			select {
			case err := <-denied:
				if want := `Permissions Violation for Publish to "` + subject + `"`; !strings.Contains(err.Error(), want) {
					t.Errorf("%s publish %s: %v, want a permissions violation", who, subject, err)
				}
			case <-time.After(2 * time.Second):
				t.Errorf("%s may publish %s", who, subject)
			}
		}
	}
	refusesAnswers("an agent", agentNC, agentDenied)
	for _, u := range []struct {
		who string
		key nkeys.KeyPair
	}{{"the bridge", k.bridgeUser}, {"the JetStream user", k.jsUser}, {"the metrics user", k.metricsUser}} {
		pub, _ := u.key.PublicKey()
		denied := make(chan error, 4)
		unc, err := nats.Connect(srv.ClientURL(), nats.RootCAs(certFile), nats.TLSHandshakeFirst(),
			nats.Nkey(pub, u.key.Sign), nats.MaxReconnects(0),
			nats.ErrorHandler(func(_ *nats.Conn, _ *nats.Subscription, err error) { denied <- err }))
		if err != nil {
			t.Fatalf("%s cannot connect: %v", u.who, err)
		}
		refusesAnswers(u.who, unc, denied)
		unc.Close()
	}
	agentNC.Close()
	if !strings.Contains(logs.String(), `"event":"issued"`) {
		t.Errorf("no credential issued: %s", logs.String())
	}
	select {
	case err := <-refused:
		t.Fatalf("the callout's answer was refused: %v", err)
	default:
	}
	// Anything but an answer is refused, a server inbox that no request named
	// included. (The request subject is no case: the server refuses it to
	// every auth user whatever the configuration says.)
	for _, subject := range []string{"bus.ch.home.someone", "$SYS._INBOX.abc.def"} {
		if err := svcNC.Publish(subject, nil); err != nil {
			t.Fatal(err)
		}
		select {
		case err := <-refused:
			if want := `Permissions Violation for Publish to "` + subject + `"`; !strings.Contains(err.Error(), want) {
				t.Errorf("publish %s: %v, want a permissions violation", subject, err)
			}
		case <-time.After(2 * time.Second):
			t.Errorf("the callout's user may publish %s", subject)
		}
	}
}
