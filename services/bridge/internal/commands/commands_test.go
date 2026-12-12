package commands

import (
	"context"
	"crypto/ed25519"
	"encoding/json"
	"errors"
	"flag"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/dembaca/choirbus/services/bridge/internal/homes"
	"github.com/dembaca/choirbus/services/bridge/internal/presence"
	"github.com/dembaca/choirbus/services/bridge/internal/registrar/core"
)

const (
	// modeChan is a carried home's Mattermost channel; homeChan the channel of
	// the home a mandate names.
	modeChan = "c0000000000000000000000000"
	homeChan = "c1111111111111111111111111"
)

// testNow is the fixed clock: 2027-01-15T08:00:00Z, so both the records and the
// cross-language fixtures below are exact.
var testNow = time.Unix(1800000000, 0)

// setter is the person who set the settings: dembaca, whose anchor the
// login service's identity record holds.
var setter = homes.Setter{By: "Dembaca", ByAnchor: "dembaca", At: testNow.UnixMilli()}

// fakeSettings stand in for the homes set: the settings of the home whose
// channel is modeChan, the channel of each home by name, and an error for
// both while down.
type fakeSettings struct {
	agents   *homes.Agents
	channels map[string]string
	gone     map[string]bool // known, but not carried
	down     error
}

func (f *fakeSettings) AgentsOf(_ context.Context, chatID string) (string, *homes.Agents, error) {
	switch {
	case f.down != nil:
		return "", nil, f.down
	case chatID != modeChan || f.agents == nil:
		return "", nil, nil
	}
	return "project", f.agents, nil
}

func (f *fakeSettings) Has(name string) bool { _, ok := f.channels[name]; return ok && !f.gone[name] }

func (f *fakeSettings) KnownChannel(_ context.Context, name string) (string, error) {
	if f.down != nil {
		return "", f.down
	}
	return f.channels[name], nil
}

func settingsOf(a *homes.Agents) *fakeSettings {
	return &fakeSettings{agents: a, channels: map[string]string{"home": homeChan}}
}

// allSet are the three settings as the fixtures sign them.
func allSet() *homes.Agents {
	return &homes.Agents{
		AskMode: &homes.AskMode{Mode: "coordinator", Setter: setter},
		Mandate: &homes.Mandate{Home: "home", Until: "2027-01-20", Note: "ship it", Setter: setter},
		Debug: &homes.Debug{Categories: []string{"wake", "props"}, UntilMs: testNow.Add(30 * time.Minute).UnixMilli(),
			Setter: setter},
	}
}

// newTestServer builds the records from settings (nil: none). now is the
// clock the server and its buckets use.
func newTestServer(t *testing.T, att *core.Attestor, now *time.Time, settings Settings) *Server {
	t.Helper()
	if att == nil {
		var err error
		if att, err = core.NewAttestor(testSeed(), time.Hour); err != nil {
			t.Fatal(err)
		}
	}
	s, err := New(Config{Attestor: att, Homes: settings, Now: func() time.Time { return *now }})
	if err != nil {
		t.Fatal(err)
	}
	return s
}

func testSeed() []byte {
	s := make([]byte, ed25519.SeedSize)
	for i := range s {
		s[i] = byte(i)
	}
	return s
}

func testPub() ed25519.PublicKey {
	return ed25519.NewKeyFromSeed(testSeed()).Public().(ed25519.PublicKey)
}

// reads is the main listener's mux with the public record routes.
func reads(s *Server) http.Handler {
	mux := http.NewServeMux()
	s.Reads(mux)
	return mux
}

func get(t *testing.T, h http.Handler, path string) *httptest.ResponseRecorder {
	t.Helper()
	rr := httptest.NewRecorder()
	h.ServeHTTP(rr, httptest.NewRequest(http.MethodGet, path, nil))
	return rr
}

