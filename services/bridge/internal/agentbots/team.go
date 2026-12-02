package agentbots

import (
	"context"
	"fmt"
	"log/slog"
	"time"
)

// A Mattermost team stops taking members at MaxUsersPerTeam (its default is 50), counting
// the active ones: a bot the sweep disables, like a deactivated account, frees its place. The
// bridge makes a bot per agent, so a team near its limit refuses the next one and the
// agent's reads fail. WatchTeam says so before: a warning from 80 % of the limit, an error
// from 95 %, at once when the level rises and once an hour while it stays (#505, RT-6.44
// step 8); the same line, shortened, goes to the bridge's /healthz as a note.
const (
	teamWarnAt  = 0.80
	teamErrorAt = 0.95
	teamEvery   = 10 * time.Minute
	teamRepeat  = time.Hour
)

// Usage is the team's active members and its limit (0: none read).
type Usage func(ctx context.Context) (active, limit int, err error)

// WatchTeam reads the team's usage every ten minutes until ctx ends and logs when it nears
// the limit. keep is CB_BRIDGE_MM_BOT_KEEP, named in the line as the lever the operator has
// besides the limit itself; note gets the short line, "" when the team is below 80 %.
func (b *Bots) WatchTeam(ctx context.Context, keep time.Duration, note func(string)) {
	watchTeam(ctx, b.Log, b.Admin.TeamUsage, keep, note, teamEvery, b.now)
}

func watchTeam(ctx context.Context, log *slog.Logger, usage Usage, keep time.Duration, note func(string),
	every time.Duration, now func() time.Time) {
	var st teamState
	tick := time.NewTicker(every)
	defer tick.Stop()
	for {
		st.check(ctx, log, usage, keep, note, now)
		select {
		case <-ctx.Done():
			return
		case <-tick.C:
		}
	}
}

// teamState is what the watch remembers of its last line: when, and at which level.
type teamState struct {
	at    time.Time
	level int // 0 none, 1 warning, 2 error
}

func (st *teamState) check(ctx context.Context, log *slog.Logger, usage Usage, keep time.Duration,
	note func(string), now func() time.Time) {
	active, limit, err := usage(ctx)
	if err != nil {
		log.Info("agentbots: the team's active members were not read", "error", err)
		return
	}
	if limit <= 0 {
		st.level = 0
		note("")
		return
	}
	fill := float64(active) / float64(limit)
	level := 0
	switch {
	case fill >= teamErrorAt:
		level = 2
	case fill >= teamWarnAt:
		level = 1
	}
	rose := level > st.level
	due := now().Sub(st.at) >= teamRepeat-teamEvery/2 // a reading lands a little off the hour
	st.level = level
	if level == 0 {
		note("")
		return
	}
	note(fmt.Sprintf("team %d of %d active members (%d %%)", active, limit, int(fill*100)))
	if !rose && !due {
		return
	}
	st.at = now()
	msg := fmt.Sprintf("agentbots: the Mattermost team has %d of %d active members (%d %%): at the limit no new agent bot "+
		"can join and the agents' reads fail; raise MaxUsersPerTeam in Mattermost, or lower CB_BRIDGE_MM_BOT_KEEP (%s now), "+
		"after which the sweep disables a quiet agent's bot and frees its place", active, limit, int(fill*100), keep)
	if level == 2 {
		log.Error(msg)
		return
	}
	log.Warn(msg)
}
