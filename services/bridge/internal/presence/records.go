package presence

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"strconv"
	"strings"
	"time"

	"github.com/nats-io/nats.go"
)

// RecordSink takes what a RecordReader replays: Begin when a new consumer
// starts its replay, each record with the stream's time, Commit once the
// replay is read to its end, and Seed with the server's time at the
// consumer's creation.
type RecordSink interface {
	Begin()
	Commit()
	Seed(at time.Time)
	Take(subject string, data []byte, at time.Time)
}

const (
	recordHeartbeat = 5 * time.Second
	recordInactive  = 30 * time.Second
	// JetStream's "consumer already exists" (another config).
	errConsumerExists = 10148
)

var errRecordStale = errors.New("a consumer of an earlier start")

// RecordReader reads the login service's records on one filter through a
// consumer the bridge makes itself at every start (plan B's switches, a
// home's record): deliver all, so every record the stream still holds is
// replayed and a restart loses none; ack none, an idle heartbeat, gone 30 s
// after nobody listens. The bridge's create right names the consumer and the
// filter ($JS.API.CONSUMER.CREATE.<stream>.<name>.<filter>), so it can make
// or change no other consumer; it holds no delete right: a consumer of that
// name still there (a restart within the threshold) makes the create fail,
// and the reader waits for it to go.
type RecordReader struct {
	Log      *slog.Logger
	What     string // "plan B", "homes": the log's prefix
	Name     string // the consumer's name
	Filter   string // its filter, as the create right names it
	Deliver  string // the stem of the delivery subject
	Stream   string // "PRESENCE"
	Into     RecordSink
	Ready    chan struct{} // closed once the first consumer is made (tests wait on it)
	CaughtUp chan struct{} // closed once the first replay is read (tests wait on it)
	// Heartbeat and Inactive set the idle heartbeat (5 s) and the inactive
	// threshold (30 s); the tests shorten them.
	Heartbeat, Inactive time.Duration
}

func (r *RecordReader) beats() (heartbeat, inactive time.Duration) {
	heartbeat, inactive = r.Heartbeat, r.Inactive
	if heartbeat == 0 {
		heartbeat = recordHeartbeat
	}
	if inactive == 0 {
		inactive = recordInactive
	}
	return heartbeat, inactive
}

// Run makes consumers and reads them until ctx ends.
func (r *RecordReader) Run(ctx context.Context, nc *nats.Conn) error {
	for ctx.Err() == nil {
		err := r.consume(ctx, nc)
		if err == nil || ctx.Err() != nil {
			continue
		}
		wait := time.Second
		if errors.Is(err, errRecordStale) {
			heartbeat, inactive := r.beats()
			wait = inactive + heartbeat
			r.Log.Warn(r.What+": the consumer of an earlier start is still there; waiting for it to go",
				"wait", wait.String(), "error", err)
		} else {
			r.Log.Error(r.What+": the records cannot be read; trying again", "error", err)
		}
		select {
		case <-ctx.Done():
		case <-time.After(wait):
		}
	}
	return nil
}

func closeOnce(c chan struct{}) {
	if c == nil {
		return
	}
	select {
	case <-c:
	default:
		close(c)
	}
}

func (r *RecordReader) consume(ctx context.Context, nc *nats.Conn) error {
	nonce := make([]byte, 8)
	if _, err := rand.Read(nonce); err != nil {
		return err
	}
	deliver := r.Deliver + "." + hex.EncodeToString(nonce)
	ch := make(chan *nats.Msg, 256)
	sub, err := nc.ChanSubscribe(deliver, ch)
	if err != nil {
		return fmt.Errorf("%s: subscribe %s: %w", r.What, deliver, err)
	}
	defer func() { _ = sub.Unsubscribe() }()
	if err := nc.Flush(); err != nil {
		return fmt.Errorf("%s: subscribe %s: %w", r.What, deliver, err)
	}
	r.Into.Begin()
	if err := r.create(ctx, nc, deliver); err != nil {
		return err
	}
	closeOnce(r.Ready)
	return r.read(ctx, ch)
}

