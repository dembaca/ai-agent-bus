package core

import (
	"crypto/ed25519"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"testing"
	"time"
)

const (
	modeVectorHeader  = `{"alg":"EdDSA","typ":"mm-agent-mode+jwt","kid":"Vkdap1RjR0wChd9d"}`
	modeVectorPayload = `{"channel_id":"c0000000000000000000000000","mode":"coordinator","set_by":"alice","set_by_id":"u0000000000000000000000000","set_at_ms":1699999000000,"iat":1700000000,"exp":1700003600}`
	// modeVectorHash is the start of sha256(record) hex; the bus checks the same.
	modeVectorHash = "8663e8575e142e7c"
)

func modeVectorClaims() ModeClaims {
	return ModeClaims{ChannelID: "c0000000000000000000000000", Mode: ModeCoordinator, SetBy: "alice",
		SetByID: "u0000000000000000000000000", SetAtMs: 1699999000000, Iat: 1700000000, Exp: 1700003600}
}

func vectorPub() ed25519.PublicKey {
	return ed25519.NewKeyFromSeed(vectorSeed()).Public().(ed25519.PublicKey)
}

func TestModeInteropVector(t *testing.T) {
	a, err := NewAttestor(vectorSeed(), 30*24*time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	if a.Kid() != vectorKid {
		t.Fatalf("kid %q", a.Kid())
	}
	pb, err := json.Marshal(modeVectorClaims())
	if err != nil || string(pb) != modeVectorPayload {
		t.Fatalf("payload:\n got  %s\n want %s", pb, modeVectorPayload)
	}
	tok, err := a.SignModeExact(modeVectorClaims())
	if err != nil {
		t.Fatal(err)
	}
	want := b64.EncodeToString([]byte(modeVectorHeader)) + "." + b64.EncodeToString([]byte(modeVectorPayload))
	if len(tok) <= len(want) || tok[:len(want)] != want {
		t.Fatal("header or payload segment differs from the vector")
	}
	sum := sha256.Sum256([]byte(tok))
	if got := hex.EncodeToString(sum[:])[:16]; got != modeVectorHash {
		t.Fatalf("record hash prefix %s", got)
	}
	c, err := VerifyMode(tok, vectorPub(), time.Unix(1700000000, 0))
	if err != nil || c != modeVectorClaims() {
		t.Fatalf("verify: %+v %v", c, err)
	}
	if _, err := VerifyMode(tok, vectorPub(), time.Unix(1700003600, 0)); err == nil {
		t.Fatal("expired record accepted")
	}
	bad := []byte(tok)
	bad[len(bad)-3] ^= 1
	if _, err := VerifyMode(string(bad), vectorPub(), time.Unix(1700000000, 0)); err == nil {
		t.Fatal("tampered record accepted")
	}
}

// Same key, different typ: neither record passes as the other.
func TestModeAndAttestationAreNotInterchangeable(t *testing.T) {
	a, _ := NewAttestor(vectorSeed(), time.Hour)
	mode, err := a.SignModeExact(modeVectorClaims())
	if err != nil {
		t.Fatal(err)
	}
	if _, err := VerifyAttestation(mode, vectorPub(), time.Unix(1700000000, 0)); err == nil {
		t.Fatal("mode record accepted as attestation")
	}
	att, err := a.SignExact(vectorClaims())
	if err != nil {
		t.Fatal(err)
	}
	if _, err := VerifyMode(att, vectorPub(), time.Unix(1798761600, 0)); err == nil {
		t.Fatal("attestation accepted as mode record")
	}
}
