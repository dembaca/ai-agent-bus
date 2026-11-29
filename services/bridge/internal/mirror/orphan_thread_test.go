package mirror

import (
	"context"
	"testing"

	"github.com/dembaca/ai-agent-bus/services/bridge/internal/message"
)

// RT-6.36 step 4: a reply joins the thread of a root whose copy is itself a reply.
func TestAReplyToACopyThatIsAReplyJoinsItsThread(t *testing.T) {
	m, sink, st := newMirror(t)
	st.posts[7] = Post{ID: "mmReply", RootID: "mmRoot"}
	root := uint64(7)
	if err := m.Handle(context.Background(), channel, "agent-a", 8, message.Msg{Kind: message.Post, Text: "r", Root: &root}); err != nil {
		t.Fatal(err)
	}
	if len(sink.posts) != 1 || sink.posts[0].root != "mmRoot" {
		t.Fatalf("thread: %+v", sink.posts)
	}
}

// RT-6.36 step 4: a root entry without an id (a refused message) goes top-level with the prop.
func TestAReplyToAnEmptyEntryGoesTopLevelWithTheProp(t *testing.T) {
	m, sink, st := newMirror(t)
	st.posts[7] = Post{}
	root := uint64(7)
	if err := m.Handle(context.Background(), channel, "agent-a", 8, message.Msg{Kind: message.Post, Text: "r", Root: &root}); err != nil {
		t.Fatal(err)
	}
	if len(sink.posts) != 1 || sink.posts[0].root != "" || sink.posts[0].props["a2a.nats_root"] != "n1:home:7" {
		t.Fatalf("%+v", sink.posts)
	}
}

// RT-6.36 step 4: a reaction on an empty entry makes no call to Mattermost.
func TestAReactionOnAnEmptyEntryMakesNoCall(t *testing.T) {
	m, sink, st := newMirror(t)
	st.posts[7] = Post{}
	ref := uint64(7)
	if err := m.Handle(context.Background(), channel, "agent-b", 8, message.Msg{Kind: message.Reaction, Ref: &ref, Emoji: "+1"}); err != nil {
		t.Fatal(err)
	}
	if len(sink.reacted) != 0 || st.pos != 8 {
		t.Fatalf("reacted %v pos %d", sink.reacted, st.pos)
	}
}
