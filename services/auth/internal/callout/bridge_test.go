package callout

import (
	"bytes"
	"encoding/json"
	"flag"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"
	"github.com/nats-io/nats.go/jetstream"
	"github.com/nats-io/nkeys"

	"github.com/dembaca/choirbus/services/auth/internal/directory"
)

// bridgeLab is a lab whose service knows the bridge's key, with a directory
// after the import holding one home of each kind.
func bridgeLab(t *testing.T) (*lab, nkeys.KeyPair) {
	t.Helper()
	bridge, _ := nkeys.CreateUser()
	pub, _ := bridge.PublicKey()
	l := newLabCfg(t, nil, 0, func(c *Config) { c.Bridge = Bridge{Nkey: pub} })
	nc, _ := l.admin()
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	dir, err := directory.Open(ctx5(t), js, "", false)
	if err != nil {
		t.Fatal(err)
	}
	l.svc.channels = directory.Channels{Store: dir, Fallback: l.chat}
	bound := func(n string) map[string]string { return map[string]string{"mattermost": n} }
	for _, c := range []directory.Channel{
		{Name: "dev", Bindings: bound("dev")},
		{Name: "ops", Bindings: bound("ops-team")},
		{Name: "nats", Members: []string{"sub-a"}},
		{Name: "halted", Bindings: bound("halted"), Halt: &directory.Halt{By: "sub-a"}},
		{Name: "gone", Bindings: bound("gone"), Retired: &directory.Retired{By: "sub-a"}},
		{Name: "presence", Bindings: bound("presence")},
	} {
		if _, err := dir.PutChannel(ctx5(t), c, 0); err != nil {
			t.Fatal(err)
		}
	}
	if err := dir.MarkImported(ctx5(t), time.Now()); err != nil {
		t.Fatal(err)
	}
	return l, bridge
}

// connectBridge logs in with the bridge's key and no token, as the bridge
// does (CB_BRIDGE_NATS_SEED_FILE); signer signs the nonce.
func connectBridge(l *lab, key, signer nkeys.KeyPair, opts ...nats.Option) (*agent, error) {
	pub, _ := key.PublicKey()
	a := &agent{name: "bridge", errs: make(chan error, 16)}
	nc, err := nats.Connect(l.url, append([]nats.Option{
		nats.Nkey(pub, func(nonce []byte) ([]byte, error) { return signer.Sign(nonce) }),
		nats.ErrorHandler(func(_ *nats.Conn, _ *nats.Subscription, err error) { a.errs <- err }),
		nats.MaxReconnects(0),
	}, opts...)...)
	if err != nil {
		return nil, err
	}
	l.t.Cleanup(nc.Close)
	a.nc = nc
	return a, nil
}

// #318, RT-6.39 step 7: the bridge logs in through the callout with its own
// key and gets the rights of each home the directory binds to Mattermost and
// keeps open, and its fixed rights; none of a home that is unbound, halted,
// retired or named like its own presence subject, and nothing of an agent's.
func TestTheBridgeGetsItsHomesRightsThroughTheCallout(t *testing.T) {
	l, key := bridgeLab(t)
	b, err := connectBridge(l, key, key)
	if err != nil {
		t.Fatalf("the bridge cannot log in: %v", err)
	}
	for _, s := range []string{"bus.hu.dev.anchor", "bus.hu.ops.anchor", "presence.bridge.dev.v1", "goals.ops.v1",
		"bus.hu.dm.agent.anchor", "bus.relay.dm.agent.user", "presence.bot.agent.v1", "deliver.agent.req.1",
		"bridge.members.mattermost.dev", "bridge.chatid.mattermost.dev"} {
		if err := b.nc.Publish(s, []byte("{}")); err != nil || b.denied(t) {
			t.Errorf("the bridge may not publish %s (%v)", s, err)
		}
	}
	for _, s := range []string{"bus.hu.nats.anchor", "bus.hu.halted.anchor", "bus.hu.gone.anchor", "bus.hu.presence.anchor",
		"presence.bridge.halted.v1", "goals.gone.v1", "bus.ch.dev.agent", "bus.ans.dev.anchor", "bus.dm.agent.x",
		"presence.home.dev.v1", "presence.homestate.agent.v1", "presence.directory.agent.v1", "presence.attest.agent.v1"} {
		if err := b.nc.Publish(s, []byte("{}")); err != nil || !b.denied(t) {
			t.Errorf("the bridge may publish %s (%v)", s, err)
		}
	}
	if _, err := b.nc.SubscribeSync("deliver.bridge.dev"); err != nil || b.denied(t) {
		t.Errorf("the bridge may not read its deliveries (%v)", err)
	}
	if _, err := b.nc.SubscribeSync("deliver.agent.ch.dev"); err != nil || !b.denied(t) {
		t.Errorf("the bridge may read an agent's deliveries (%v)", err)
	}
	if !strings.Contains(l.logs.String(), `"agent":"bridge"`) {
		t.Errorf("no bridge credential logged: %s", l.logs.String())
	}
}

