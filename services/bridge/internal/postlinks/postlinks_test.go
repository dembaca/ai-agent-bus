package postlinks

import (
	"context"
	"errors"
	"fmt"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/dembaca/choirbus/services/bridge/internal/mirror"
)

const (
	idA   = "c4pfa6xjcb8gxmn16nr4byhbxa" // a post of the home (c1)
	idB   = "g3dwjmgg7t8qzjwdcp1ig86nce" // a post of the guest channel (c2)
	idOut = "tmdbhnp13byw8cq1j3n6ci9hqr" // a post of a channel the bridge does not serve
	idBot = "kohry2ihossgjbarbq4yr37ip0" // 26 characters, but a user: no such post
	home  = "c1"                         // the channel the text is mirrored into
)

// id26 makes a 26-character id of a name.
func id26(name string) string { return name + strings.Repeat("0", 25-len(name)) + "a" }

type fakeReader struct {
	posts map[string]Post
	reads map[string]int
	block bool // a read waits for its context to end
}

func (f *fakeReader) Read(ctx context.Context, id string) (Post, error) {
	f.reads[id]++
	if f.block {
		<-ctx.Done()
		return Post{}, ctx.Err()
	}
	p, ok := f.posts[id]
	if !ok {
		return Post{}, errors.New("no such post")
	}
	return p, nil
}

func (f *fakeReader) total() int {
	n := 0
	for _, c := range f.reads {
		n += c
	}
	return n
}

// fakeCopies is the bridge's map: "home:seq" -> the Mattermost post, and how often it was asked.
type fakeCopies struct {
	copies map[string]string
	calls  int
}

func (f *fakeCopies) Copy(_ context.Context, h string, seq uint64) (string, bool, error) {
	f.calls++
	id, ok := f.copies[h+":"+strconv.FormatUint(seq, 10)]
	return id, ok, nil
}

func newLinker() (*Linker, *fakeReader) {
	rd := &fakeReader{reads: map[string]int{}, posts: map[string]Post{
		idA:             {ID: idA, ChannelID: "c1", Message: "Go to merge #489 into release/0.108.0 once its CI is green?", CreateAt: 1796200000000},
		idB:             {ID: idB, ChannelID: "c2", Message: mirror.SenderMark + "**agent-x**\n\nRESULT · the read is ok", CreateAt: 1796200060000},
		idOut:           {ID: idOut, ChannelID: "private", Message: "secret plans of another channel"},
		id26("deleted"): {ID: id26("deleted"), ChannelID: "c1", Message: "gone", DeleteAt: 5},
		id26("system"):  {ID: id26("system"), ChannelID: "c1", Message: "joined", Type: "system_join_channel"},
		id26("empty"):   {ID: id26("empty"), ChannelID: "c2", Message: "👍", CreateAt: 1796200120000},
	}}
	return &Linker{Team: "agents", Reader: rd,
		Copies: &fakeCopies{copies: map[string]string{"home:7": idA, "other:3": idB}},
		Channels: func(context.Context) (map[string]string, error) {
			return map[string]string{"c1": "web-app", "c2": "core-infra"}, nil
		}}, rd
}

func rewrite(l *Linker, text string) string { return l.Rewrite(context.Background(), home, text) }

func TestAMattermostPostIdBecomesAReadableRelativePermalinkInItsOwnChannel(t *testing.T) {
	l, _ := newLinker()
	got := rewrite(l, "see "+idA+".")
	want := "see [Go to merge #489 into release/0.108.0 once its…](/agents/pl/" + idA + ")."
	if got != want {
		t.Fatalf("got  %q\nwant %q", got, want)
	}
	if strings.Contains(got, "["+idA) || strings.Contains(got, "(http") {
		t.Fatalf("the id is the text or the link is absolute: %q", got)
	}
}

