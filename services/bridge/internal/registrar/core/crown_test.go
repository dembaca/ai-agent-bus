package core

import (
	"crypto/ed25519"
	"encoding/base64"
	"encoding/json"
	"reflect"
	"strings"
	"testing"
	"time"
)

// The crown record (RT-6.26, RT-6.38 step 11): its versioned header, its
// claims in wire order (the ordered candidates, truncated), exp = iat + 120 s,
// and no other record kind passes for it, the first, one-holder form included.
func TestCrownSignVerify(t *testing.T) {
	a, _ := NewAttestor(vectorSeed(), 30*24*time.Hour)
	now := time.Unix(1700000000, 0)
	c := CrownClaims{ChannelID: "c1111111111111111111111111", Home: "proj-home", Candidates: []CrownCandidate{
		{Name: "agent-x", Owner: "carol", SinceMs: 1699998000000},
		{Name: "agent-a", Owner: "anchor-a", SinceMs: 1699999000000},
	}}
	tok, err := a.SignCrown(c, now)
	if err != nil {
		t.Fatal(err)
	}
	parts := strings.Split(tok, ".")
	hdr, _ := base64.RawURLEncoding.DecodeString(parts[0])
	if want := `{"alg":"EdDSA","typ":"mm-agent-crown2+jwt","kid":"` + a.Kid() + `"}`; string(hdr) != want {
		t.Fatalf("header %s, want %s", hdr, want)
	}
	pl, _ := base64.RawURLEncoding.DecodeString(parts[1])
	want := `{"channel_id":"c1111111111111111111111111","home":"proj-home","candidates":[` +
		`{"name":"agent-x","owner":"carol","since_ms":1699998000000},` +
		`{"name":"agent-a","owner":"anchor-a","since_ms":1699999000000}],` +
		`"truncated":false,"iat":1700000000,"exp":1700000120}`
	if string(pl) != want {
		t.Fatalf("payload:\n got  %s\n want %s", pl, want)
	}
	got, err := VerifyCrown(tok, vectorPub(), now.Add(119*time.Second))
	c.Iat, c.Exp = now.Unix(), now.Unix()+120
	if err != nil || !reflect.DeepEqual(got, c) {
		t.Fatalf("verify: %+v %v", got, err)
	}
	if _, err := VerifyCrown(tok, vectorPub(), now.Add(CrownTTL)); err == nil {
		t.Fatal("expired record accepted")
	}
	other := ed25519.NewKeyFromSeed(make([]byte, 32)).Public().(ed25519.PublicKey)
	if _, err := VerifyCrown(tok, other, now); err == nil {
		t.Fatal("wrong key accepted")
	}
	if _, err := VerifyMandate(tok, vectorPub(), now); err == nil {
		t.Fatal("a crown record passed as a mandate")
	}
	mand, _ := a.SignMandate(mandateVectorClaims(), now)
	if _, err := VerifyCrown(mand, vectorPub(), now); err == nil {
		t.Fatal("a mandate record passed as a crown record")
	}
	old, _ := a.signJWS("mm-agent-crown+jwt", c)
	if _, err := VerifyCrown(old, vectorPub(), now); err == nil {
		t.Fatal("the first, one-holder typ passed as the candidate list")
	}
	// Nobody: an empty list on the wire, never null, and no holder fields.
	free, _ := a.SignCrown(CrownClaims{ChannelID: "c1111111111111111111111111", Home: "proj-home"}, now)
	pl, _ = base64.RawURLEncoding.DecodeString(strings.Split(free, ".")[1])
	var m map[string]any
	if err := json.Unmarshal(pl, &m); err != nil || m["truncated"] != false || m["holder"] != nil {
		t.Fatalf("free: %s", pl)
	}
	if l, ok := m["candidates"].([]any); !ok || len(l) != 0 {
		t.Fatalf("free candidates: %s", pl)
	}
	// More than the cap is never signed: the caller cuts the list and says so.
	many := CrownClaims{ChannelID: "c1111111111111111111111111", Home: "proj-home",
		Candidates: make([]CrownCandidate, MaxCrownCandidates+1)}
	if _, err := a.SignCrown(many, now); err == nil {
		t.Fatal("17 candidates signed")
	}
}