// The bridge's key with a signature of another key, the key with a token (the
// agent's path, which asks Keycloak), and a service that does not know the
// key: no bridge credential.
func TestTheBridgeIsRefusedWithoutItsKeysSignatureOrConfiguration(t *testing.T) {
	l, key := bridgeLab(t)
	other, _ := nkeys.CreateUser()
	if _, err := connectBridge(l, key, other); err == nil {
		t.Error("a foreign signature over the bridge's key logged in")
	}
	if _, err := connectBridge(l, key, key, nats.Token(`{"token":"not-a-keycloak-token"}`)); err == nil {
		t.Error("the bridge's key with a token got a credential")
	}
	plain := newLab(t)
	if _, err := connectBridge(plain, key, key); err == nil {
		t.Error("a service without CB_AUTH_BRIDGE_NKEY gave the bridge a credential")
	}
}

// The rights list itself, pinned: each home's five, the fixed ones, the
// console's answers denied.
func TestTheBridgePermissionsArePinned(t *testing.T) {
	s := Subjects{Prefix: "bus", Presence: "presence", Stats: "stats", Req: "req", Goals: "goals"}
	p := s.bridgePermissions([]string{"dev"})
	for _, want := range []string{"bus.hu.dev.*", "presence.bridge.dev.v1", "goals.dev.v1",
		"$JS.ACK.BUS.bridge_dev.>", "$JS.API.CONSUMER.INFO.BUS.bridge_dev",
		"$JS.API.CONSUMER.CREATE.PRESENCE.bridge_homes.presence.home.*.v1",
		"$JS.API.CONSUMER.CREATE.PRESENCE.bridge_planb.presence.planb.*.v1",
		"$KV.BUS_BRIDGE.>", "$KV.BUS_BRIDGE_SEEN.>", "$KV.BUS_BRIDGE_RECORDS.>",
		"bridge.members.mattermost.*", "bridge.chatid.mattermost.*", "deliver.*.req.*"} {
		if !slices.Contains(p.Pub.Allow, want) {
			t.Errorf("no right %s: %v", want, p.Pub.Allow)
		}
	}
	for _, r := range p.Pub.Allow {
		if strings.HasPrefix(r, "bus.hu.*") || strings.Contains(r, "bridge_*") || r == "$JS.API.CONSUMER.INFO.BUS.*" ||
			strings.HasPrefix(r, "$JS.ACK.BUS.*") || r == "presence.bridge.*.v1" || r == "goals.*.v1" || r == ">" {
			t.Errorf("a wildcard right: %s", r)
		}
	}
	if !slices.Equal(p.Pub.Deny, []string{"bus.ans.>"}) ||
		!slices.Equal(p.Sub.Allow, []string{"_INBOX_bridge.>", "deliver.bridge.>", "req.>"}) {
		t.Errorf("deny %v, subscribe %v", p.Pub.Deny, p.Sub.Allow)
	}
	// What the static user's test pinned, now on the credential: no direct get
	// (its answer carries a value onto a reply subject the server does not
	// check), no stream create, no stream info of BUS or PRESENCE (its
	// subjects list who writes to whom), no consumer delete or pull, no get
	// from PRESENCE; the request answers' right once; every consumer create one
	// of the six pinned ones, its filter in the subject; subscribe exactly its
	// own three.
	pub := strings.Join(p.Pub.Allow, " ")
	for _, unwanted := range []string{"bus.>", "$JS.API.STREAM.CREATE", "DIRECT.GET", "$JS.API.STREAM.INFO.BUS",
		"$JS.API.STREAM.INFO.PRESENCE", "$JS.API.CONSUMER.DELETE", "$JS.API.CONSUMER.MSG.NEXT",
		"$JS.API.STREAM.MSG.GET.PRESENCE", "bus.ch.", "bus.dm.", "_INBOX.>"} {
		if strings.Contains(pub, unwanted) {
			t.Errorf("the bridge may %s: %v", unwanted, p.Pub.Allow)
		}
	}
	if n := strings.Count(pub, "deliver.*.req.*"); n != 1 {
		t.Errorf("the request answers' right %d times", n)
	}
	for _, r := range p.Pub.Allow {
		if strings.HasPrefix(r, "$JS.API.CONSUMER.CREATE") && !slices.Contains([]string{
			"$JS.API.CONSUMER.CREATE.PRESENCE.bridge_crown.presence.crown.*.*",
			"$JS.API.CONSUMER.CREATE.PRESENCE.bridge_accounts.presence.account.mattermost.>",
			"$JS.API.CONSUMER.CREATE.PRESENCE.bridge_planb.presence.planb.*.v1",
			"$JS.API.CONSUMER.CREATE.PRESENCE.bridge_members.presence.member.*.*",
			"$JS.API.CONSUMER.CREATE.PRESENCE.bridge_attest.presence.attest.*.v1",
			"$JS.API.CONSUMER.CREATE.PRESENCE.bridge_homes.presence.home.*.v1"}, r) {
			t.Errorf("the bridge may create consumers by %s", r)
		}
	}
	if none := s.bridgePermissions(nil); slices.ContainsFunc(none.Pub.Allow, func(r string) bool { return strings.HasPrefix(r, "bus.hu.") && r != "bus.hu.dm.*.*" }) {
		t.Errorf("a home's right without a home: %v", none.Pub.Allow)
	}
}

