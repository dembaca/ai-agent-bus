package inbound

import (
	"encoding/json"
	"fmt"
	"strings"
	"testing"
	"unicode/utf8"
)

// RT-6.42 step 2: a text over 16 000 runes is cut there, and further until
// the body fits the stream's 64 KiB, and marked cut.
func TestALongTextIsCutToFitAndMarked(t *testing.T) {
	short, err := EncodePost(PostBody{Text: "hi", Name: "alice", MM: strings.Repeat("a", 26)})
	if err != nil || strings.Contains(string(short), "cut") {
		t.Fatalf("%s %v", short, err)
	}
	for _, text := range []string{strings.Repeat("ä", 20000), strings.Repeat("\u0001", 16000), strings.Repeat("😀", 16001)} {
		raw, err := EncodePost(PostBody{Text: text, Name: "alice", MM: strings.Repeat("a", 26)})
		if err != nil {
			t.Fatal(err)
		}
		var body PostBody
		if err := json.Unmarshal(raw, &body); err != nil {
			t.Fatal(err)
		}
		if len(raw) > MaxBody || !body.Cut || utf8.RuneCountInString(body.Text) > MaxText || body.Text == "" {
			t.Fatalf("%d bytes, cut %v, %d runes", len(raw), body.Cut, utf8.RuneCountInString(body.Text))
		}
	}
}

// RT-6.42 step 2, RT-6.33 step 5, plan B piece 15: a body's `files` are the
// files' Mattermost ids, at most MaxFiles of them and only ids; a count keeps
// the shape an older host reads.
func TestAPostsFilesAreTheIDsAndAreBounded(t *testing.T) {
	ids := make([]string, MaxFiles+2)
	for i := range ids {
		ids[i] = fmt.Sprintf("%026d", i+1)
	}
	type wire struct {
		Files json.RawMessage `json:"files"`
	}
	decode := func(raw []byte) wire {
		t.Helper()
		var w wire
		if err := json.Unmarshal(raw, &w); err != nil {
			t.Fatal(err)
		}
		return w
	}
	raw, err := EncodePost(PostBody{Text: "see", Name: "alice", MM: ids[0], Files: ids})
	if err != nil {
		t.Fatal(err)
	}
	var got []string
	if err := json.Unmarshal(decode(raw).Files, &got); err != nil || len(got) != MaxFiles {
		t.Fatalf("%v %v", got, err)
	}
	// a value that is no Mattermost id is left out, and a repeated one named once
	raw, err = EncodePost(PostBody{Text: "see", Name: "alice", MM: ids[0],
		Files: []string{ids[0], "short", strings.Repeat("A", 26), ids[1], ids[0]}})
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(decode(raw).Files, &got); err != nil || len(got) != 2 || got[1] != ids[1] {
		t.Fatalf("%v %v", got, err)
	}
	raw, err = EncodePost(PostBody{Text: "see", Name: "alice", MM: ids[0], Files: 2})
	if err != nil {
		t.Fatal(err)
	}
	var count int
	if err := json.Unmarshal(decode(raw).Files, &count); err != nil || count != 2 {
		t.Fatalf("%d %v", count, err)
	}
}

// RT-6.42 step 2: a text cut to fit keeps a long list of ids, and the body fits
// the stream's 64 KiB.
func TestALongTextIsCutWithTheFileIDs(t *testing.T) {
	ids := make([]string, MaxFiles)
	for i := range ids {
		ids[i] = fmt.Sprintf("%026d", i+1)
	}
	raw, err := EncodePost(PostBody{Text: strings.Repeat("x", 20000), Name: "alice",
		MM: ids[0], Files: ids})
	if err != nil {
		t.Fatal(err)
	}
	var body struct {
		Text  string   `json:"text"`
		Files []string `json:"files"`
		Cut   bool     `json:"cut"`
	}
	if err := json.Unmarshal(raw, &body); err != nil {
		t.Fatal(err)
	}
	if len(raw) > MaxBody || !body.Cut || len(body.Files) != MaxFiles || body.Text == "" {
		t.Fatalf("%d bytes, cut %v, %d files, %d runes", len(raw), body.Cut, len(body.Files),
			utf8.RuneCountInString(body.Text))
	}
}

// RT-6.42 step 4: the sender token is the anchor with "." as "~", "-" when
// the account is bound to nobody.
func TestTheSenderToken(t *testing.T) {
	if SenderToken("") != "-" || SenderToken("a.b.c") != "a~b~c" {
		t.Fatal(SenderToken(""), SenderToken("a.b.c"))
	}
}

// RT-6.42 steps 3 and 10 (ADR-032): an identity record decodes strictly —
// format v1, its fields (ldap_id may be left out) and no other, no unknown or
// duplicate key, nothing empty, an anchor that fits, and a subject whose token
// is the anchor with "." as "~"; a JSON answer that landed on the subject is none.
func TestAnIdentityRecordDecodesStrictly(t *testing.T) {
	const subj = "presence.identity.alice~example.v1"
	good := `{"v":1,"sub":"sub-a","anchor":"alice.example","ldap_id":"l-1","approver":true,"token_iat":1,"iat":2,"exp":3}`
	rec, err := DecodeIdentity(subj, []byte(good))
	if err != nil || rec.Anchor != "alice.example" || rec.Sub != "sub-a" || rec.LdapID != "l-1" || !rec.Approver ||
		rec.TokenIat != 1 || rec.Iat != 2 || rec.Exp != 3 {
		t.Fatalf("%+v %v", rec, err)
	}
	noLdap := strings.Replace(good, `"ldap_id":"l-1",`, ``, 1)
	if rec, err := DecodeIdentity(subj, []byte(noLdap)); err != nil || rec.LdapID != "" {
		t.Fatalf("ldap_id left out: %+v %v", rec, err)
	}
	for name, bad := range map[string]string{
		"empty":       ``,
		"not v1":      strings.Replace(good, `"v":1`, `"v":2`, 1),
		"unknown":     strings.Replace(good, `"exp":3`, `"exp":3,"account":"x"`, 1),
		"duplicate":   strings.Replace(good, `"exp":3`, `"exp":3,"sub":"sub-b"`, 1),
		"dup ldap":    strings.Replace(good, `"exp":3`, `"exp":3,"ldap_id":"l-2"`, 1),
		"missing":     strings.Replace(good, `,"exp":3`, ``, 1),
		"null sub":    strings.Replace(good, `"sub":"sub-a"`, `"sub":null`, 1),
		"empty sub":   strings.Replace(good, `"sub":"sub-a"`, `"sub":""`, 1),
		"null anchor": strings.Replace(good, `"anchor":"alice.example"`, `"anchor":null`, 1),
		"bad anchor":  strings.Replace(good, `"anchor":"alice.example"`, `"anchor":"Alice *"`, 1),
		"other token": strings.Replace(good, `"anchor":"alice.example"`, `"anchor":"bob"`, 1),
		"trailing":    good + `{}`,
		"js answer":   `{"type":"io.nats.jetstream.api.v1.pub_ack","stream":"PRESENCE","seq":4}`,
	} {
		if _, err := DecodeIdentity(subj, []byte(bad)); err == nil {
			t.Errorf("%s decoded: %s", name, bad)
		}
	}
	// the subject's token must be the anchor's: "." as "~", nothing else
	for _, bad := range []string{"presence.identity.alice.example.v1", "presence.identity.alice.example",
		"presence.identity.bob.v1", "presence.account.mattermost.alice~example.v1", "presence.identity..v1"} {
		if _, err := DecodeIdentity(bad, []byte(good)); err == nil {
			t.Errorf("subject %q accepted", bad)
		}
	}
}