func TestThePostsStartIsQuotedOnlyInItsOwnChannel(t *testing.T) {
	l, _ := newLinker()
	// idB is a post of c2; the text is mirrored into c1: no start of it, only where and when
	got := rewrite(l, "see "+idB)
	if strings.Contains(got, "RESULT") || strings.Contains(got, "read is ok") {
		t.Fatalf("the start of a post of another channel was quoted: %q", got)
	}
	if got != "see [post in core-infra at 2026-12-02 08:27 UTC](/agents/pl/"+idB+")" {
		t.Fatalf("%q", got)
	}
	// the same post, mirrored into its own channel c2, is quoted
	own := l.Rewrite(context.Background(), "c2", "see "+idB)
	if !strings.Contains(own, "[RESULT · the read is ok](") {
		t.Fatalf("the own channel gets the start: %q", own)
	}
	// a NATS id naming a copy in another channel is no way round it
	via := rewrite(l, "n1:other:3")
	if strings.Contains(via, "RESULT") || !strings.HasPrefix(via, "[post in core-infra at ") {
		t.Fatalf("%q", via)
	}
	// the cache serves both channels from one read, each by its own rule
	if again := l.Rewrite(context.Background(), "c2", "n1:other:3"); !strings.Contains(again, "RESULT") {
		t.Fatalf("%q", again)
	}
}

func TestANATSIdLinksTheCopyTheBridgeMadeAndStaysTextWithoutOne(t *testing.T) {
	l, _ := newLinker()
	got := rewrite(l, "thread n1:home:7 but n1:home:8 and n1:nowhere:7")
	if !strings.Contains(got, "thread [Go to merge #489") || !strings.Contains(got, "(/agents/pl/"+idA+")") {
		t.Fatalf("the copy is not linked: %q", got)
	}
	if !strings.Contains(got, "but n1:home:8 and n1:nowhere:7") {
		t.Fatalf("an id without a copy must stay text: %q", got)
	}
}

func TestWhatIsNoLinkablePostStaysText(t *testing.T) {
	l, _ := newLinker()
	for _, id := range []string{idBot, idOut, id26("deleted"), id26("system"), "c1" + strings.Repeat("0", 24)} {
		text := "the id " + id + " here"
		if got := rewrite(l, text); got != text {
			t.Errorf("%s was linked: %q", id, got)
		}
	}
	if got := rewrite(l, idOut); strings.Contains(got, "secret") {
		t.Fatalf("leaked: %q", got)
	}
}

func TestAPostWithoutTextToShowSaysWhereAndWhen(t *testing.T) {
	l, _ := newLinker()
	got := l.Rewrite(context.Background(), "c2", id26("empty"))
	if got != "[post in core-infra at 2026-12-02 08:28 UTC](/agents/pl/"+id26("empty")+")" {
		t.Fatalf("%q", got)
	}
}

func TestCodeLinksAndWordsThatRunIntoAnIdStayAsWritten(t *testing.T) {
	l, _ := newLinker()
	for _, text := range []string{
		"`" + idA + "`",
		"inline `x " + idA + "` end",
		"``double `tick` " + idA + "``",
		"a span `over\n" + idA + "\nthe line break` ends",
		"```\n" + idA + "\n```\nafter",
		"~~~\n" + idA + "\n~~~\nafter",
		"```go\n" + idA + "\n```",
		"text\n\n    " + idA + "\n    more",
		"\t" + idA,
		"https://chat.example.com/agents/pl/" + idA,
		"https://example.com/a." + idA,
		"https://example.com/a," + idA + " x",
		"https://example.com/a:" + idA,
		"https://example.com/a;" + idA,
		"https://example.com/a(" + idA + ")",
		"www.example.com/x." + idA,
		"<https://example.com/" + idA + ">",
		"[the post](" + idA + ")",
		"[" + idA + "](https://example.com/x)!",
		"[see post " + idA + " here](https://example.com/x)",
		"![alt " + idA + "](https://example.com/i.png)",
		"[a link](https://example.com \"title " + idA + "\")",
		"[ref]: https://example.com/" + idA,
		"<b>" + idA + "</b>",
		"<span title=\"x\">" + idA,
		idA + "@example.com",
		"mailto:" + idA,
		"user.name." + idA,
		"example." + idA,
		"[nested [brackets] " + idA + " here](https://example.com)",
		"[text over\na line " + idA + " break](https://example.com)",
		"[reference " + idA + " text][ref]\n\n[ref]: https://example.com",
		"abc" + idA,
		idA + "abc",
		"x_" + idA,
		idA + "-x",
		"?post=" + idA,
		"!" + idA,
		"n1:home:7:3",
		"an unclosed `" + idA,
	} {
		if got := rewrite(l, text); got != text {
			t.Errorf("%q was changed to %q", text, got)
		}
	}
	// prose around code is still linked
	got := rewrite(l, "`"+idB+"` is code, "+idA+" is not")
	if !strings.Contains(got, "`"+idB+"` is code") || !strings.Contains(got, "(/agents/pl/"+idA+")") {
		t.Fatalf("%q", got)
	}
	// prose after a closed fence is linked again
	if got := rewrite(l, "```\n"+idB+"\n```\nnow "+idA); !strings.Contains(got, "\nnow [Go to merge") {
		t.Fatalf("%q", got)
	}
}

