package mirror

import (
	"context"
	"strings"
	"testing"
	"time"

	"github.com/dembaca/ai-agent-bus/services/bridge/internal/message"
)

// fileBot is an agent's own bot that posts files, as mm.Client does: it keeps
// what Mattermost knows of each file and attaches, like Mattermost, only
// files it uploaded to that channel and not yet attached; drop names ids
// Mattermost drops anyway.
type fileBot struct {
	fakeSink
	me      string
	facts   map[string]FileFacts
	drop    map[string]bool
	sent    [][]string // the file ids of each CreateWithFiles
	patched []string
}

func (b *fileBot) Me(context.Context) (string, error) { return b.me, nil }
func (b *fileBot) FileFacts(_ context.Context, id string) (FileFacts, error) {
	f, ok := b.facts[id]
	if !ok {
		return FileFacts{}, statusErr(404)
	}
	return f, nil
}
func (b *fileBot) CreateWithFiles(ctx context.Context, cid, text, root string, props map[string]any,
	ids []string) (string, []string, error) {
	pid, err := b.Create(ctx, cid, text, root, props)
	if err != nil {
		return "", nil, err
	}
	b.sent = append(b.sent, ids)
	var got []string
	for _, id := range ids {
		if f := b.facts[id]; !b.drop[id] && f.UserID == b.me && f.ChannelID == cid && f.PostID == "" {
			got = append(got, id)
			f.PostID = pid
			b.facts[id] = f
		}
	}
	return pid, got, nil
}
func (b *fileBot) PatchMessage(_ context.Context, _, text string) error {
	b.patched = append(b.patched, text)
	return nil
}

type fileBots struct{ own map[string]Sink }

func (f *fileBots) Bot(_ context.Context, name, _ string) Sink            { return f.own[name] }
func (f *fileBots) Unreact(context.Context, string, string, string) error { return nil }
func (f *fileBots) Forget(string)                                         {}

const (
	fileA = "aaaaaaaaaaaaaaaaaaaaaaaaaa"
	fileB = "bbbbbbbbbbbbbbbbbbbbbbbbbb"
	fileC = "cccccccccccccccccccccccccc"
	fileD = "dddddddddddddddddddddddddd"
	fileE = "eeeeeeeeeeeeeeeeeeeeeeeeee"
	fileF = "ffffffffffffffffffffffffff"
)

func filesMirror(t *testing.T) (*Mirror, *fakeSink, *fakeStore, *fileBot) {
	m, bridge, st := newMirror(t)
	bot := &fileBot{me: "u-own", facts: map[string]FileFacts{
		fileA: {UserID: "u-own", ChannelID: "chan"},
		fileB: {UserID: "u-own", ChannelID: "chan"},
	}, drop: map[string]bool{}}
	m.Bots = &fileBots{own: map[string]Sink{"agent-a": bot}}
	m.Copies = &Copies{}
	return m, bridge, st, bot
}

func copyOf(t *testing.T, m *Mirror, seq uint64) Copy {
	t.Helper()
	cp, ok, _ := m.Copies.Lookup("home", seq)
	if !ok {
		t.Fatalf("no copy recorded for %d", seq)
	}
	return cp
}

// RT-6.33, #411: a post's files go onto its copy, posted with the agent's own
// bot that uploaded them; the bridge bot posts nothing, the copy carries no
// line, and the copy result names both as attached.
func TestAPostsFilesAreAttachedWithTheOwnBot(t *testing.T) {
	m, bridge, _, bot := filesMirror(t)
	msg := message.Msg{Kind: message.Post, Text: "the report", Files: []string{fileA, fileB}}
	if err := m.Handle(context.Background(), channel, "agent-a", 5, msg); err != nil {
		t.Fatal(err)
	}
	if len(bridge.posts) != 0 || len(bot.posts) != 1 || bot.posts[0].text != "the report" {
		t.Fatalf("bridge %+v own %+v", bridge.posts, bot.posts)
	}
	if len(bot.sent) != 1 || strings.Join(bot.sent[0], ",") != fileA+","+fileB {
		t.Fatalf("sent %v", bot.sent)
	}
	cp := copyOf(t, m, 5)
	if cp.Sender != "agent-a" || cp.PostID != "mm1" || len(cp.Attached) != 2 || len(cp.Refused) != 0 {
		t.Fatalf("%+v", cp)
	}
}

// A file of another uploader, of another channel, already attached, deleted
// or unknown is not sent: the copy says how many and why, the result names
// each, and the good one is still attached.
func TestFilesThatFailTheChecksAreRefusedWithAVisibleLine(t *testing.T) {
	m, _, _, bot := filesMirror(t)
	bot.facts[fileC] = FileFacts{UserID: "u-other", ChannelID: "chan"}
	bot.facts[fileD] = FileFacts{UserID: "u-own", ChannelID: "elsewhere"}
	bot.facts[fileE] = FileFacts{UserID: "u-own", ChannelID: "chan", PostID: "older"}
	bot.facts[fileF] = FileFacts{UserID: "u-own", ChannelID: "chan", DeleteAt: 7}
	const unknown = "gggggggggggggggggggggggggg"
	msg := message.Msg{Kind: message.Post, Text: "see",
		Files: []string{fileA, fileC, fileD, fileE, fileF, unknown}}
	if err := m.Handle(context.Background(), channel, "agent-a", 6, msg); err != nil {
		t.Fatal(err)
	}
	if strings.Join(bot.sent[0], ",") != fileA {
		t.Fatalf("sent %v", bot.sent)
	}
	want := "see\n\nfiles not attached: 5 (" + WhyUploader + ", " + WhyChannel + ", " + WhyAttached +
		", " + WhyDeleted + ", " + WhyUnknown + ")"
	if bot.posts[0].text != want {
		t.Fatalf("text %q", bot.posts[0].text)
	}
	cp := copyOf(t, m, 6)
	got := map[string]string{}
	for _, r := range cp.Refused {
		got[r.ID] = r.Why
	}
	if len(cp.Attached) != 1 || cp.Attached[0] != fileA || got[fileC] != WhyUploader || got[fileD] != WhyChannel ||
		got[fileE] != WhyAttached || got[fileF] != WhyDeleted || got[unknown] != WhyUnknown {
		t.Fatalf("%+v", cp)
	}
}

