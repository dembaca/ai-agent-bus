package files

import (
	"context"
	"encoding/json"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"

	"github.com/dembaca/choirbus/services/bridge/internal/homes"
	"github.com/dembaca/choirbus/services/bridge/internal/mirror"
	"github.com/dembaca/choirbus/services/bridge/internal/requests"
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

// stalledPositions is a store that answers no read before its deadline.
type stalledPositions struct{}

func (stalledPositions) Position(ctx context.Context, _ string) (uint64, bool, error) {
	<-ctx.Done()
	return 0, false, ctx.Err()
}

// RT-6.33, #411: the first look at the home's position holds no copy wait, so
// a stalled store holds the worker for the checks' short deadline only, not
// the copy's 20 s: with the agent's wait taken, the copy answers pending once
// that short deadline ran out.
func TestAStalledStoreHoldsACopyWithoutAWaitForTheShortDeadlineOnly(t *testing.T) {
	r, _, _ := copyRig(t, Piece)
	r.h.Positions = stalledPositions{}
	r.h.CopyWait, r.h.RequestTimeout = 5*time.Second, 100*time.Millisecond
	if !r.h.takeWaiter(agent) {
		t.Fatal("the agent's wait not taken")
	}
	defer r.h.giveWaiter(agent)
	start := time.Now()
	got := askCopy(t, r, 9)
	took := time.Since(start)
	if got["pending"] != true || took < 100*time.Millisecond || took > 2*time.Second {
		t.Fatalf("%v after %v", got, took)
	}
}

func copyRig(t *testing.T, pieces ...int) (*rig, *mirror.Copies, *positions) {
	r := newRig(t, pieces...)
	c, pos := &mirror.Copies{}, &positions{pos: map[string]uint64{}}
	r.h.Copies, r.h.Positions, r.h.Homes = c, pos, homes.Fixed(channel)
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

// Another agent's message and a channel the bridge does not mirror answer
// alike.
func TestTheCopyOfAnythingElseIsNotAMessageOfThatAgent(t *testing.T) {
	r, c, pos := copyRig(t, Piece)
	c.Record(channel, 4, mirror.Copy{Sender: "agent-bob", PostID: postID})
	pos.set(channel, 6)
	if _, err := r.ask(t, copyReq(4)); err == nil || err.Error() != "not a message of that agent" {
		t.Errorf("another agent's: %v", err)
	}
	r.h.Homes = homes.Fixed("other")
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

// A sequence the home's reader passed while the table holds no entry (dropped
// after CopyKeep or CopyMax, or a bridge restarted since) says its result is
// no longer kept, at once; another agent's entry still answers its own words.
func TestASequencePassedWithoutAnEntryIsNoLongerKept(t *testing.T) {
	r, _, pos := copyRig(t, Piece)
	r.h.CopyWait = 5 * time.Second
	pos.set(channel, 6)
	start := time.Now()
	if _, err := r.ask(t, copyReq(5)); err == nil || err.Error() != "the copy's result is no longer kept" ||
		time.Since(start) > time.Second {
		t.Fatalf("%v after %v", err, time.Since(start))
	}
}

// Another agent's sequence the reader has not reached waits like the agent's
// own, and its entry then answers the same words as any other agent's.
func TestAnotherAgentsInFlightSequenceWaitsThenAnswersTheSameWords(t *testing.T) {
	r, c, _ := copyRig(t, Piece)
	r.h.CopyWait = 5 * time.Second
	go func() {
		time.Sleep(50 * time.Millisecond)
		c.Record(channel, 9, mirror.Copy{Sender: "agent-bob", PostID: postID})
	}()
	start := time.Now()
	_, err := r.ask(t, copyReq(9))
	if err == nil || err.Error() != "not a message of that agent" || time.Since(start) < 50*time.Millisecond {
		t.Fatalf("%v after %v", err, time.Since(start))
	}
}

// One copy waits per agent and two in all: beyond them a copy answers pending
// at once, so copies never hold more of the scaffold's workers.
func TestTheCopyWaitsAreBounded(t *testing.T) {
	r, _, _ := copyRig(t, Piece)
	for _, who := range []string{"agent-bob", "agent-carol"} {
		r.snap.ObservedMember(channel, who, r.now, 1)
	}
	r.h.CopyWait = 400 * time.Millisecond
	r.h.Now = func() time.Time { return r.now }
	type result struct {
		who     string
		pending bool
		took    time.Duration
	}
	ask := func(who string, seq int, out chan<- result) {
		start := time.Now()
		replies, err := r.h.Piece(context.Background(), who,
			requests.Request{V: 1, Request: goodID, Kind: "file", Payload: json.RawMessage(copyReq(seq))})
		pending := err == nil && len(replies) == 1 && strings.Contains(string(replies[0].Result), `"pending":true`)
		out <- result{who, pending, time.Since(start)}
	}
	out := make(chan result, 8)
	for i := range 5 {
		go ask(agent, 50+i, out)
	}
	time.Sleep(50 * time.Millisecond)
	go ask("agent-bob", 60, out)
	time.Sleep(50 * time.Millisecond)
	go ask("agent-carol", 61, out)
	quick, slow := map[string]int{}, map[string]int{}
	for range 7 {
		res := <-out
		if !res.pending {
			t.Fatalf("%+v", res)
		}
		if res.took < 300*time.Millisecond {
			quick[res.who]++
		} else {
			slow[res.who]++
		}
	}
	if slow[agent] != 1 || quick[agent] != 4 || slow["agent-bob"] != 1 || quick["agent-carol"] != 1 {
		t.Fatalf("waited %v, at once %v", slow, quick)
	}
	// The waits are given back.
	if r.h.waitingAll != 0 || len(r.h.waiting) != 0 {
		t.Fatalf("%d %v", r.h.waitingAll, r.h.waiting)
	}
}

// RT-6.33, #411: five copies of sequences the reader has not reached, sent by
// one agent at once, leave the scaffold's workers to the other requests: a
// history request of that agent is answered while they wait.
func TestFiveWaitingCopiesOfOneAgentDoNotStarveTheOtherRequests(t *testing.T) {
	r, _, _ := copyRig(t, Piece)
	r.h.CopyWait = 3 * time.Second
	srv, err := natsserver.NewServer(&natsserver.Options{Host: "127.0.0.1", Port: -1, NoLog: true, NoSigs: true})
	if err != nil {
		t.Fatal(err)
	}
	go srv.Start()
	if !srv.ReadyForConnections(5 * time.Second) {
		t.Fatal("nats-server not ready")
	}
	t.Cleanup(srv.Shutdown)
	nc, err := nats.Connect(srv.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	answers := make(chan *nats.Msg, 16)
	sub, err := nc.ChanSubscribe("deliver.*.req.>", answers)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = sub.Unsubscribe() }()
	rq := &requests.Handler{Log: quiet, Prefix: "req", Rate: 1000, Handlers: map[string]requests.Piece{
		"file": r.h.Piece,
		"history": func(context.Context, string, requests.Request) ([]requests.Reply, error) {
			return []requests.Reply{{Result: json.RawMessage(`{}`)}}, nil
		}}}
	before := srv.NumSubscriptions()
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- rq.Run(ctx, nc) }()
	t.Cleanup(func() { cancel(); <-done })
	for deadline := time.Now().Add(2 * time.Second); srv.NumSubscriptions() <= before; time.Sleep(5 * time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatal("the handler did not subscribe")
		}
	}
	send := func(kind, id, payload string) {
		body := `{"v":1,"request":"` + id + `","kind":"` + kind + `","payload":` + payload + `}`
		if err := nc.Publish("req."+kind+"."+agent, []byte(body)); err != nil {
			t.Fatal(err)
		}
		if err := nc.Flush(); err != nil {
			t.Fatal(err)
		}
	}
	for i := range 5 {
		send("file", "copy00000000000"+strconv.Itoa(i), copyReq(50+i))
	}
	time.Sleep(100 * time.Millisecond)
	start := time.Now()
	send("history", "hist000000000000", `{"anchor":"x"}`)
	for {
		select {
		case m := <-answers:
			if strings.HasSuffix(m.Subject, ".hist000000000000") {
				if strings.Contains(string(m.Data), `"error"`) || time.Since(start) > time.Second {
					t.Fatalf("%s after %v", m.Data, time.Since(start))
				}
				return
			}
		case <-time.After(2 * time.Second):
			t.Fatal("the history request was not answered while the copies wait")
		}
	}
}