func recordOf(t *testing.T, rr *httptest.ResponseRecorder) string {
	t.Helper()
	var body struct {
		Record string `json:"record"`
	}
	if err := json.Unmarshal(rr.Body.Bytes(), &body); err != nil || rr.Code != http.StatusOK || body.Record == "" {
		t.Fatalf("get: %d %s", rr.Code, rr.Body.String())
	}
	if rr.Header().Get("Content-Type") != "application/json" || rr.Header().Get("Cache-Control") != "no-store" {
		t.Fatalf("headers: %v", rr.Header())
	}
	return body.Record
}

func body(rr *httptest.ResponseRecorder) string { return strings.TrimSpace(rr.Body.String()) }

// ADR-029, RT-6.25 step 8: the ask mode a home's owner set in the console,
// signed with the bridge's key, naming the setter by username and anchor.
func TestTheModeRecordOverHTTP(t *testing.T) {
	now := testNow
	set := settingsOf(nil)
	read := reads(newTestServer(t, nil, &now, set))
	if rr := get(t, read, "/register/v1/modes/"+modeChan); rr.Code != http.StatusNotFound || body(rr) != `{"error":"no mode set"}` {
		t.Fatalf("unset: %d %s", rr.Code, rr.Body.String())
	}
	set.agents = &homes.Agents{Debug: allSet().Debug}
	if rr := get(t, read, "/register/v1/modes/"+modeChan); rr.Code != http.StatusNotFound {
		t.Fatalf("other settings only: %d", rr.Code)
	}
	set.agents = allSet()
	rec := recordOf(t, get(t, read, "/register/v1/modes/"+modeChan))
	c, err := core.VerifyMode(rec, testPub(), testNow)
	want := core.ModeClaims{ChannelID: modeChan, Mode: core.ModeCoordinator, SetBy: "dembaca",
		SetByID: "hu:dembaca", SetAtMs: testNow.UnixMilli(), Iat: testNow.Unix(), Exp: testNow.Add(core.ModeTTL).Unix()}
	if err != nil || c != want {
		t.Fatalf("claims: %+v %v", c, err)
	}
	if _, err := core.VerifyAttestation(rec, testPub(), testNow); err == nil {
		t.Fatal("a mode record verifies as an attestation")
	}
	if _, err := core.VerifyMandate(rec, testPub(), testNow); err == nil {
		t.Fatal("a mode record verifies as a mandate")
	}
	if rr := get(t, read, "/register/v1/modes/"+homeChan); rr.Code != http.StatusNotFound {
		t.Fatalf("a channel of no carried home: %d", rr.Code)
	}
	for _, id := range []string{"short", "C0000000000000000000000000", "c00000000000000000000000000", "c000000000000000000000000_"} {
		rr := get(t, read, "/register/v1/modes/"+id)
		if rr.Code != http.StatusBadRequest || body(rr) != `{"error":"invalid channel id"}` {
			t.Fatalf("%q: %d %s", id, rr.Code, rr.Body.String())
		}
	}
}

// RT-6.26 step 8: the mandate names the channel of the home whose 👑 holds it,
// and that home's name; none while that home's channel is unknown.
func TestTheMandateRecordOverHTTP(t *testing.T) {
	now := testNow
	set := settingsOf(nil)
	read := reads(newTestServer(t, nil, &now, set))
	if rr := get(t, read, "/register/v1/mandates/"+modeChan); rr.Code != http.StatusNotFound || body(rr) != `{"error":"no mandate set"}` {
		t.Fatalf("unset: %d %s", rr.Code, rr.Body.String())
	}
	set.agents = allSet()
	rec := recordOf(t, get(t, read, "/register/v1/mandates/"+modeChan))
	c, err := core.VerifyMandate(rec, testPub(), testNow)
	want := core.MandateClaims{ChannelID: modeChan, Home: homeChan, HomeName: "home", SetBy: "dembaca", SetByID: "hu:dembaca",
		SetAtMs: testNow.UnixMilli(), Until: "2027-01-20", Note: "ship it",
		Iat: testNow.Unix(), Exp: testNow.Add(core.MandateTTL).Unix()}
	if err != nil || c != want {
		t.Fatalf("claims: %+v %v", c, err)
	}
	set.gone = map[string]bool{"home": true}
	if rr := get(t, read, "/register/v1/mandates/"+modeChan); rr.Code != http.StatusNotFound || body(rr) != `{"error":"no mandate set"}` {
		t.Fatalf("the home not carried: %d %s", rr.Code, rr.Body.String())
	}
	set.gone = nil
	delete(set.channels, "home")
	if rr := get(t, read, "/register/v1/mandates/"+modeChan); rr.Code != http.StatusNotFound || body(rr) != `{"error":"no mandate set"}` {
		t.Fatalf("the home's channel unknown: %d %s", rr.Code, rr.Body.String())
	}
	if rr := get(t, read, "/register/v1/mandates/short"); rr.Code != http.StatusBadRequest {
		t.Fatalf("short: %d", rr.Code)
	}
}

