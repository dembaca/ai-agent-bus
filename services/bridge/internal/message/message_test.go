package message

import "testing"

func TestDecodeAPostAndAReaction(t *testing.T) {
	m, err := Decode([]byte(`{"v":1,"kind":"post","text":"hello","props":{"a2a.kind":"TASK"}}`), "a2a.")
	if err != nil || m.Kind != Post || m.Text != "hello" || m.Root != nil {
		t.Fatalf("%+v %v", m, err)
	}
	root := uint64(7)
	m, err = Decode([]byte(`{"v":1,"kind":"post","text":"reply","root":7}`), "a2a.")
	if err != nil || m.Root == nil || *m.Root != root {
		t.Fatalf("%+v %v", m, err)
	}
	m, err = Decode([]byte(`{"v":1,"kind":"reaction","ref":3,"emoji":"thumbsup"}`), "a2a.")
	if err != nil || m.Ref == nil || *m.Ref != 3 || m.Emoji != "thumbsup" {
		t.Fatalf("%+v %v", m, err)
	}
}

func TestDecodeRefusesWhatIsNoMessage(t *testing.T) {
	for _, body := range []string{``, `{}`, `{"v":2,"kind":"post","text":"x"}`, `{"v":1,"kind":"nope"}`,
		`{"v":1,"kind":"post","text":"x","ref":1}`,
		`{"v":1,"kind":"reaction","emoji":"thumbsup"}`, `{"v":1,"kind":"reaction","ref":0,"emoji":"x"}`,
		`{"v":1,"kind":"reaction","ref":1}`, `{"v":1,"kind":"post","text":"x","root":0}`,
		`{"v":1,"v":1,"kind":"post","text":"x"}`,             // duplicate key
		`{"v":1,"kind":"post","text":"x","props":{"k":"v"}}`, // prop without the bus prefix
		`{"v":1,"kind":"post","text":"x","props":{"a2a.k":["not","simple"]}}`,
	} {
		if _, err := Decode([]byte(body), "a2a."); err == nil {
			t.Errorf("accepted %q", body)
		}
	}
	// empty text is a post on the Python side too
	if m, err := Decode([]byte(`{"v":1,"kind":"post","text":""}`), "a2a."); err != nil || m.Text != "" {
		t.Fatalf("empty text: %v", err)
	}
	// invalid UTF-8 is refused, not replaced
	if _, err := Decode([]byte("{\"v\":1,\"kind\":\"post\",\"text\":\"\xff\"}"), "a2a."); err == nil {
		t.Fatal("invalid UTF-8 accepted")
	}
}

func TestSenderIsTheLastToken(t *testing.T) {
	if got := Sender("bus.ch.home.agent-x"); got != "agent-x" {
		t.Fatalf("%q", got)
	}
}

// RT-6.42 step 13, plan B piece 7: a post may name a Mattermost post as its
// root and a reaction the Mattermost post it reacts to, never beside a
// sequence, and only by a Mattermost id.
func TestDecodeAMattermostPostNamedByItsId(t *testing.T) {
	const id = "qqqqqqqqqqqqqqqqqqqqqqqqqq"
	m, err := Decode([]byte(`{"v":1,"kind":"post","text":"on it","root":null,"mm_root":"`+id+`"}`), "a2a.")
	if err != nil || m.MMRoot != id || m.Root != nil {
		t.Fatalf("%+v %v", m, err)
	}
	m, err = Decode([]byte(`{"v":1,"kind":"unreaction","ref":null,"emoji":"eyes","mm_ref":"`+id+`"}`), "a2a.")
	if err != nil || m.MMRef != id || m.Ref != nil || m.Kind != Unreaction {
		t.Fatalf("%+v %v", m, err)
	}
	for _, body := range []string{
		`{"v":1,"kind":"post","text":"x","root":3,"mm_root":"` + id + `"}`,
		`{"v":1,"kind":"post","text":"x","mm_root":"n1:home:3"}`,
		`{"v":1,"kind":"post","text":"x","mm_root":"QQQQQQQQQQQQQQQQQQQQQQQQQQ"}`,
		`{"v":1,"kind":"post","text":"x","mm_ref":"` + id + `"}`,
		`{"v":1,"kind":"reaction","emoji":"x","ref":3,"mm_ref":"` + id + `"}`,
		`{"v":1,"kind":"reaction","emoji":"x","mm_root":"` + id + `"}`,
		`{"v":1,"kind":"reaction","emoji":"x","mm_ref":""}`,
	} {
		if _, err := Decode([]byte(body), "a2a."); err == nil {
			t.Errorf("accepted %s", body)
		}
	}
}

