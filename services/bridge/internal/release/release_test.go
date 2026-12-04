package release

import (
	"crypto/ed25519"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/dembaca/ai-agent-bus/services/bridge/internal/registrar/core"
)

const testKey = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGP3bXHhZ0mM0b8o0mZ0sh6o6rGm0yQp0i0a0b0c0d0e"

func testAttestor(t *testing.T) (*core.Attestor, ed25519.PublicKey) {
	t.Helper()
	seed := make([]byte, ed25519.SeedSize)
	for i := range seed {
		seed[i] = byte(i + 1)
	}
	a, err := core.NewAttestor(seed, time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	return a, ed25519.NewKeyFromSeed(seed).Public().(ed25519.PublicKey)
}

// RT-6.30, #151 step 4: the registrar's route and record, signed with the
// bridge's key; a host's verifier reads it unchanged.
func TestTheRecordIsTheRegistrarS(t *testing.T) {
	a, pub := testAttestor(t)
	setAt := time.Date(2026, 11, 26, 9, 0, 0, 0, time.UTC)
	h, err := New(testKey+"\n", "latest", "", a, setAt)
	if err != nil {
		t.Fatal(err)
	}
	now := setAt.Add(time.Hour)
	h.Now = func() time.Time { return now }
	w := httptest.NewRecorder()
	h.ServeHTTP(w, httptest.NewRequest(http.MethodGet, "/register/v1/release", nil))
	if w.Code != http.StatusOK {
		t.Fatalf("status %d: %s", w.Code, w.Body.String())
	}
	if w.Header().Get("Cache-Control") != "no-store" {
		t.Fatalf("a host may cache it: %q", w.Header().Get("Cache-Control"))
	}
	var out struct{ Record string }
	if err := json.Unmarshal(w.Body.Bytes(), &out); err != nil || out.Record == "" {
		t.Fatalf("body %q: %v", w.Body.String(), err)
	}
	// The hosts' own verifier: signature, header's typ, and expiry.
	claims, err := core.VerifyRelease(out.Record, pub, now)
	if err != nil {
		t.Fatalf("the record does not verify: %v", err)
	}
	if len(claims.Signers) != 1 || claims.Signers[0] != testKey {
		t.Fatalf("signers %v", claims.Signers)
	}
	if claims.Version != "latest" || claims.SetAtMs != setAt.UnixMilli() {
		t.Fatalf("claims %+v", claims)
	}
	if claims.Exp-claims.Iat != 3600 || claims.Iat != now.Unix() {
		t.Fatalf("times %+v", claims)
	}
	if !strings.Contains(out.Record, ".") {
		t.Fatal("not a compact JWS")
	}
}

func TestNoReleaseSetIsTheRegistrarS404(t *testing.T) {
	a, _ := testAttestor(t)
	h := &Handler{Attest: a}
	w := httptest.NewRecorder()
	h.ServeHTTP(w, httptest.NewRequest(http.MethodGet, "/register/v1/release", nil))
	if w.Code != http.StatusNotFound || strings.TrimSpace(w.Body.String()) != `{"error":"no release set"}` {
		t.Fatalf("%d %q", w.Code, w.Body.String())
	}
}

// #194 review: a read asks for the record; anything else is refused.
func TestOnlyAReadGetsTheRecord(t *testing.T) {
	a, _ := testAttestor(t)
	h, err := New(testKey+"\n", "latest", "", a, time.Date(2026, 11, 26, 9, 0, 0, 0, time.UTC))
	if err != nil {
		t.Fatal(err)
	}
	for _, method := range []string{http.MethodPost, http.MethodPut, http.MethodDelete} {
		w := httptest.NewRecorder()
		h.ServeHTTP(w, httptest.NewRequest(method, "/register/v1/release", nil))
		if w.Code != http.StatusMethodNotAllowed || w.Header().Get("Allow") != "GET, HEAD" {
			t.Fatalf("%s: %d %q", method, w.Code, w.Header().Get("Allow"))
		}
	}
	w := httptest.NewRecorder()
	h.ServeHTTP(w, httptest.NewRequest(http.MethodHead, "/register/v1/release", nil))
	if w.Code != http.StatusOK {
		t.Fatalf("HEAD: %d", w.Code)
	}
}

func TestTheSettingsAreValidated(t *testing.T) {
	a, _ := testAttestor(t)
	setAt := time.Date(2026, 11, 26, 9, 0, 0, 0, time.UTC)
	for _, tc := range []struct {
		signers string
		version string
		ok      bool
	}{
		{testKey + "\n", "", true},                   // keys only: no target
		{testKey + "\n", "v0.103.0", true},           // both
		{"", "v0.103.0", false},                      // a target without keys
		{testKey + "\n", "0.103", false},             // not v<x.y.z>
		{testKey + "\n", "v01.2.3", false},           // leading zero
		{"ssh-rsa AAAAB3NzaC1yc2E\n", "", false},     // not an ed25519 key
		{testKey + "\n" + testKey + "\n", "", false}, // listed twice
		{"", "", false},                              // nothing set
	} {
		if _, err := New(tc.signers, tc.version, "", a, setAt); (err == nil) != tc.ok {
			t.Errorf("%q/%q: err %v, want ok=%v", tc.signers, tc.version, err, tc.ok)
		}
	}
	if _, err := New(testKey+"\n", "v0.103.0", "", a, time.Time{}); err == nil {
		t.Error("a zero set_at was accepted")
	}
}

// fixtureSigner is the fixtures' attestor and its own key as the one signer.
func fixtureSigner(t *testing.T) (*core.Attestor, string) {
	t.Helper()
	seed := make([]byte, ed25519.SeedSize)
	for i := range seed {
		seed[i] = byte(i + 1)
	}
	a, err := core.NewAttestor(seed, time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	pub := ed25519.NewKeyFromSeed(seed).Public().(ed25519.PublicKey)
	typ := []byte("ssh-ed25519")
	blob := append([]byte{0, 0, 0, byte(len(typ))}, typ...)
	blob = append(blob, 0, 0, 0, byte(len(pub)))
	blob = append(blob, pub...)
	return a, "ssh-ed25519 " + base64.StdEncoding.EncodeToString(blob)
}

// The fixture the hosts' Python verifier checks is also pinned here: a change to
// what this code signs fails on both sides, so neither drifts.
func TestTheFixtureIsThisCodeS(t *testing.T) {
	a, signer := fixtureSigner(t)
	want, err := a.SignReleaseExact(core.ReleaseClaims{
		Signers: []string{signer}, Version: core.ReleaseLatest,
		SetAtMs: 1_800_000_000_000, Iat: 1_800_000_000, Exp: 1_800_003_600,
	})
	if err != nil {
		t.Fatal(err)
	}
	b, err := os.ReadFile("../../../../mcp/tests/testdata/release_record.txt")
	if err != nil {
		t.Fatal(err)
	}
	if got := strings.TrimSpace(string(b)); got != want {
		t.Fatalf("mcp/tests/testdata/release_record.txt is not what this code signs; regenerate it from the same seed and times")
	}
}

// RT-6.30 step 2: the withdrawn claim, as the operator sets it, signed in
// version order and served; the hosts of 0.108.0 and 0.109.0 verify this very
// record (mcp/tests/test_release_record.py), so a change fails on both sides.
func TestTheWithdrawnFixtureIsThisCodeS(t *testing.T) {
	a, signer := fixtureSigner(t)
	gone, err := core.ParseReleaseWithdrawn("v0.108.0, v0.9.0,v0.10.0, v0.9.0", "v0.110.0")
	if err != nil {
		t.Fatal(err)
	}
	want, err := a.SignReleaseExact(core.ReleaseClaims{
		Signers: []string{signer}, Version: "v0.110.0", Withdrawn: gone,
		SetAtMs: 1_800_000_000_000, Iat: 1_800_000_000, Exp: 1_800_003_600,
	})
	if err != nil {
		t.Fatal(err)
	}
	b, err := os.ReadFile("../../../../mcp/tests/testdata/release_record_withdrawn.txt")
	if err != nil {
		t.Fatal(err)
	}
	if got := strings.TrimSpace(string(b)); got != want {
		t.Fatalf("mcp/tests/testdata/release_record_withdrawn.txt is not what this code signs; regenerate it from the same seed and times")
	}
}

// served is the record the handler answers at now, verified, with its raw payload.
func served(t *testing.T, h *Handler, pub ed25519.PublicKey, now time.Time) (core.ReleaseClaims, map[string]json.RawMessage) {
	t.Helper()
	h.Now = func() time.Time { return now }
	w := httptest.NewRecorder()
	h.ServeHTTP(w, httptest.NewRequest(http.MethodGet, "/register/v1/release", nil))
	var out struct{ Record string }
	if err := json.Unmarshal(w.Body.Bytes(), &out); err != nil || w.Code != http.StatusOK {
		t.Fatalf("%d %q: %v", w.Code, w.Body.String(), err)
	}
	claims, err := core.VerifyRelease(out.Record, pub, now)
	if err != nil {
		t.Fatal(err)
	}
	payload, err := base64.RawURLEncoding.DecodeString(strings.Split(out.Record, ".")[1])
	if err != nil {
		t.Fatal(err)
	}
	var raw map[string]json.RawMessage
	if err := json.Unmarshal(payload, &raw); err != nil {
		t.Fatal(err)
	}
	return claims, raw
}

// RT-6.30 step 2: CB_BRIDGE_RELEASE_WITHDRAWN is signed and served sorted
// and without repeats; unset, the record has no withdrawn key at all.
func TestTheWithdrawnClaimIsSignedAndServed(t *testing.T) {
	a, pub := testAttestor(t)
	setAt := time.Date(2026, 12, 3, 9, 0, 0, 0, time.UTC)
	h, err := New(testKey+"\n", "v0.110.0", " v0.10.0 ,v0.9.0,v0.10.0", a, setAt)
	if err != nil {
		t.Fatal(err)
	}
	claims, raw := served(t, h, pub, setAt.Add(time.Minute))
	if !reflect.DeepEqual(claims.Withdrawn, []string{"v0.9.0", "v0.10.0"}) || string(raw["withdrawn"]) != `["v0.9.0","v0.10.0"]` {
		t.Fatalf("withdrawn %q, raw %s", claims.Withdrawn, raw["withdrawn"])
	}
	for _, unset := range []string{"", "   "} {
		h, err = New(testKey+"\n", "v0.110.0", unset, a, setAt)
		if err != nil {
			t.Fatal(err)
		}
		claims, raw = served(t, h, pub, setAt.Add(time.Minute))
		if _, ok := raw["withdrawn"]; ok || claims.Withdrawn != nil {
			t.Fatalf("unset %q: the record carries withdrawn: %v", unset, raw)
		}
		if len(raw) != 5 {
			t.Fatalf("unset %q: the claims are not today's five: %v", unset, raw)
		}
	}
}

// RT-6.30 step 2: a withdrawn list the bridge refuses is refused at the start,
// so no record is served; the reason names the setting.
func TestAWithdrawnListIsRefusedAtTheStart(t *testing.T) {
	a, _ := testAttestor(t)
	setAt := time.Date(2026, 12, 3, 9, 0, 0, 0, time.UTC)
	var seventeen []string
	for i := 0; i < 17; i++ {
		seventeen = append(seventeen, fmt.Sprintf("v0.%d.0", i))
	}
	if _, err := New(testKey+"\n", "v1.0.0", strings.Join(seventeen[:16], ","), a, setAt); err != nil {
		t.Fatalf("16: %v", err)
	}
	for _, tc := range []struct{ version, withdrawn string }{
		{"v1.0.0", "v0.1.0,,v0.2.0"},             // an empty item
		{"v1.0.0", "v0.1.0,"},                    // a trailing comma
		{"v1.0.0", "latest"},                     // not a concrete version
		{"v1.0.0", "v0.01.0"},                    // a leading zero
		{"v1.0.0", strings.Join(seventeen, ",")}, // 17 versions
		{"v1.0.0", "v0.9.0,v1.0.0"},              // the record's own version
		{"v1.0.0", "v1.0.1"},                     // newer than the record's
	} {
		_, err := New(testKey+"\n", tc.version, tc.withdrawn, a, setAt)
		if err == nil || !strings.HasPrefix(err.Error(), "CB_BRIDGE_RELEASE_WITHDRAWN: ") {
			t.Errorf("%q beside %q: %v", tc.withdrawn, tc.version, err)
		}
	}
	// Beside latest or no version the list would reach no host: refused,
	// naming both settings.
	for _, version := range []string{"latest", ""} {
		_, err := New(testKey+"\n", version, "v0.1.0", a, setAt)
		if err == nil || !strings.HasPrefix(err.Error(),
			"CB_BRIDGE_RELEASE_WITHDRAWN needs CB_BRIDGE_RELEASE_VERSION set to v<x.y.z>") {
			t.Errorf("beside %q: %v", version, err)
		}
	}
	// Without the release signers the reason names the setting and the signers.
	for _, signers := range []string{"", "# no key\n"} {
		_, err := New(signers, "v1.0.0", "v0.1.0", a, setAt)
		if err == nil || !strings.HasPrefix(err.Error(),
			"CB_BRIDGE_RELEASE_WITHDRAWN needs CB_BRIDGE_RELEASE_SIGNERS_FILE") {
			t.Errorf("signers %q: %v", signers, err)
		}
	}
}