// RT-6.31: the debug record carries the categories and the setting's own end;
// once it has ended, the read is a 404 like never set.
func TestTheDebugRecordOverHTTP(t *testing.T) {
	now := testNow
	set := settingsOf(nil)
	read := reads(newTestServer(t, nil, &now, set))
	const none = `{"error":"no debug set"}`
	if rr := get(t, read, "/register/v1/debug/"+modeChan); rr.Code != http.StatusNotFound || body(rr) != none {
		t.Fatalf("unset: %d %s", rr.Code, rr.Body.String())
	}
	set.agents = allSet()
	rec := recordOf(t, get(t, read, "/register/v1/debug/"+modeChan))
	c, err := core.VerifyDebug(rec, testPub(), testNow)
	want := core.DebugClaims{ChannelID: modeChan, Categories: []string{"wake", "props"}, SetBy: "dembaca",
		SetByID: "hu:dembaca", SetAtMs: testNow.UnixMilli(), UntilMs: testNow.Add(30 * time.Minute).UnixMilli(),
		Iat: testNow.Unix(), Exp: testNow.Add(core.DebugTTL).Unix()}
	if err != nil || !reflect.DeepEqual(c, want) {
		t.Fatalf("claims: %+v %v", c, err)
	}
	now = now.Add(30 * time.Minute)
	if rr := get(t, read, "/register/v1/debug/"+modeChan); rr.Code != http.StatusNotFound || body(rr) != none {
		t.Fatalf("ended: %d %s", rr.Code, rr.Body.String())
	}
	if rr := get(t, read, "/register/v1/debug/short"); rr.Code != http.StatusBadRequest {
		t.Fatalf("short: %d", rr.Code)
	}
}

// While a home's channel cannot be checked the records say "not yet" (503),
// never "none": a session must not read an unchecked moment as direct.
func TestTheRecordsAreNotYetWhileAChannelIsUnchecked(t *testing.T) {
	now := testNow
	set := settingsOf(allSet())
	read := reads(newTestServer(t, nil, &now, set))
	set.down = errors.New("mm down")
	for _, route := range []string{"modes", "mandates", "debug"} {
		if rr := get(t, read, "/register/v1/"+route+"/"+modeChan); rr.Code != http.StatusServiceUnavailable ||
			body(rr) != `{"error":"not known yet"}` {
			t.Errorf("%s: %d %s", route, rr.Code, rr.Body.String())
		}
	}
	// the mandate's home alone unchecked
	set.down = nil
	read = reads(newTestServer(t, nil, &now, &mandateHomeDown{set}))
	if rr := get(t, read, "/register/v1/mandates/"+modeChan); rr.Code != http.StatusServiceUnavailable {
		t.Errorf("the mandate's home unchecked: %d %s", rr.Code, rr.Body.String())
	}
}

type mandateHomeDown struct{ *fakeSettings }

func (mandateHomeDown) KnownChannel(context.Context, string) (string, error) {
	return "", errors.New("mm down")
}