// RT-6.33, plan B piece 8 (#411): a post may carry 1 to 10 Mattermost file
// ids, none twice; absent or empty is no files, and nothing else carries any.
func TestDecodeAPostsFiles(t *testing.T) {
	const a, b = "aaaaaaaaaaaaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbbbbbbbbbbbb"
	m, err := Decode([]byte(`{"v":1,"kind":"post","text":"see","files":["`+a+`","`+b+`"]}`), "a2a.")
	if err != nil || len(m.Files) != 2 || m.Files[0] != a || m.Files[1] != b {
		t.Fatalf("%+v %v", m, err)
	}
	for _, body := range []string{`{"v":1,"kind":"post","text":"x"}`, `{"v":1,"kind":"post","text":"x","files":[]}`,
		`{"v":1,"kind":"post","text":"x","files":null}`, `{"v":1,"kind":"reaction","ref":3,"emoji":"x","files":[]}`} {
		if m, err := Decode([]byte(body), "a2a."); err != nil || m.Files != nil {
			t.Errorf("%s: %+v %v", body, m, err)
		}
	}
	ten := ""
	for i := 0; i < 11; i++ {
		if i > 0 {
			ten += ","
		}
		ten += `"` + string(rune('a'+i)) + `aaaaaaaaaaaaaaaaaaaaaaaaa"`
	}
	for _, body := range []string{
		`{"v":1,"kind":"post","text":"x","files":[` + ten + `]}`,  // 11 ids
		`{"v":1,"kind":"post","text":"x","files":["` + a + `x"]}`, // 27 characters
		`{"v":1,"kind":"post","text":"x","files":["AAAAAAAAAAAAAAAAAAAAAAAAAA"]}`,
		`{"v":1,"kind":"post","text":"x","files":["` + a + `","` + a + `"]}`, // twice
		`{"v":1,"kind":"post","text":"x","files":"` + a + `"}`,               // no list
		`{"v":1,"kind":"post","text":"x","files":[7]}`,
		`{"v":1,"kind":"post","text":"x","files":["` + a + `",7]}`, // one not a string
		`{"v":1,"kind":"post","text":"x","files":["` + a + `",null]}`,
		`{"v":1,"kind":"post","text":"x","files":[["` + a + `"]]}`,
		`{"v":1,"kind":"reaction","ref":3,"emoji":"x","files":["` + a + `"]}`,
		`{"v":1,"kind":"unreaction","ref":3,"emoji":"x","files":["` + a + `"]}`,
	} {
		if _, err := Decode([]byte(body), "a2a."); err == nil {
			t.Errorf("accepted %s", body)
		}
	}
}

// Mixed versions: the decoder ignores a key it does not know, as before
// #411, so a message of a newer sender with a future key is mirrored as it
// was (and a bridge before #411 read `files` that way: it mirrored the post
// without its files).
func TestDecodeIgnoresAnUnknownFutureKey(t *testing.T) {
	m, err := Decode([]byte(`{"v":1,"kind":"post","text":"hi","future":{"x":[1]}}`), "a2a.")
	if err != nil || m.Kind != Post || m.Text != "hi" || m.Files != nil {
		t.Fatalf("%+v %v", m, err)
	}
}
