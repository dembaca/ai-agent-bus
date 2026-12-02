package agentbots

import (
	"bytes"
	"context"
	"errors"
	"log/slog"
	"strings"
	"testing"
	"time"
)

// #505: the team's near-limit warning: from 80 % a warning, from 95 % an error, at once when the
// level rises and once an hour while it stays, nothing without a limit, a failed read only at info.

func teamLog(buf *bytes.Buffer) *slog.Logger {
	return slog.New(slog.NewTextHandler(buf, &slog.HandlerOptions{Level: slog.LevelInfo}))
}

func usageOf(active, limit int) Usage {
	return func(context.Context) (int, int, error) { return active, limit, nil }
}

func TestTheTeamWatchWarnsFromEightyPercentAndErrorsFromNinetyFive(t *testing.T) {
	now := func() time.Time { return time.Unix(1_800_000_000, 0) }
	for _, c := range []struct {
		active, limit int
		level, note   string
	}{
		{39, 50, "", ""},
		{40, 50, "level=WARN", "team 40 of 50 active members (80 %)"},
		{47, 50, "level=WARN", "team 47 of 50 active members (94 %)"},
		{48, 50, "level=ERROR", "team 48 of 50 active members (96 %)"},
		{50, 50, "level=ERROR", "team 50 of 50 active members (100 %)"},
		{50, 0, "", ""}, // no limit read: nothing to say
	} {
		var buf bytes.Buffer
		var note string
		var st teamState
		st.check(context.Background(), teamLog(&buf), usageOf(c.active, c.limit), 24*time.Hour, func(s string) { note = s }, now)
		if c.level == "" && buf.Len() != 0 || c.level != "" && !strings.Contains(buf.String(), c.level) {
			t.Errorf("%d of %d: log %q, want %q", c.active, c.limit, buf.String(), c.level)
		}
		if c.level != "" && (!strings.Contains(buf.String(), "MaxUsersPerTeam") || !strings.Contains(buf.String(), "CB_BRIDGE_MM_BOT_KEEP")) {
			t.Errorf("the line names no way out: %q", buf.String())
		}
		if note != c.note {
			t.Errorf("%d of %d: note %q, want %q", c.active, c.limit, note, c.note)
		}
	}
}

func TestTheTeamWatchRepeatsOnceAnHourAndLogsARiseAtOnce(t *testing.T) {
	var buf bytes.Buffer
	now := time.Unix(1_800_000_000, 0)
	var st teamState
	check := func(active int) int {
		buf.Reset()
		st.check(context.Background(), teamLog(&buf), usageOf(active, 50), time.Hour, func(string) {}, func() time.Time { return now })
		return strings.Count(buf.String(), "level=")
	}
	if check(42) != 1 {
		t.Fatal("the first reading above 80 % must warn")
	}
	now = now.Add(teamEvery)
	if check(42) != 0 {
		t.Fatal("ten minutes later is no reason to repeat")
	}
	now = now.Add(teamEvery)
	if check(49) != 1 || !strings.Contains(buf.String(), "level=ERROR") {
		t.Fatal("a rise from warning to error is logged at once")
	}
	now = now.Add(teamRepeat)
	if check(49) != 1 {
		t.Fatal("about an hour later the line comes again")
	}
	now = now.Add(teamEvery)
	if check(10) != 0 {
		t.Fatal("below 80 % nothing is logged")
	}
}

func TestAFailedTeamReadIsLoggedAtInfoAndLeavesTheNoteAlone(t *testing.T) {
	var buf bytes.Buffer
	var st teamState
	noted := false
	st.check(context.Background(), teamLog(&buf), func(context.Context) (int, int, error) { return 0, 0, errors.New("no mattermost") },
		time.Hour, func(string) { noted = true }, time.Now)
	if !strings.Contains(buf.String(), "level=INFO") || noted {
		t.Fatalf("log %q, noted %v", buf.String(), noted)
	}
}
