package mirror

import (
	"bytes"
	"context"
	"errors"
	"log/slog"
	"strings"
	"testing"

	"github.com/dembaca/ai-agent-bus/services/bridge/internal/message"
)

// RT-6.36 step 4: a root whose copy Mattermost refuses does not lose the reply.
func TestAReplyWhoseRootCopyIsRefusedGoesTopLevelWithTheProp(t *testing.T) {
	m, sink, st := newMirror(t)
	root := uint64(2)
	if err := m.Handle(context.Background(), channel, "agent-a", 2, message.Msg{Kind: message.Post, Text: "root"}); err != nil {
		t.Fatal(err)
	}
	var logs bytes.Buffer
	m.Log = slog.New(slog.NewTextHandler(&logs, nil))
	sink.badRoot = "mm1"
	defer func() {
		if !strings.Contains(logs.String(), "mm_root=mm1") || !strings.Contains(logs.String(), "seq=3") {
			t.Errorf("log: %s", logs.String())
		}
	}()
	if err := m.Handle(context.Background(), channel, "agent-a", 3, message.Msg{Kind: message.Post, Text: "reply", Root: &root}); err != nil {
		t.Fatal(err)
	}
	if len(sink.posts) != 2 || sink.posts[1].root != "" || sink.posts[1].props["a2a.nats_root"] != "n1:home:2" {
		t.Fatalf("fallback: %+v", sink.posts)
	}
	if st.posts[3].RootID != "" || st.posts[3].ID == "" || st.pos != 3 {
		t.Fatalf("saved: %+v pos %d", st.posts[3], st.pos)
	}
}

func TestAReactionWhoseTargetCopyIsRefusedIsSkippedOnce(t *testing.T) {
	m, sink, st := newMirror(t)
	if err := m.Handle(context.Background(), channel, "agent-a", 2, message.Msg{Kind: message.Post, Text: "root"}); err != nil {
		t.Fatal(err)
	}
	var logs bytes.Buffer
	m.Log = slog.New(slog.NewTextHandler(&logs, nil))
	defer func() {
		if !strings.Contains(logs.String(), "mm_post=mm1") || !strings.Contains(logs.String(), "seq=3") {
			t.Errorf("log: %s", logs.String())
		}
	}()
	sink.err = &Refused{Status: 400, Err: errors.New("save_reaction.invalid")}
	ref := uint64(2)
	if err := m.Handle(context.Background(), channel, "agent-b", 3, message.Msg{Kind: message.Reaction, Ref: &ref, Emoji: "+1"}); err != nil {
		t.Fatalf("a refused reaction must be skipped, not returned: %v", err)
	}
	if st.pos != 3 {
		t.Fatalf("position %d", st.pos)
	}
}