// updateBridgeRights rewrites the bridge's rights fixture from the code, the one
// way it changes; without it the committed file is what the bridge's own tests
// run the bridge with (services/bridge: reader, requests, commands).
var updateBridgeRights = flag.Bool("update-bridge-rights", false, "rewrite testdata/bridge_rights.json")

// #318, RT-6.39 step 7: the bridge's rights for one home, <HOME>, as the
// callout issues them, are the fixture the bridge's tests read, so the bridge
// runs there with exactly the credential's rights.
func TestTheBridgeRightsAreTheBridgesFixture(t *testing.T) {
	p := Config{}.WithDefaults().Subjects.bridgePermissions([]string{"<HOME>"})
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false) // subjects with > and <HOME> read as they are
	enc.SetIndent("", "  ")
	if err := enc.Encode(map[string][]string{"publish": p.Pub.Allow, "deny": p.Pub.Deny,
		"subscribe": p.Sub.Allow}); err != nil {
		t.Fatal(err)
	}
	body := bytes.TrimSpace(buf.Bytes())
	path := filepath.Join("testdata", "bridge_rights.json")
	if *updateBridgeRights {
		if err := os.MkdirAll("testdata", 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, append(body, '\n'), 0o644); err != nil {
			t.Fatal(err)
		}
		return
	}
	want, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("%s: %v (rerun with -update-bridge-rights)", path, err)
	}
	if strings.TrimSpace(string(want)) != string(body) {
		t.Fatalf("%s is not what the callout issues; the bridge's tests read it: rerun with -update-bridge-rights", path)
	}
}