func TestTheStartOfAPostCannotBreakTheLinkNotifyAnyoneOrCarryAnAddress(t *testing.T) {
	l, rd := newLinker()
	rd.posts[idA] = Post{ID: idA, ChannelID: "c1", CreateAt: 1,
		Message: "# **hi** [click](http://evil) @channel `x` <b>‮​\x00 see https://evil.example/x?y=1 ok"}
	got := rewrite(l, idA)
	inner := got[1:strings.LastIndex(got, "](")]
	for _, bad := range []string{"@", "*", "`", "<", "‮", "​", "\x00", "]", "://", "evil.example"} {
		if strings.Contains(inner, bad) {
			t.Errorf("label holds %q: %q", bad, got)
		}
	}
	if inner != "# hi channel x b see ok" {
		t.Fatalf("%q", inner)
	}
}

func TestStartCutsAtAWordAndNeedsSomethingToRead(t *testing.T) {
	if got := Start(strings.Repeat("word ", 30)); !strings.HasSuffix(got, "word…") || len([]rune(got)) > labelRunes+1 {
		t.Fatalf("%q", got)
	}
	if Start("👍") != "" || Start("  \n ") != "" || Start(mirror.SenderMark+"**a**") != "" || Start("https://x.example/a/b") != "" {
		t.Fatal("nothing to read must give no start")
	}
	if got := Start(mirror.SenderMark + "**agent-a**\n\nthe real text"); got != "the real text" {
		t.Fatalf("the sender line is no part of the start: %q", got)
	}
}

func TestLookupsAreCachedAndCountedNotOnlyTheLinks(t *testing.T) {
	l, rd := newLinker()
	_ = rewrite(l, strings.Join([]string{idA, idA, idBot, idBot}, " "))
	_ = rewrite(l, idA+" "+idBot)
	if rd.reads[idA] != 1 || rd.reads[idBot] != 1 {
		t.Fatalf("reads: %v (a hit and a miss are kept for a while)", rd.reads)
	}
	// 300 distinct ids that are no post: at most maxLookups reads, not 300
	l, rd = newLinker()
	var ids []string
	for i := 0; i < 300; i++ {
		ids = append(ids, fmt.Sprintf("%026d", i))
	}
	_ = rewrite(l, strings.Join(ids, " "))
	if rd.total() > maxLookups {
		t.Fatalf("%d reads for one post, the bound is %d", rd.total(), maxLookups)
	}
	// at most maxLinks ids of one post are linked
	l, _ = newLinker()
	many := strings.Repeat(idA+" ", maxLinks+3)
	if n := strings.Count(rewrite(l, many), "/agents/pl/"); n != maxLinks {
		t.Fatalf("linked %d, want %d", n, maxLinks)
	}
	var nilLinker *Linker
	if got := nilLinker.Rewrite(context.Background(), home, idA); got != idA {
		t.Fatal("a nil linker must leave the text")
	}
}

func TestAnIdAlreadyCachedStillLinksAfterTheLookupsAreSpentAndACopyIsCached(t *testing.T) {
	l, rd := newLinker()
	_ = rewrite(l, idA+" n1:home:7") // both cached now
	var misses []string
	for i := 0; i < maxLookups+5; i++ {
		misses = append(misses, fmt.Sprintf("%026d", i))
	}
	text := strings.Join(misses, " ") + " then " + idA + " and n1:home:7 and " + idB
	got := rewrite(l, text)
	if strings.Count(got, "(/agents/pl/"+idA+")") != 2 {
		t.Fatalf("a cached id after ten misses must link, and so its copy: %q", got[len(got)-200:])
	}
	if strings.Contains(got, "(/agents/pl/"+idB+")") {
		t.Fatal("an uncached id after the lookups were spent was read")
	}
	if rd.reads[idA] != 1 {
		t.Fatalf("idA was read %d times", rd.reads[idA])
	}
	// a NATS id's copy is asked of the map once, then it is cached
	l, _ = newLinker()
	copies := l.Copies.(*fakeCopies)
	_ = rewrite(l, "n1:home:7")
	_ = rewrite(l, "n1:home:7 and n1:home:7")
	if copies.calls != 1 {
		t.Fatalf("the map was asked %d times for one copy", copies.calls)
	}
}

