package presence

import (
	"context"
	"log/slog"
	"time"

	"github.com/nats-io/nats.go"
)

// PlanBConsumer is the bridge's own consumer of the plan B records
// (RT-6.39 step 5), made by the bridge at every start.
const PlanBConsumer = "bridge_planb"

// PlanBFilter is the consumer's filter. The bridge's create right names the
// consumer and the filter ($JS.API.CONSUMER.CREATE.PRESENCE.bridge_planb.
// presence.planb.*.v1): it can make or change no other consumer.
const PlanBFilter = "presence.planb.*.v1"

// PlanBReader reads every plan B record into Switches through a consumer it
// makes itself at every start (RecordReader).
type PlanBReader struct {
	Log      *slog.Logger
	Deliver  string // deliver.bridge.planb: the stem of the delivery subject
	Stream   string // "PRESENCE"
	Into     *Switches
	Ready    chan struct{} // closed once the first consumer is made (tests wait on it)
	CaughtUp chan struct{} // closed once the first replay is read (tests wait on it)
	// Heartbeat and Inactive set the idle heartbeat (5 s) and the inactive
	// threshold (30 s); the tests shorten them.
	Heartbeat, Inactive time.Duration
}

// Run makes consumers and reads them until ctx ends.
func (r *PlanBReader) Run(ctx context.Context, nc *nats.Conn) error {
	rr := &RecordReader{Log: r.Log, What: "plan B", Name: PlanBConsumer, Filter: PlanBFilter,
		Deliver: r.Deliver, Stream: r.Stream, Into: planBSink{r.Into, r.Log}, Ready: r.Ready,
		CaughtUp: r.CaughtUp, Heartbeat: r.Heartbeat, Inactive: r.Inactive}
	return rr.Run(ctx, nc)
}

// planBSink decodes each record into the switches.
type planBSink struct {
	*Switches
	log *slog.Logger
}

func (s planBSink) Take(subject string, data []byte, at time.Time) {
	channel, ok := PlanBSubject(subject)
	if !ok {
		return
	}
	pieces, err := DecodePlanB(data, channel)
	if err != nil {
		// What does not decode switches nothing on: the old path.
		s.log.Warn("plan B: a record that does not decode, its pieces off", "subject", subject, "error", err)
	}
	s.Observed(channel, pieces, at)
}