// read takes the consumer's messages until ctx ends, it goes silent or a
// record is lost on the way (nil: make a new one).
func (r *RecordReader) read(ctx context.Context, ch chan *nats.Msg) error {
	prefix := "$JS.ACK." + r.Stream + "." + r.Name + "."
	heartbeat, _ := r.beats()
	silence := time.NewTimer(3 * heartbeat)
	defer silence.Stop()
	var last uint64
	caught := func() {
		r.Into.Commit()
		closeOnce(r.CaughtUp)
	}
	for {
		select {
		case <-ctx.Done():
			return nil
		case <-silence.C:
			r.Log.Warn(r.What + ": the consumer went silent; making a new one")
			return nil
		case m := <-ch:
			silence.Reset(3 * heartbeat)
			if idle(m) {
				if seen, err := strconv.ParseUint(m.Header.Get("Nats-Last-Consumer"), 10, 64); err == nil && seen != last {
					r.Log.Warn(r.What + ": a record was lost on the way; making a new consumer")
					return nil
				}
				caught()
				continue
			}
			if m.Header.Get("Status") != "" || !strings.HasPrefix(m.Reply, prefix) {
				continue
			}
			md, err := m.Metadata()
			if err != nil {
				continue
			}
			if md.Sequence.Consumer != last+1 {
				r.Log.Warn(r.What + ": a record was lost on the way; making a new consumer")
				return nil
			}
			last = md.Sequence.Consumer
			r.Into.Take(m.Subject, m.Data, md.Timestamp)
			if md.NumPending == 0 {
				caught()
			}
		}
	}
}

func idle(m *nats.Msg) bool {
	return m.Header.Get("Status") == "100" && strings.Contains(m.Header.Get("Description"), "Idle")
}

// create makes the consumer through the create API with the filter in the
// subject, the form the bridge's right names.
func (r *RecordReader) create(ctx context.Context, nc *nats.Conn, deliver string) error {
	heartbeat, inactive := r.beats()
	body, err := json.Marshal(map[string]any{"stream_name": r.Stream, "action": "create", "config": map[string]any{
		"name": r.Name, "filter_subject": r.Filter, "deliver_subject": deliver,
		"deliver_policy": "all", "ack_policy": "none",
		"idle_heartbeat": int64(heartbeat), "inactive_threshold": int64(inactive),
	}})
	if err != nil {
		return err
	}
	rctx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	m, err := nc.RequestWithContext(rctx, "$JS.API.CONSUMER.CREATE."+r.Stream+"."+r.Name+"."+r.Filter, body)
	if err != nil {
		return fmt.Errorf("%s: create %s: %w", r.What, r.Name, err)
	}
	var resp struct {
		Created time.Time `json:"created"` // the server's clock
		Config  *struct {
			DeliverSubject string `json:"deliver_subject"`
		} `json:"config"`
		Delivered struct {
			Consumer uint64 `json:"consumer_seq"`
		} `json:"delivered"`
		Error *struct {
			Code    int    `json:"code"`
			ErrCode int    `json:"err_code"`
			Desc    string `json:"description"`
		} `json:"error"`
	}
	if err := json.Unmarshal(m.Data, &resp); err != nil {
		return fmt.Errorf("%s: create %s: %w", r.What, r.Name, err)
	}
	switch {
	case resp.Error != nil && resp.Error.ErrCode == errConsumerExists:
		return fmt.Errorf("%w: %s", errRecordStale, resp.Error.Desc)
	case resp.Error != nil:
		return fmt.Errorf("%s: create %s: %d %s", r.What, r.Name, resp.Error.Code, resp.Error.Desc)
	case resp.Delivered.Consumer > 0 || resp.Config == nil || resp.Config.DeliverSubject != deliver:
		return fmt.Errorf("%w: it delivered %d before", errRecordStale, resp.Delivered.Consumer)
	}
	// The server's own time, before the first record is read: an old record
	// replayed after a start must not look fresh.
	if !resp.Created.IsZero() {
		r.Into.Seed(resp.Created)
	}
	return nil
}
