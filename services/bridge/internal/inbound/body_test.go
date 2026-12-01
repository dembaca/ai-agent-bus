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

// RT-6.42 steps 3 and 10: an account record decodes strictly — format v1,
// exactly its fields, no unknown or duplicate key, nothing empty; a JSON
// answer that landed on the subject is none.
func TestAnAccountRecordDecodesStrictly(t *testing.T) {
	id := strings.Repeat("a", 26)
	good := `{"v":1,"account":"` + id + `","anchor":"alice","name":"alice","approver":true,"token_iat":1,"iat":2,"exp":3}`
	rec, err := DecodeAccount([]byte(good))
	if err != nil || rec.Anchor != "alice" || !rec.Approver || rec.Exp != 3 {
		t.Fatalf("%+v %v", rec, err)
	}
	if rec, err := DecodeAccount([]byte(strings.Replace(good, `"alice","name"`, `null,"name"`, 1))); err != nil || rec.Anchor != "" {
		t.Fatalf("anchor null: %+v %v", rec, err)
	}
	for name, bad := range map[string]string{
		"empty":      ``,
		"not v1":     strings.Replace(good, `"v":1`, `"v":2`, 1),
		"unknown":    strings.Replace(good, `"exp":3`, `"exp":3,"props":{}`, 1),
		"duplicate":  strings.Replace(good, `"exp":3`, `"exp":3,"anchor":"bob"`, 1),
		"missing":    strings.Replace(good, `,"exp":3`, ``, 1),
		"null name":  strings.Replace(good, `"name":"alice"`, `"name":null`, 1),
		"bad anchor": strings.Replace(good, `"anchor":"alice"`, `"anchor":"Alice *"`, 1),
		"bad id":     strings.Replace(good, id, "x", 1),
		"trailing":   good + `{}`,
		"js answer":  `{"type":"io.nats.jetstream.api.v1.pub_ack","stream":"PRESENCE","seq":4}`,
	} {
		if _, err := DecodeAccount([]byte(bad)); err == nil {
			t.Errorf("%s decoded: %s", name, bad)
		}
	}
}
