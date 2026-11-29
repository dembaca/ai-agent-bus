package core

import (
	"crypto/ed25519"
	"encoding/base64"
	"encoding/json"
	"strings"
	"testing"
	"time"
)

// The crown record (RT-6.26, RT-6.38): its header, its claims in wire order,
// exp = iat + 120 s, and no other record kind passes for it.
func TestCrownSignVerify(t *testing.T) {
	a, _ := NewAttestor(vectorSeed(), 30*24*time.Hour)
	now := time.Unix(1700000000, 0)
	c := CrownClaims{ChannelID: "c1111111111111111111111111", Home: "proj-home", Holder: "agent-a",
		Owner: "anchor-a", SinceMs: 1699999000000}
	tok, err := a.SignCrown(c, now)
	if err != nil {
		t.Fatal(err)
	}
	parts := strings.Split(tok, ".")
	hdr, _ := base64.RawURLEncoding.DecodeString(parts[0])
	if want := `{"alg":"EdDSA","typ":"mm-agent-crown+jwt","kid":"` + a.Kid() + `"}`; string(hdr) != want {
		t.Fatalf("header %s, want %s", hdr, want)
	}
	pl, _ := base64.RawURLEncoding.DecodeString(parts[1])
	want := `{"channel_id":"c1111111111111111111111111","home":"proj-home","holder":"agent-a","owner":"anchor-a",` +
		`"since_ms":1699999000000,"iat":1700000000,"exp":1700000120}`
	if string(pl) != want {
		t.Fatalf("payload:\n got  %s\n want %s", pl, want)
	}
	got, err := VerifyCrown(tok, vectorPub(), now.Add(119*time.Second))
	c.Iat, c.Exp = now.Unix(), now.Unix()+120
	if err != nil || got != c {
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
	// Nobody holds it: the holder, owner and since stay on the wire, empty.
	free, _ := a.SignCrown(CrownClaims{ChannelID: "c1111111111111111111111111", Home: "proj-home"}, now)
	pl, _ = base64.RawURLEncoding.DecodeString(strings.Split(free, ".")[1])
	var m map[string]any
	if err := json.Unmarshal(pl, &m); err != nil || m["holder"] != "" || m["owner"] != "" || m["since_ms"] != 0.0 {
		t.Fatalf("free: %s", pl)
	}
}
