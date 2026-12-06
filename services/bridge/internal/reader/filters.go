package reader

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"strings"
	"time"

	"github.com/nats-io/nats.go"
)

// The kinds of a home's subjects the reader takes, each one filter of the
// home's consumer: an agent's post, a person's event the bridge carried, and a
// person's answer from the console (RT-6.42 steps 6 and 14).
const (
	KindChat   = "ch"
	KindPerson = "hu"
	KindAnswer = "ans"
)

// homeSubject is a subject of one home, <prefix>.<kind>.<home>.<last>: the
// reader reads a message's kind by it, and the filters the operator gives the
// home's consumer are made by it, so the two cannot drift apart.
func homeSubject(prefix, kind, home, last string) string {
	return prefix + "." + kind + "." + home + "." + last
}

// FilterSubject is the filter of a home's consumer for one kind:
// <prefix>.<kind>.<home>.*.
func FilterSubject(prefix, kind, home string) string {
	return homeSubject(prefix, kind, home, "*")
}

// Filters are the three filters of a home's consumer, in the operator guide's
// order.
func Filters(prefix, home string) []string {
	return []string{FilterSubject(prefix, KindChat, home), FilterSubject(prefix, KindPerson, home),
		FilterSubject(prefix, KindAnswer, home)}
}

// EditCommand is the operator guide's command that gives a home's consumer
// all three filters; the edit replaces the list, so it names each.
func EditCommand(stream, prefix, home string) string {
	var b strings.Builder
	b.WriteString("nats consumer edit " + stream + " " + ConsumerName(home))
	for _, f := range Filters(prefix, home) {
		b.WriteString(" --filter '" + f + "'")
	}
	return b.String()
}

// InfoRight is the right the check needs, as the example configuration
// grants it for this home: the info of the home's own consumer, nothing else.
func InfoRight(stream, home string) string {
	return "$JS.API.CONSUMER.INFO." + stream + "." + ConsumerName(home)
}

// FilterCheck reads the filters of a home's consumer at the reader's start
// and then every Every (an hour): one that does not deliver the console's
// answers leaves them unnoted in Mattermost (RT-6.42 step 14, RISK-12), so it
// logs an error with the command that fixes it, and Missing tells /healthz.
// It never stops the bridge or the home, and never alters the consumer.
type FilterCheck struct {
	Home    string
	Stream  string // "BUS"
	Prefix  string // the bus prefix, "bus" unless configured
	Log     *slog.Logger
	Every   time.Duration // an hour when zero
	Timeout time.Duration // the info request's, 5 s when zero
	// Ticks makes the recheck's ticker, a time.Ticker when nil (tests pass
	// their own clock).
	Ticks func(time.Duration) (<-chan time.Time, func())
	// Missing is told after each check that read the filters whether the
	// answers' filter is missing; a check that could not read them tells
	// nothing, so the last known state stays.
	Missing func(home string, missing bool)
}

// Run checks once now and then at every tick until ctx ends.
func (c *FilterCheck) Run(ctx context.Context, nc *nats.Conn) {
	c.Once(ctx, nc)
	ticks, stop := c.ticker()
	defer stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticks:
			c.Once(ctx, nc)
		}
	}
}

func (c *FilterCheck) ticker() (<-chan time.Time, func()) {
	every := c.Every
	if every <= 0 {
		every = time.Hour
	}
	if c.Ticks != nil {
		return c.Ticks(every)
	}
	t := time.NewTicker(every)
	return t.C, t.Stop
}

// Once reads the consumer's filters and logs what it finds.
func (c *FilterCheck) Once(ctx context.Context, nc *nats.Conn) {
	filters, err := c.filters(ctx, nc)
	if ctx.Err() != nil {
		return // the bridge stops: nothing to tell
	}
	if err != nil {
		c.refused(nc, err)
		return
	}
	answers := FilterSubject(c.Prefix, KindAnswer, c.Home)
	missing := !anyCovers(filters, answers)
	if missing {
		c.Log.Error("bridge: the home's consumer misses the console answers' filter, no answer is noted in "+
			"Mattermost; add it with the command, which names all three filters since the edit replaces the list",
			"home", c.Home, "consumer", ConsumerName(c.Home), "filter", answers,
			"command", EditCommand(c.Stream, c.Prefix, c.Home))
	}
	if c.Missing != nil {
		c.Missing(c.Home, missing)
	}
}

// refused logs a check that could not read the filters: the info right not
// granted yet (a refused publish only reaches the connection's error, so the
// request times out) names the right, anything else the error.
func (c *FilterCheck) refused(nc *nats.Conn, err error) {
	right := InfoRight(c.Stream, c.Home)
	if last := nc.LastError(); errors.Is(err, nats.ErrTimeout) && errors.Is(last, nats.ErrPermissionViolation) &&
		strings.Contains(last.Error(), right) {
		c.Log.Warn("bridge: the home's consumer's filters not checked: the bridge's NATS user lacks the right; "+
			"grant it in the server configuration", "home", c.Home, "right", right)
		return
	}
	c.Log.Warn("bridge: the home's consumer's filters not checked", "home", c.Home, "error", err)
}

// filters asks the server for the consumer's info and returns its filters
// (none: the whole stream).
func (c *FilterCheck) filters(ctx context.Context, nc *nats.Conn) ([]string, error) {
	timeout := c.Timeout
	if timeout <= 0 {
		timeout = 5 * time.Second
	}
	rctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	m, err := nc.RequestWithContext(rctx, InfoRight(c.Stream, c.Home), nil)
	if errors.Is(err, context.DeadlineExceeded) {
		err = nats.ErrTimeout
	}
	if err != nil {
		return nil, err
	}
	var info struct {
		Error *struct {
			Code        int    `json:"code"`
			Description string `json:"description"`
		} `json:"error"`
		Config struct {
			FilterSubject  string   `json:"filter_subject"`
			FilterSubjects []string `json:"filter_subjects"`
		} `json:"config"`
	}
	if err := json.Unmarshal(m.Data, &info); err != nil {
		return nil, fmt.Errorf("consumer info: %w", err)
	}
	if info.Error != nil {
		return nil, fmt.Errorf("consumer info: %d %s", info.Error.Code, info.Error.Description)
	}
	if info.Config.FilterSubject != "" {
		return []string{info.Config.FilterSubject}, nil
	}
	return info.Config.FilterSubjects, nil
}

// anyCovers says a consumer with these filters delivers every subject the
// filter want matches: no filter (the whole stream), or one that matches each
// of want's tokens.
func anyCovers(filters []string, want string) bool {
	if len(filters) == 0 {
		return true
	}
	for _, f := range filters {
		if covers(f, want) {
			return true
		}
	}
	return false
}

// covers says filter f matches every subject filter want matches.
func covers(f, want string) bool {
	ft, wt := strings.Split(f, "."), strings.Split(want, ".")
	for i, tok := range ft {
		if tok == ">" {
			return i < len(wt)
		}
		if i >= len(wt) || (tok != "*" && tok != wt[i]) || wt[i] == ">" {
			return false
		}
	}
	return len(ft) == len(wt)
}