func TestAFailingChannelListLeavesTheTextAsItWas(t *testing.T) {
	l, _ := newLinker()
	l.Channels = func(context.Context) (map[string]string, error) { return nil, errors.New("down") }
	if got := rewrite(l, "see "+idA); got != "see "+idA {
		t.Fatalf("%q", got)
	}
}

func TestASlowReadLeavesTheIdAsTextAndPausesLinkingWithoutCachingAMiss(t *testing.T) {
	l, rd := newLinker()
	rd.block = true
	old := time.Now()
	if got := l.Rewrite(shortCtx(t), home, "see "+idA); got != "see "+idA {
		t.Fatalf("%q", got)
	}
	if time.Since(old) > 2*time.Second {
		t.Fatal("a slow read held the post back")
	}
	if _, hit := l.cached(idA); hit {
		t.Fatal("a read cut short was remembered as a miss")
	}
	// linking is paused: the next post is not even looked up
	rd.block = false
	reads := rd.total()
	if got := rewrite(l, "see "+idA); got != "see "+idA || rd.total() != reads {
		t.Fatalf("paused linking still read: %q, %d reads", got, rd.total()-reads)
	}
	// after the pause it works again
	l.mu.Lock()
	l.paused = time.Time{}
	l.mu.Unlock()
	if got := rewrite(l, idA); !strings.Contains(got, "/agents/pl/"+idA) {
		t.Fatalf("%q", got)
	}
}

// shortCtx is a context that ends soon, as the post's own budget does.
func shortCtx(t *testing.T) context.Context {
	ctx, cancel := context.WithTimeout(context.Background(), 150*time.Millisecond)
	t.Cleanup(cancel)
	return ctx
}

// #723, RT-6.15 step 7: a post's text and its ask's card are linked in one session, under one
// bound: the links and the lookups are counted across all its texts.
func TestASessionSharesTheBoundAcrossThePostsTexts(t *testing.T) {
	l, _ := newLinker()
	link, done := l.Session(context.Background(), home)
	text := link(strings.Repeat(idA+" ", maxLinks-2))
	card := link(strings.Repeat(idA+" ", 5))
	done()
	if n := strings.Count(text, "/agents/pl/") + strings.Count(card, "/agents/pl/"); n != maxLinks {
		t.Fatalf("linked %d across the text and the card, the bound is %d", n, maxLinks)
	}
	if strings.Count(card, "/agents/pl/") != 2 {
		t.Fatalf("the card got %q", card)
	}
	// the lookups too: 300 ids that are no post, split over two texts
	l, rd := newLinker()
	link, done = l.Session(context.Background(), home)
	defer done()
	for part := 0; part < 2; part++ {
		var ids []string
		for i := 0; i < 150; i++ {
			ids = append(ids, fmt.Sprintf("%026d", part*1000+i))
		}
		_ = link(strings.Join(ids, " "))
	}
	if rd.total() > maxLookups {
		t.Fatalf("%d reads for one post's texts, the bound is %d", rd.total(), maxLookups)
	}
	// a card field's NATS id with a copy links, one without stays text
	l, _ = newLinker()
	link, done = l.Session(context.Background(), home)
	defer done()
	got := link("brief n1:home:7, ask n1:home:8")
	if !strings.Contains(got, "(/agents/pl/"+idA+")") || !strings.Contains(got, "ask n1:home:8") {
		t.Fatalf("a card's NATS ids: %q", got)
	}
	var nilLinker *Linker
	link, done = nilLinker.Session(context.Background(), home)
	defer done()
	if link(idA) != idA {
		t.Fatal("a nil linker's session must leave the text")
	}
}
