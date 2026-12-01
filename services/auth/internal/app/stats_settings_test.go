package app

import (
	"errors"
	"strings"
	"testing"
)

// The STATS import's channel (RT-6.45) is CB_MM_STATS_CHANNEL as the MCP
// server reads it; its old name alone refuses since 0.106.0.
func TestTheStatsImportSettings(t *testing.T) {
	for v, want := range map[string]string{"": "", "off": "", "None": "", "0": "", "false": "", "~my-stats": "my-stats", " st ": "st"} {
		s, _, err := LoadSettings(env(map[string]string{"CB_MM_STATS_CHANNEL": v}))
		if err != nil || s.StatsChannel != want {
			t.Errorf("%q: %q, %v", v, s.StatsChannel, err)
		}
	}
	s, _, err := LoadSettings(env(nil))
	if err != nil || s.StatsChannel != "agents-stats" {
		t.Errorf("unset: %q, %v", s.StatsChannel, err)
	}
	if _, _, err = LoadSettings(env(map[string]string{"MM_STATS_CHANNEL": "old"})); !errors.Is(err, ErrConfig) ||
		!strings.Contains(err.Error(), "MM_STATS_CHANNEL is no longer read since 0.106.0; set CB_MM_STATS_CHANNEL instead") {
		t.Errorf("the old name alone: %v", err)
	}
	if _, _, err = LoadSettings(env(map[string]string{"MM_STATS_CHANNEL": "a", "CB_MM_STATS_CHANNEL": "b"})); !errors.Is(err, ErrConfig) {
		t.Errorf("two names, two values: %v", err)
	}
}