// Without the agent's own bot the bridge bot posts the text as before, never
// a file, and the line says none was attached.
func TestWithoutAnOwnBotTheBridgeBotPostsTheTextWithoutFiles(t *testing.T) {
	m, bridge, _ := newMirror(t)
	m.Copies = &Copies{}
	msg := message.Msg{Kind: message.Post, Text: "see", Files: []string{fileA, fileB}}
	if err := m.Handle(context.Background(), channel, "agent-a", 7, msg); err != nil {
		t.Fatal(err)
	}
	if len(bridge.posts) != 1 ||
		bridge.posts[0].text != SenderMark+"**agent-a**\n\nsee\n\nfiles not attached: 2 ("+WhyNoBot+")" {
		t.Fatalf("%+v", bridge.posts)
	}
	cp := copyOf(t, m, 7)
	if cp.PostID != "mm1" || len(cp.Attached) != 0 || len(cp.Refused) != 2 || cp.Refused[1].Why != WhyNoBot {
		t.Fatalf("%+v", cp)
	}
}

// An id Mattermost leaves out of the created post is found by comparing its
// answer: the copy's text gets the line afterwards and the result names it.
func TestAFileMattermostDroppedIsFoundAndNamed(t *testing.T) {
	m, _, _, bot := filesMirror(t)
	bot.drop[fileB] = true
	msg := message.Msg{Kind: message.Post, Text: "see", Files: []string{fileA, fileB}}
	if err := m.Handle(context.Background(), channel, "agent-a", 8, msg); err != nil {
		t.Fatal(err)
	}
	if len(bot.patched) != 1 || bot.patched[0] != "see\n\nfiles not attached: 1 ("+WhyDropped+")" {
		t.Fatalf("patched %v", bot.patched)
	}
	cp := copyOf(t, m, 8)
	if len(cp.Attached) != 1 || cp.Attached[0] != fileA || len(cp.Refused) != 1 || cp.Refused[0] != (RefusedFile{fileB, WhyDropped}) {
		t.Fatalf("%+v", cp)
	}
}

// A replay of a mirrored post (a restart before the ack) posts nothing again.
func TestAReplayedPostWithFilesIsPostedOnce(t *testing.T) {
	m, bridge, _, bot := filesMirror(t)
	msg := message.Msg{Kind: message.Post, Text: "see", Files: []string{fileA}}
	for i := 0; i < 2; i++ {
		if err := m.Handle(context.Background(), channel, "agent-a", 9, msg); err != nil {
			t.Fatal(err)
		}
	}
	if len(bot.posts) != 1 || len(bot.sent) != 1 || len(bridge.posts) != 0 {
		t.Fatalf("own %d/%d bridge %d", len(bot.posts), len(bot.sent), len(bridge.posts))
	}
}

// A transient failure reading a file is the reader's to retry: nothing is
// posted meanwhile and nothing is recorded.
func TestATransientFileReadFailureIsRetried(t *testing.T) {
	m, _, st, bot := filesMirror(t)
	m.Bots = &fileBots{own: map[string]Sink{"agent-a": &flakyFacts{bot}}}
	err := m.Handle(context.Background(), channel, "agent-a", 10, message.Msg{Kind: message.Post, Text: "x", Files: []string{fileA}})
	if err == nil || len(bot.posts) != 0 || st.pos != 0 {
		t.Fatalf("%v posts %d pos %d", err, len(bot.posts), st.pos)
	}
	if _, ok, _ := m.Copies.Lookup("home", 10); ok {
		t.Fatal("a copy was recorded")
	}
}

type flakyFacts struct{ *fileBot }

func (f *flakyFacts) FileFacts(context.Context, string) (FileFacts, error) {
	return FileFacts{}, statusErr(503)
}

// The copy table keeps an entry CopyKeep long and at most CopyMax of them,
// and a Record wakes a waiter.
func TestTheCopyTableIsBoundedAndWakesItsWaiters(t *testing.T) {
	now := time.Unix(1000, 0)
	c := &Copies{Now: func() time.Time { return now }}
	_, ok, changed := c.Lookup("home", 1)
	if ok {
		t.Fatal("an entry before any record")
	}
	c.Record("home", 1, Copy{Sender: "a"})
	select {
	case <-changed:
	default:
		t.Fatal("the waiter was not woken")
	}
	now = now.Add(CopyKeep + time.Second)
	if _, ok, _ := c.Lookup("home", 1); ok {
		t.Fatal("an entry past CopyKeep")
	}
	for i := uint64(1); i <= CopyMax+1; i++ {
		c.Record("home", i, Copy{})
	}
	if _, ok, _ := c.Lookup("home", 1); ok {
		t.Fatal("the oldest entry above CopyMax was kept")
	}
	if _, ok, _ := c.Lookup("home", CopyMax+1); !ok {
		t.Fatal("the newest entry is gone")
	}
	var nilTable *Copies
	nilTable.Record("home", 1, Copy{}) // no table: nothing recorded, no panic
}
