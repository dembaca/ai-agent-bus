package core

import (
	"encoding/json"
	"reflect"
	"testing"
	"time"
)

const (
	debugVectorHeader  = `{"alg":"EdDSA","typ":"mm-agent-debug+jwt","kid":"Vkdap1RjR0wChd9d"}`
	debugVectorPayload = `{"channel_id":"c0000000000000000000000000","categories":["wake","sig"],"set_by":"alice","set_by_id":"u0000000000000000000000000","set_at_ms":1699999000000,"until_ms":1700002600000,"iat":1700000000,"exp":1700003600}`
)

func debugVectorClaims() DebugClaims {
	return DebugClaims{ChannelID: "c0000000000000000000000000", Categories: []string{"wake", "sig"}, SetBy: "alice",
		SetByID: "u0000000000000000000000000", SetAtMs: 1699999000000, UntilMs: 1700002600000, Iat: 1700000000, Exp: 1700003600}
}

func TestDebugSignVerify(t *testing.T) {
	a, _ := NewAttestor(vectorSeed(), 30*24*time.Hour)
	pb, err := json.Marshal(debugVectorClaims())
	if err != nil || string(pb) != debugVectorPayload {
		t.Fatalf("payload:\n got  %s\n want %s", pb, debugVectorPayload)
	}
	tok, err := a.SignDebugExact(debugVectorClaims())
	if err != nil {
		t.Fatal(err)
	}
	want := b64.EncodeToString([]byte(debugVectorHeader)) + "." + b64.EncodeToString([]byte(debugVectorPayload))
	if len(tok) <= len(want) || tok[:len(want)] != want {
		t.Fatal("header or payload segment differs")
	}
	c, err := VerifyDebug(tok, vectorPub(), time.Unix(1700000000, 0))
	if err != nil || !reflect.DeepEqual(c, debugVectorClaims()) {
		t.Fatalf("verify: %+v %v", c, err)
	}
	if _, err := VerifyDebug(tok, vectorPub(), time.Unix(1700003600, 0)); err == nil {
		t.Fatal("expired record accepted")
	}
	bad := []byte(tok)
	bad[len(bad)-3] ^= 1
	if _, err := VerifyDebug(string(bad), vectorPub(), time.Unix(1700000000, 0)); err == nil {
		t.Fatal("tampered record accepted")
	}
	// SignDebug: exp is the signature's freshness, an hour, whatever until_ms says.
	now := time.Unix(1700000000, 0)
	tok, _ = a.SignDebug(DebugClaims{ChannelID: "c0000000000000000000000000", Categories: []string{"wake"}, UntilMs: now.Add(24 * time.Hour).UnixMilli()}, now)
	if c, err := VerifyDebug(tok, vectorPub(), now); err != nil || c.Iat != now.Unix() || c.Exp != now.Unix()+3600 {
		t.Fatalf("SignDebug: %+v %v", c, err)
	}
}

// Same key, different typ: no record passes as another kind.
func TestDebugAndOtherRecordsAreNotInterchangeable(t *testing.T) {
	a, _ := NewAttestor(vectorSeed(), time.Hour)
	now := time.Unix(1700000000, 0)
	debug, _ := a.SignDebugExact(debugVectorClaims())
	mode, _ := a.SignModeExact(modeVectorClaims())
	mandate, _ := a.SignMandateExact(mandateVectorClaims())
	if _, err := VerifyMode(debug, vectorPub(), now); err == nil {
		t.Fatal("debug accepted as mode record")
	}
	if _, err := VerifyMandate(debug, vectorPub(), now); err == nil {
		t.Fatal("debug accepted as mandate")
	}
	if _, err := VerifyAttestation(debug, vectorPub(), now); err == nil {
		t.Fatal("debug accepted as attestation")
	}
	if _, err := VerifyDebug(mode, vectorPub(), now); err == nil {
		t.Fatal("mode record accepted as debug")
	}
	if _, err := VerifyDebug(mandate, vectorPub(), now); err == nil {
		t.Fatal("mandate accepted as debug")
	}
}
