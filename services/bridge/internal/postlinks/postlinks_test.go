package postlinks

import (
	"context"
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/dembaca/ai-agent-bus/services/bridge/internal/mirror"
)

const (
	idA   = "c4pfa6xjcb8gxmn16nr4byhbxa" // a post of the home
	idB   = "g3dwjmgg7t8qzjwdcp1ig86nce" // a post of the guest channel
	idOut = "tmdbhnp13byw8cq1j3n6ci9hqr" // a post of a channel the bridge does not serve
	idBot = "kohry2ihossgjbarbq4yr37ip0" // 26 characters, but a user: no such post
)

// id26 makes a 26-character id of a name.
func id26(name string) string { return name + strings.Repeat("0", 25-len(name)) + "a" }

type fakeReader struct {
	posts map[string]Post
	reads map[string]int
}

func (f *fakeReader) Read(_ context.Context, id string) (Post, error) {
	f.reads[id]++
	p, ok := f.posts[id]
	if !ok {
		return Post{}, errors.New("no such post")
	}
	return p, nil
}

type fakeCopies map[string]string // "home:seq" -> the Mattermost post

func (f fakeCopies) Copy(_ context.Context, home string, seq uint64) (string, bool, error) {
	id, ok := f[home+":"+time.Duration(seq).String()]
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
		Copies: fakeCopies{"home:" + time.Duration(7).String(): idA},
		Channels: func(context.Context) (map[string]string, error) {
			return map[string]string{"c1": "web-app", "c2": "core-infra"}, nil
		}}, rd
}

func TestAMattermostPostIdBecomesAReadableRelativePermalink(t *testing.T) {
	l, _ := newLinker()
	got := l.Rewrite(context.Background(), "see "+idA+" and then "+idB+".")
	want := "see [Go to merge #489 into release/0.108.0 once its…](/agents/pl/" + idA + ") and then " +
		"[RESULT · the read is ok](/agents/pl/" + idB + ")."
	if got != want {
		t.Fatalf("got  %q\nwant %q", got, want)
	}
	if strings.Contains(got, "["+idA) || strings.Contains(got, "(http") {
		t.Fatalf("the id is the text or the link is absolute: %q", got)
	}
}

func TestANATSIdLinksTheCopyTheBridgeMadeAndStaysTextWithoutOne(t *testing.T) {
	l, _ := newLinker()
	got := l.Rewrite(context.Background(), "thread n1:home:7 but n1:home:8 and n1:other:7")
	if !strings.Contains(got, "thread [Go to merge #489") || !strings.Contains(got, "(/agents/pl/"+idA+")") {
		t.Fatalf("the copy is not linked: %q", got)
	}
	if !strings.Contains(got, "but n1:home:8 and n1:other:7") {
		t.Fatalf("an id without a copy must stay text: %q", got)
	}
}

func TestWhatIsNoLinkablePostStaysText(t *testing.T) {
	l, _ := newLinker()
	for _, id := range []string{idBot, idOut, id26("deleted"), id26("system")} {
		text := "the id " + id + " here"
		if got := l.Rewrite(context.Background(), text); got != text {
			t.Errorf("%s was linked: %q", id, got)
		}
	}
	// a post outside the bridge's channels must not leak its start into another channel
	if got := l.Rewrite(context.Background(), idOut); strings.Contains(got, "secret") {
		t.Fatalf("leaked: %q", got)
	}
}

func TestAPostWithoutTextToShowSaysWhereAndWhen(t *testing.T) {
	l, _ := newLinker()
	got := l.Rewrite(context.Background(), id26("empty"))
	if got != "[post in core-infra at 2026-12-02 08:28 UTC](/agents/pl/"+id26("empty")+")" {
		t.Fatalf("%q", got)
	}
}

func TestCodeLinksAndWordsThatRunIntoAnIdStayAsWritten(t *testing.T) {
	l, _ := newLinker()
	for _, text := range []string{
		"`" + idA + "`",
		"inline `x " + idA + "` end",
		"```\n" + idA + "\n```\nafter",
		"https://chat.example.com/agents/pl/" + idA,
		"[the post](" + idA + ")",
		"[" + idA + "](https://example.com/x)" + "!",
		"abc" + idA,
		idA + "abc",
		"x_" + idA,
		idA + "-x",
		"?post=" + idA,
		"an unclosed `" + idA,
	} {
		if got := l.Rewrite(context.Background(), text); got != text {
			t.Errorf("%q was changed to %q", text, got)
		}
	}
	// prose around code is still linked
	got := l.Rewrite(context.Background(), "`"+idB+"` is code, "+idA+" is not")
	if !strings.Contains(got, "`"+idB+"` is code") || !strings.Contains(got, "(/agents/pl/"+idA+")") {
		t.Fatalf("%q", got)
	}
}

func TestTheStartOfAPostCannotBreakTheLinkOrNotifyAnyone(t *testing.T) {
	l, rd := newLinker()
	rd.posts[idA] = Post{ID: idA, ChannelID: "c1", CreateAt: 1,
		Message: "# **hi** [click](http://evil) @channel `x` <b>‮​\x00 ok"}
	got := l.Rewrite(context.Background(), idA)
	for _, bad := range []string{"@", "*", "`", "<", "‮", "​", "\x00", "]("} {
		inner := got[1:strings.LastIndex(got, "](")]
		if strings.Contains(inner, bad) {
			t.Errorf("label holds %q: %q", bad, got)
		}
	}
	if !strings.HasPrefix(got, "[# hi click(http://evil) channel x b ok](/agents/pl/") {
		t.Fatalf("%q", got)
	}
}

func TestStartCutsAtAWordAndNeedsSomethingToRead(t *testing.T) {
	if got := Start(strings.Repeat("word ", 30)); !strings.HasSuffix(got, "word…") || len([]rune(got)) > labelRunes+1 {
		t.Fatalf("%q", got)
	}
	if Start("👍") != "" || Start("  \n ") != "" || Start(mirror.SenderMark+"**a**") != "" {
		t.Fatal("nothing to read must give no start")
	}
	if got := Start(mirror.SenderMark + "**agent-a**\n\nthe real text"); got != "the real text" {
		t.Fatalf("the sender line is no part of the start: %q", got)
	}
}

func TestLookupsAreCachedBoundedAndNeverFailThePost(t *testing.T) {
	l, rd := newLinker()
	ids := []string{idA, idA, idBot, idBot}
	_ = l.Rewrite(context.Background(), strings.Join(ids, " "))
	_ = l.Rewrite(context.Background(), idA+" "+idBot)
	if rd.reads[idA] != 1 || rd.reads[idBot] != 1 {
		t.Fatalf("reads: %v (a hit and a miss are kept for a while)", rd.reads)
	}
	// a failing Channels or Reader changes nothing in the text
	l.Channels = func(context.Context) (map[string]string, error) { return nil, errors.New("down") }
	l.cache = nil
	if got := l.Rewrite(context.Background(), "see "+idA); got != "see "+idA {
		t.Fatalf("%q", got)
	}
	// at most maxLinks ids of one post are linked
	l, _ = newLinker()
	many := strings.Repeat(idA+" ", maxLinks+3)
	if n := strings.Count(l.Rewrite(context.Background(), many), "/agents/pl/"); n != maxLinks {
		t.Fatalf("linked %d, want %d", n, maxLinks)
	}
	var nilLinker *Linker
	if got := nilLinker.Rewrite(context.Background(), idA); got != idA {
		t.Fatal("a nil linker must leave the text")
	}
}
