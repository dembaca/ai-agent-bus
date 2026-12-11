package core

import (
	"crypto/ed25519"
	"encoding/json"
	"strings"
	"testing"
	"time"
)

const (
	mandateVectorHeader  = `{"alg":"EdDSA","typ":"mm-agent-mandate+jwt","kid":"Vkdap1RjR0wChd9d"}`
	mandateVectorPayload = `{"channel_id":"c0000000000000000000000000","home":"c1111111111111111111111111","set_by":"alice","set_by_id":"u0000000000000000000000000","set_at_ms":1699999000000,"until":"2023-12-01","note":"ship it","iat":1700000000,"exp":1700003600}`
)

func mandateVectorClaims() MandateClaims {
	return MandateClaims{ChannelID: "c0000000000000000000000000", Home: "c1111111111111111111111111", SetBy: "alice",
		SetByID: "u0000000000000000000000000", SetAtMs: 1699999000000, Until: "2023-12-01", Note: "ship it", Iat: 1700000000, Exp: 1700003600}
}

func TestMandateSignVerify(t *testing.T) {
	a, _ := NewAttestor(vectorSeed(), 30*24*time.Hour)
	pb, err := json.Marshal(mandateVectorClaims())
	if err != nil || string(pb) != mandateVectorPayload {
		t.Fatalf("payload:\n got  %s\n want %s", pb, mandateVectorPayload)
	}
	tok, err := a.SignMandateExact(mandateVectorClaims())
	if err != nil {
		t.Fatal(err)
	}
	want := b64.EncodeToString([]byte(mandateVectorHeader)) + "." + b64.EncodeToString([]byte(mandateVectorPayload))
	if len(tok) <= len(want) || tok[:len(want)] != want {
		t.Fatal("header or payload segment differs")
	}
	c, err := VerifyMandate(tok, vectorPub(), time.Unix(1700000000, 0))
	if err != nil || c != mandateVectorClaims() {
		t.Fatalf("verify: %+v %v", c, err)
	}
	if _, err := VerifyMandate(tok, vectorPub(), time.Unix(1700003600, 0)); err == nil {
		t.Fatal("expired record accepted")
	}
	bad := []byte(tok)
	bad[len(bad)-3] ^= 1
	if _, err := VerifyMandate(string(bad), vectorPub(), time.Unix(1700000000, 0)); err == nil {
		t.Fatal("tampered record accepted")
	}
	other := ed25519.NewKeyFromSeed(make([]byte, 32)).Public().(ed25519.PublicKey)
	if _, err := VerifyMandate(tok, other, time.Unix(1700000000, 0)); err == nil {
		t.Fatal("wrong key accepted")
	}
	// Empty until and note stay on the wire as empty strings.
	empty := mandateVectorClaims()
	empty.Until, empty.Note = "", ""
	pb, _ = json.Marshal(empty)
	if !strings.Contains(string(pb), `"until":"","note":"","iat"`) {
		t.Fatalf("empty fields: %s", pb)
	}
	// home_name follows home (RT-6.26); a claims value without it signs the
	// old payload above, byte for byte.
	named := mandateVectorClaims()
	named.HomeName = "proj-home"
	pb, _ = json.Marshal(named)
	if !strings.Contains(string(pb), `"home":"c1111111111111111111111111","home_name":"proj-home","set_by"`) {
		t.Fatalf("home_name: %s", pb)
	}
}

// Same key, different typ: no record passes as another kind.
func TestMandateAndOtherRecordsAreNotInterchangeable(t *testing.T) {
	a, _ := NewAttestor(vectorSeed(), time.Hour)
	now := time.Unix(1700000000, 0)
	mandate, _ := a.SignMandateExact(mandateVectorClaims())
	mode, _ := a.SignModeExact(modeVectorClaims())
	att, _ := a.SignExact(vectorClaims())
	if _, err := VerifyMode(mandate, vectorPub(), now); err == nil {
		t.Fatal("mandate accepted as mode record")
	}
	if _, err := VerifyAttestation(mandate, vectorPub(), now); err == nil {
		t.Fatal("mandate accepted as attestation")
	}
	if _, err := VerifyMandate(mode, vectorPub(), now); err == nil {
		t.Fatal("mode record accepted as mandate")
	}
	if _, err := VerifyMandate(att, vectorPub(), time.Unix(1798761600, 0)); err == nil {
		t.Fatal("attestation accepted as mandate")
	}
	// A wrong typ with a valid signature.
	wrong, err := a.signJWS("mm-agent-other+jwt", mandateVectorClaims())
	if err != nil {
		t.Fatal(err)
	}
	if _, err := VerifyMandate(wrong, vectorPub(), now); err == nil {
		t.Fatal("wrong typ accepted")
	}
}