// Without settings (no homes set) every record is "none"; the routes and the
// slash commands' POST routes are gone from every listener.
func TestNoSettingsServeNone(t *testing.T) {
	now := testNow
	read := reads(newTestServer(t, nil, &now, nil))
	for _, route := range []string{"modes", "mandates", "debug"} {
		if rr := get(t, read, "/register/v1/"+route+"/"+modeChan); rr.Code != http.StatusNotFound {
			t.Errorf("%s: %d", route, rr.Code)
		}
	}
	for _, path := range []string{"/register/v1/mode", "/register/v1/mandate", "/register/v1/debug"} {
		rr := httptest.NewRecorder()
		read.ServeHTTP(rr, httptest.NewRequest(http.MethodPost, path, strings.NewReader("text=coordinator")))
		if rr.Code != http.StatusNotFound && rr.Code != http.StatusMethodNotAllowed {
			t.Errorf("POST %s: %d", path, rr.Code)
		}
	}
	if _, err := New(Config{}); err == nil {
		t.Fatal("records without a key")
	}
}

// The registrar's buckets: each read route has its own 120 a minute.
func TestThe121stRead(t *testing.T) {
	now := testNow
	read := reads(newTestServer(t, nil, &now, settingsOf(nil)))
	for i := 0; i < 120; i++ {
		if rr := get(t, read, "/register/v1/modes/"+modeChan); rr.Code != http.StatusNotFound {
			t.Fatalf("mode read %d: %d", i+1, rr.Code)
		}
	}
	if rr := get(t, read, "/register/v1/modes/"+modeChan); rr.Code != http.StatusTooManyRequests {
		t.Fatalf("the 121st mode read: %d", rr.Code)
	}
	// The other read buckets did not move.
	if rr := get(t, read, "/register/v1/mandates/"+modeChan); rr.Code != http.StatusNotFound {
		t.Fatalf("the mandate bucket was drained: %d", rr.Code)
	}
	if rr := get(t, read, "/register/v1/debug/"+modeChan); rr.Code != http.StatusNotFound {
		t.Fatalf("the debug bucket was drained: %d", rr.Code)
	}
}

// The read buckets count the peer, and read X-Forwarded-For only when that peer
// is a configured trusted proxy; the first address from the right that is not a
// proxy counts, a junk entry or a chain of only proxies falls back to the peer.
func TestTheReadClientIPUsesTrustedProxiesOnly(t *testing.T) {
	proxies, err := parseProxies([]string{"10.0.0.0/8", "2001:db8::1"})
	if err != nil {
		t.Fatal(err)
	}
	cases := []struct {
		name string
		peer string
		xff  []string
		want string
	}{
		{"a trusted proxy names the client", "10.1.2.3:4711", []string{"6.6.6.6, 203.0.113.9"}, "203.0.113.9"},
		{"further trusted proxies are skipped", "10.1.2.3:4711", []string{"203.0.113.9, 10.9.9.9"}, "203.0.113.9"},
		{"an untrusted peer's header is ignored", "192.0.2.1:4711", []string{"203.0.113.9"}, "192.0.2.1"},
		{"a junk entry falls back to the peer", "10.1.2.3:4711", []string{"203.0.113.9, evil"}, "10.1.2.3"},
		{"a chain of only proxies falls back", "10.1.2.3:4711", []string{"10.4.4.4"}, "10.1.2.3"},
		{"no header", "10.1.2.3:4711", nil, "10.1.2.3"},
		{"an IPv6 proxy as configured", "[2001:db8::1]:4711", []string{"2001:db8::9"}, "2001:db8::9"},
	}
	for _, c := range cases {
		s := &Server{trustedProxies: proxies}
		r := httptest.NewRequest(http.MethodGet, "/", nil)
		r.RemoteAddr = c.peer
		for _, h := range c.xff {
			r.Header.Add("X-Forwarded-For", h)
		}
		if got := s.clientIP(r); got != c.want {
			t.Errorf("%s: got %q, want %q", c.name, got, c.want)
		}
	}
}

