package files

import (
	"context"
	"strconv"
	"sync"
	"testing"
	"time"

	"github.com/dembaca/ai-agent-bus/services/bridge/internal/mirror"
)

// positions is the homes' reader positions, set by the test.
type positions struct {
	mu  sync.Mutex
	pos map[string]uint64
}

func (p *positions) Position(_ context.Context, home string) (uint64, bool, error) {
	p.mu.Lock()
	defer p.mu.Unlock()
	v, ok := p.pos[home]
	return v, ok, nil
}

func (p *positions) set(home string, v uint64) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.pos[home] = v
}

func copyRig(t *testing.T, pieces ...int) (*rig, *mirror.Copies, *positions) {
	r := newRig(t, pieces...)
	c, pos := &mirror.Copies{}, &positions{pos: map[string]uint64{}}
	r.h.Copies, r.h.Positions, r.h.Homes = c, pos, []string{channel}
	r.h.CopyWait = 300 * time.Millisecond
	return r, c, pos
}

// askCopy is the copy op's one answer, decoded.
func askCopy(t *testing.T, r *rig, seq int) map[string]any {
	t.Helper()
	replies, err := r.ask(t, copyReq(seq))
	return one(t, replies, err)
}

func copyReq(seq int) string {
	return `{"op":"copy","channel":"home","seq":` + strconv.Itoa(seq) + `}`
}

// RT-6.33, #411: the copy op answers the copy of the agent's own post: its id,
// the files attached and those refused with why.
func TestTheCopyOfTheAgentsOwnPost(t *testing.T) {
	r, c, _ := copyRig(t, Piece)
	c.Record(channel, 4, mirror.Copy{Sender: agent, PostID: postID, Attached: []string{fileID},
		Refused: []mirror.RefusedFile{{ID: "x", Why: mirror.WhyUploader}}})
	got := askCopy(t, r, 4)
	keys(t, got, "post_id", "attached", "refused", "pending")
	if got["post_id"] != postID || got["pending"] != false || len(got["attached"].([]any)) != 1 {
		t.Fatalf("%v", got)
	}
	ref := got["refused"].([]any)[0].(map[string]any)
	if ref["id"] != "x" || ref["why"] != mirror.WhyUploader {
		t.Fatalf("%v", got)
	}
	if calls := r.mm.seen(); len(calls) != 0 {
		t.Fatalf("Mattermost was read: %v", calls)
	}
}

// Another agent's message, a sequence the home's reader passed without a
// copy, and a channel the bridge does not mirror answer alike.
func TestTheCopyOfAnythingElseIsNotAMessageOfThatAgent(t *testing.T) {
	r, c, pos := copyRig(t, Piece)
	c.Record(channel, 4, mirror.Copy{Sender: "agent-bob", PostID: postID})
	pos.set(channel, 6)
	for _, seq := range []int{4, 5} {
		if _, err := r.ask(t, copyReq(seq)); err == nil || err.Error() != "not a message of that agent" {
			t.Errorf("seq %d: %v", seq, err)
		}
	}
	r.h.Homes = []string{"other"}
	c.Record(channel, 7, mirror.Copy{Sender: agent, PostID: postID})
	if _, err := r.ask(t, copyReq(7)); err == nil || err.Error() != "not a message of that agent" {
		t.Errorf("not mirrored: %v", err)
	}
}

// The op waits for the mirror's copy, and answers pending once its wait is
// over without one.
func TestTheCopyWaitsAndThenAnswersPending(t *testing.T) {
	r, c, _ := copyRig(t, Piece)
	go func() {
		time.Sleep(50 * time.Millisecond)
		c.Record(channel, 8, mirror.Copy{Sender: agent, PostID: postID})
	}()
	if got := askCopy(t, r, 8); got["post_id"] != postID || got["pending"] != false {
		t.Fatalf("%v", got)
	}
	start := time.Now()
	got := askCopy(t, r, 9)
	if got["pending"] != true || got["post_id"] != "" || len(got["attached"].([]any)) != 0 ||
		len(got["refused"].([]any)) != 0 || time.Since(start) < 300*time.Millisecond {
		t.Fatalf("%v after %v", got, time.Since(start))
	}
}

// With piece 8 off, or a channel the agent did not announce, the op answers
// the other ops' words before it looks at any copy.
func TestTheCopyChecksTheSwitchAndTheMembershipFirst(t *testing.T) {
	r, c, _ := copyRig(t)
	c.Record(channel, 4, mirror.Copy{Sender: agent, PostID: postID})
	if _, err := r.ask(t, copyReq(4)); err == nil || err.Error() != "piece 8 is off in home" {
		t.Fatalf("off: %v", err)
	}
	r, c, _ = copyRig(t, Piece)
	c.Record(channel, 4, mirror.Copy{Sender: "agent-bob", PostID: postID})
	if _, err := r.askAs(t, "agent-bob", copyReq(4)); err == nil || err.Error() != "not a channel of that agent" {
		t.Fatalf("not a member: %v", err)
	}
}