// The limiter drops a key quiet for a minute, and sweeps at most once a minute.
func TestTheLimiterForgetsQuietKeys(t *testing.T) {
	l := newLimiter(2)
	old := time.Now().Add(-2 * time.Minute)
	l.hits["198.51.100.1"] = []time.Time{old}
	l.hits["198.51.100.2"] = []time.Time{old, time.Now()}
	l.swept = old
	if !l.allow("203.0.113.9") {
		t.Fatal("a new key must be allowed")
	}
	if _, ok := l.hits["198.51.100.1"]; ok {
		t.Error("a key quiet for a minute must be dropped")
	}
	if _, ok := l.hits["198.51.100.2"]; !ok {
		t.Error("a key with a recent hit must stay")
	}
	l.allow("203.0.113.9")
	if l.allow("203.0.113.9") {
		t.Error("third hit within the minute must be refused")
	}
	l2 := newLimiter(2)
	l2.swept = time.Now()
	l2.hits["198.51.100.1"] = []time.Time{time.Now().Add(-2 * time.Minute)}
	l2.allow("203.0.113.9")
	if _, ok := l2.hits["198.51.100.1"]; !ok {
		t.Error("a quiet key stays until the next sweep")
	}
}

// The widest NATS name and owner anchor token the rules allow: 128 and 64
// characters ("~" in the token is "." in the anchor).
var (
	wideName  = "Z" + strings.Repeat("y_-", 42) + "x"
	wideOwner = "9" + strings.Repeat("~a_-", 15) + "zzz"
)

// The crown record's cap is one number on both sides of the bridge (and the
// MCP server's attest.CROWN_MAX_CANDIDATES).
func TestTheCrownCapsAgree(t *testing.T) {
	if presence.MaxCandidates != core.MaxCrownCandidates || core.MaxCrownCandidates != 16 {
		t.Fatalf("presence %d, core %d", presence.MaxCandidates, core.MaxCrownCandidates)
	}
}

// updateRecordFixtures rewrites the MCP checker's fixtures from this test, the
// one way they change; without it the committed files are the contract.
var updateRecordFixtures = flag.Bool("update-record-fixtures", false, "rewrite mcp/tests/testdata/bridge-*.jws")

// The exact bytes the bridge signs are the MCP checker's fixtures (issue #151
// step 3, ADR-029): a fixed seed and a fixed clock, so the four records are
// stable, and the Python test verifies these very files against the same
// public key. The setter is a person over the bus (`hu:<anchor>`).
func TestTheBridgeRecordsAreTheMCPFixtures(t *testing.T) {
	now := testNow
	s := newTestServer(t, nil, &now, settingsOf(allSet()))
	read := reads(s)
	// The crown record (RT-6.38 step 11): a foreign owner's agent with the
	// earliest claim, then a peer's, both listed with their owners, then the
	// widest name and owner anchor the rules allow (they must stay equal on
	// both sides: presence nameRE and attestAnchorRE, attest._NATS_NAME and
	// attest._ANCHOR).
	claims := &presence.Claims{Clock: func() time.Time { return now }}
	claims.Begin()
	claims.Observed("home", "agent-x", 3, now.Add(-2*time.Hour))
	claims.Observed("home", "agent-a", 5, now.Add(-time.Hour))
	claims.Observed("home", wideName, 6, now.Add(-time.Minute))
	claims.Seed(now)
	claims.Commit()
	snap := presence.New()
	snap.Clock = func() time.Time { return now }
	snap.Observed("agent-x", "carol", "", presence.Online, now.Add(-5*time.Second))
	snap.Observed("agent-a", "andreas~dembach", "", presence.Online, now.Add(-5*time.Second))
	snap.Observed(wideName, wideOwner, "", presence.Online, now.Add(-5*time.Second))
	for _, n := range []string{"agent-x", "agent-a", wideName} {
		snap.ObservedMember("home", n, now.Add(-time.Hour), 1)
	}
	snap.MarkMembersRead()
	records := noRecords()
	loginRecord(records, "agent-x", "carol", 1)
	loginRecord(records, "agent-a", "andreas.dembach", 2)
	loginRecord(records, wideName, presence.OwnerAnchor(wideOwner), 3)
	s.SetCrowns(&presence.CrownView{Homes: homes.Fixed("home"), Claims: claims, Presence: snap, Attest: records,
		Connected: func() bool { return true },
		ChannelID: func(context.Context, string) (string, error) { return homeChan, nil }})
	dir := filepath.Join("..", "..", "..", "..", "mcp", "tests", "testdata")
	for _, tc := range []struct{ name, record string }{
		{"bridge-crown.jws", recordOf(t, get(t, read, "/register/v1/crowns/"+homeChan))},
		{"bridge-mode.jws", recordOf(t, get(t, read, "/register/v1/modes/"+modeChan))},
		{"bridge-mandate.jws", recordOf(t, get(t, read, "/register/v1/mandates/"+modeChan))},
		{"bridge-debug.jws", recordOf(t, get(t, read, "/register/v1/debug/"+modeChan))},
	} {
		path := filepath.Join(dir, tc.name)
		if *updateRecordFixtures {
			if err := os.MkdirAll(dir, 0o755); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(path, []byte(tc.record+"\n"), 0o644); err != nil {
				t.Fatal(err)
			}
			continue
		}
		want, err := os.ReadFile(path)
		if err != nil {
			t.Fatalf("%s: %v (run go test -run TestTheBridgeRecordsAreTheMCPFixtures -update-record-fixtures)", path, err)
		}
		if got := strings.TrimSpace(string(want)); got != tc.record {
			t.Fatalf("%s differs:\n got  %s\n want %s", path, tc.record, got)
		}
	}
}

// The release route gets a read bucket of its own, keyed like the record reads:
// 120 a minute, and behind a trusted proxy the client's address.
func TestTheReleaseRouteIsRateLimited(t *testing.T) {
	ok := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusOK) })
	h, err := ReadLimit(ok, nil)
	if err != nil {
		t.Fatal(err)
	}
	req := func(peer, xff string) int {
		r := httptest.NewRequest(http.MethodGet, "/register/v1/release", nil)
		r.RemoteAddr = peer
		if xff != "" {
			r.Header.Set("X-Forwarded-For", xff)
		}
		rr := httptest.NewRecorder()
		h.ServeHTTP(rr, r)
		return rr.Code
	}
	for i := 0; i < 120; i++ {
		if code := req("192.0.2.1:4711", ""); code != http.StatusOK {
			t.Fatalf("read %d: %d", i+1, code)
		}
	}
	if code := req("192.0.2.1:4711", ""); code != http.StatusTooManyRequests {
		t.Fatalf("the 121st read: %d", code)
	}

	gated, err := ReadLimit(ok, []string{"10.0.0.0/8"})
	if err != nil {
		t.Fatal(err)
	}
	r := httptest.NewRequest(http.MethodGet, "/register/v1/release", nil)
	r.RemoteAddr = "10.1.2.3:4711"
	for i := 0; i < 120; i++ {
		r.Header.Set("X-Forwarded-For", "203.0.113.9")
		rr := httptest.NewRecorder()
		gated.ServeHTTP(rr, r)
		if rr.Code != http.StatusOK {
			t.Fatalf("client read %d: %d", i+1, rr.Code)
		}
	}
	r.Header.Set("X-Forwarded-For", "203.0.113.10") // another client behind the same proxy
	rr := httptest.NewRecorder()
	gated.ServeHTTP(rr, r)
	if rr.Code != http.StatusOK {
		t.Fatalf("the proxy's next client: %d", rr.Code)
	}
}
