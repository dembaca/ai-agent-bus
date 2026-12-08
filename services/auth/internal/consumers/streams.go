// Package consumers is the login service's consumer management (ADR-014,
// point 16): it creates the streams of the bus with the settings the
// permission model was proven with, makes the push consumers an agent reads
// from, and removes them again at sign-off, when a channel is dropped from
// the credential and when the emergency brake holds the agent's owner.
//
// The connection it works on is the only holder of JetStream API rights, in
// the tenant account. Nothing here logs a token.
package consumers

import (
	"errors"
	"fmt"
	"strings"
	"time"
)

// Names of the streams.
const (
	BusStream      = "BUS"
	PresenceStream = "PRESENCE"
	// StatsStream keeps the agents' STATS lines on <stats>.<agent>, apart
	// from the chat's BUS stream (RT-6.43): no channel consumer delivers them.
	StatsStream = "STATS"
	// GoalsStream keeps the homes' goal records on <goals>.<home>.v1, apart
	// from the chat's BUS stream (RT-6.46): the bridge writes one for the
	// home's crown holder, the home's agents and the console read it.
	GoalsStream = "GOALS"
	// AskCardsStream keeps the full ask cards on <askcards>.<home>.<agent>.<ask seq>,
	// one per open ask (#667): an agent publishes its own, in its home alone, and a
	// console login reads those of its channels through its askcards consumer.
	AskCardsStream = "ASKCARDS"
)

// DefaultStatsPrefix is the STATS lines' subject prefix when none is set
// (CB_AUTH_STATS_PREFIX).
const DefaultStatsPrefix = "stats"

// DefaultGoalsPrefix is the goal records' subject prefix when none is set
// (CB_AUTH_GOALS_PREFIX).
const DefaultGoalsPrefix = "goals"

// DefaultAskCardsPrefix is the ask cards' subject prefix when none is set
// (CB_AUTH_ASKCARDS_PREFIX, #667).
const DefaultAskCardsPrefix = "askcards"

// DefaultReqPrefix is the request subjects' prefix when none is set
// (CB_AUTH_REQ_PREFIX, as the bridge's CB_BRIDGE_REQ_PREFIX defaults to it).
const DefaultReqPrefix = "req"

// Limits and defaults of the streams.
const (
	// MaxHistory is how far back a channel's messages are kept, and the
	// furthest back a consumer may start.
	MaxHistory = 14 * 24 * time.Hour
	// PresenceMaxAge is how long an orphaned presence subject stays.
	PresenceMaxAge = 24 * time.Hour

	// StatsMaxAge is how long a STATS line stays: a year of history, the
	// statistics the stats channel held imported included (RT-6.45). Change it
	// here (to 180 days, say): the service updates an existing stream to it,
	// up or down, at its next start. At most statsAgeCeiling.
	StatsMaxAge = 365 * 24 * time.Hour
	// StatsMaxMsgsPerSubject is how many lines one agent's subject keeps: a
	// name that floods pushes out only its own oldest lines. Updated in
	// place like the age; at most statsPerSubjectCeiling.
	StatsMaxMsgsPerSubject = 500

	// statsAgeCeiling and statsPerSubjectCeiling are what checkStream allows
	// an existing STATS before the in-place update (RT-6.45): a stream made
	// with a longer age or a larger cap than the current ones (a shortened
	// StatsMaxAge, a rollback) passes, so the update can bring it down; one
	// beyond these bounds, unlimited or zero is refused.
	statsAgeCeiling        = 365 * 24 * time.Hour
	statsPerSubjectCeiling = 500

	// GoalsMaxAge is how long a goal record stays: 90 days of updates, enough
	// for a goal that runs for weeks to keep its trend (RT-6.46). Change it
	// here: like the STATS limits, an existing GOALS stream is refused when it
	// is longer than the ceiling, and a shorter one is left as it is.
	GoalsMaxAge = 90 * 24 * time.Hour
	// GoalsMaxMsgsPerSubject is how many updates one home's record keeps: an
	// hourly check for a goal that runs weeks needs more than the STATS cap.
	GoalsMaxMsgsPerSubject = 1000

	// goalsAgeCeiling and goalsPerSubjectCeiling are what checkStream allows
	// an existing GOALS, like the STATS ceilings (RT-6.45).
	goalsAgeCeiling        = 90 * 24 * time.Hour
	goalsPerSubjectCeiling = 1000

	// AskCardsMaxAge is how long an ask card stays (#667): a day, like an
	// orphaned presence subject; an answered or dropped ask's card is gone with
	// it at the latest then. An existing ASKCARDS with a longer age is refused,
	// a shorter one is left as it is.
	AskCardsMaxAge = 24 * time.Hour

	DefaultBusMaxBytes      int64 = 1 << 30
	DefaultPresenceMaxBytes int64 = 16 << 20
	DefaultStatsMaxBytes    int64 = 1 << 30
	DefaultGoalsMaxBytes    int64 = 1 << 30
	// DefaultAskCardsMaxBytes: ASKCARDS discards the oldest card when full, so
	// one agent that floods it pushes out only cards, never a presence, a crown
	// claim or an ask record (they are on PRESENCE).
	DefaultAskCardsMaxBytes int64 = 64 << 20
)

const (
	busMaxMsgSize      = 65536
	presenceMaxMsgSize = 4096
	statsMaxMsgSize    = 8192
	// goalsMaxMsgSize holds a home's whole snapshot: several goals with their
	// steps, links and estimate (RT-6.46).
	goalsMaxMsgSize = 32768
	// askCardsMaxMsgSize holds one full ask card: 16 000 characters of wording
	// and the JSON around them (#667).
	askCardsMaxMsgSize = 20480
)

// BusStreamJSON is the creation request of the BUS stream for the subject
// prefix: the configuration native_sender_test.go proves. maxBytes <= 0 takes
// DefaultBusMaxBytes.
func BusStreamJSON(prefix string, maxBytes int64) string {
	if maxBytes <= 0 {
		maxBytes = DefaultBusMaxBytes
	}
	return streamJSON(BusStream, prefix+".>", fmt.Sprintf(`"max_age":%d,"max_bytes":%d,"max_msg_size":%d`,
		int64(MaxHistory), maxBytes, busMaxMsgSize))
}

// PresenceStreamJSON is the creation request of the PRESENCE stream: one
// message per subject. maxBytes <= 0 takes DefaultPresenceMaxBytes.
func PresenceStreamJSON(prefix string, maxBytes int64) string {
	if maxBytes <= 0 {
		maxBytes = DefaultPresenceMaxBytes
	}
	return streamJSON(PresenceStream, prefix+".>", fmt.Sprintf(`"max_age":%d,"max_msgs_per_subject":1,"max_bytes":%d,"max_msg_size":%d`,
		int64(PresenceMaxAge), maxBytes, presenceMaxMsgSize))
}

// StatsStreamJSON is the creation request of the STATS stream (RT-6.43,
// RT-6.45): StatsMaxAge (365 days), at most 500 lines per agent's subject,
// 8 KiB per line, the oldest discarded. maxBytes <= 0 takes
// DefaultStatsMaxBytes.
func StatsStreamJSON(prefix string, maxBytes int64) string {
	if maxBytes <= 0 {
		maxBytes = DefaultStatsMaxBytes
	}
	return streamJSON(StatsStream, prefix+".>", fmt.Sprintf(`"max_age":%d,"max_msgs_per_subject":%d,"max_bytes":%d,"max_msg_size":%d`,
		int64(StatsMaxAge), StatsMaxMsgsPerSubject, maxBytes, statsMaxMsgSize))
}

// GoalsStreamJSON is the creation request of the GOALS stream (RT-6.46): the
// homes' goal records, 90 days of updates, at most 1000 per home,
// 32 KiB each, the oldest discarded. maxBytes <= 0 takes
// DefaultGoalsMaxBytes.
func GoalsStreamJSON(prefix string, maxBytes int64) string {
	if maxBytes <= 0 {
		maxBytes = DefaultGoalsMaxBytes
	}
	return streamJSON(GoalsStream, prefix+".>", fmt.Sprintf(`"max_age":%d,"max_msgs_per_subject":%d,"max_bytes":%d,"max_msg_size":%d`,
		int64(GoalsMaxAge), GoalsMaxMsgsPerSubject, maxBytes, goalsMaxMsgSize))
}

// AskCardsStreamJSON is the creation request of the ASKCARDS stream (#667): one
// card per subject <askcards>.<home>.<agent>.<ask seq>, a day at most, 20 KiB
// each, the oldest discarded. maxBytes <= 0 takes DefaultAskCardsMaxBytes.
func AskCardsStreamJSON(prefix string, maxBytes int64) string {
	if maxBytes <= 0 {
		maxBytes = DefaultAskCardsMaxBytes
	}
	return streamJSON(AskCardsStream, prefix+".>", fmt.Sprintf(`"max_age":%d,"max_msgs_per_subject":1,"max_bytes":%d,"max_msg_size":%d`,
		int64(AskCardsMaxAge), maxBytes, askCardsMaxMsgSize))
}

func streamJSON(name, subject, limits string) string {
	return fmt.Sprintf(`{"name":%q,"subjects":[%q],"retention":"limits","storage":"file","discard":"old",
%s,"num_replicas":1,"no_ack":true,"duplicate_window":%d,
"allow_direct":false,"mirror_direct":false,"deny_delete":true,"deny_purge":true,"allow_rollup_hdrs":false,
"allow_msg_ttl":false,"allow_msg_counter":false,"allow_atomic":false,"allow_msg_schedules":false,"allow_batched":false}`,
		name, subject, limits, DuplicateWindow.Nanoseconds())
}

// DuplicateWindow is the streams' message-id window: as short as works, since
// a guessed id suppresses another agent's message within it.
const DuplicateWindow = 100 * time.Millisecond

// ErrUnsafeStream: an existing stream differs from the safe configuration.
var ErrUnsafeStream = errors.New("stream configuration is unsafe")

// pinned says what of a stream's per-subject cap, message size and storage differs from the
// one created for the stats, the goal records and the ask cards: a cap within 1 and
// perSubject, exactly msgSize bytes a message, on file.
func pinned(got map[string]any, perSubject, msgSize int) []string {
	var bad []string
	num := func(k string) float64 { v, _ := got[k].(float64); return v }
	if n := num("max_msgs_per_subject"); n <= 0 || n > float64(perSubject) {
		bad = append(bad, fmt.Sprintf("max_msgs_per_subject is not within 1 and %d", perSubject))
	}
	if num("max_msg_size") != float64(msgSize) {
		bad = append(bad, fmt.Sprintf("max_msg_size is not %d", msgSize))
	}
	if got["storage"] != "file" {
		bad = append(bad, "storage is not file")
	}
	return bad
}

// ageCeilings are the longest max_age checkStream allows a stream; MaxHistory
// for one not named.
var ageCeilings = map[string]time.Duration{
	PresenceStream: PresenceMaxAge,
	StatsStream:    statsAgeCeiling,
	GoalsStream:    goalsAgeCeiling,
	AskCardsStream: AskCardsMaxAge,
}

// pinnedAs are the streams whose per-subject cap and message size checkStream
// pins as created (pinned): STATS (RT-6.43), GOALS (RT-6.46), ASKCARDS (#667).
var pinnedAs = map[string]struct{ perSubject, msgSize int }{
	StatsStream:    {statsPerSubjectCeiling, statsMaxMsgSize},
	GoalsStream:    {goalsPerSubjectCeiling, goalsMaxMsgSize},
	AskCardsStream: {1, askCardsMaxMsgSize},
}

// checkStream compares the configuration the server kept with the safety
// settings of the model. Any allow_* switch that is on, anything but
// no_ack, deny_delete, deny_purge, a size limit and discard old fails.
func checkStream(name, subject string, got map[string]any) error {
	var bad []string
	flag := func(k string) bool { v, _ := got[k].(bool); return v }
	num := func(k string) float64 { v, _ := got[k].(float64); return v }
	if !flag("no_ack") {
		bad = append(bad, "no_ack is off")
	}
	if !flag("deny_delete") {
		bad = append(bad, "deny_delete is off")
	}
	if !flag("deny_purge") {
		bad = append(bad, "deny_purge is off")
	}
	for k, v := range got {
		if (strings.HasPrefix(k, "allow_") || k == "mirror_direct") && v == true {
			bad = append(bad, k+" is on")
		}
	}
	for _, k := range []string{"mirror", "sources", "republish"} {
		if set(got[k]) {
			bad = append(bad, k+" is set")
		}
	}
	if num("max_bytes") <= 0 {
		bad = append(bad, "no max_bytes")
	}
	if num("max_msg_size") <= 0 {
		bad = append(bad, "no max_msg_size")
	}
	if got["retention"] != "limits" {
		bad = append(bad, "retention is not limits")
	}
	maxAge := time.Duration(num("max_age"))
	limit, ok := ageCeilings[name]
	if !ok {
		limit = MaxHistory
	}
	if maxAge <= 0 || maxAge > limit {
		bad = append(bad, fmt.Sprintf("max_age is not within 0 and %s", limit))
	}
	// The message-id window is the side channel's reach (ADR-014 point 16,
	// condition 1): no wider than the one this package creates.
	if dw := time.Duration(num("duplicate_window")); dw <= 0 || dw > DuplicateWindow {
		bad = append(bad, fmt.Sprintf("duplicate_window is not within 0 and %s", DuplicateWindow))
	}
	if got["discard"] != "old" {
		bad = append(bad, "discard is not old")
	}
	if name == PresenceStream && num("max_msgs_per_subject") != 1 {
		bad = append(bad, "max_msgs_per_subject is not 1")
	}
	if p, ok := pinnedAs[name]; ok { // pinned as created
		bad = append(bad, pinned(got, p.perSubject, p.msgSize)...)
	}
	if set(got["subject_transform"]) {
		bad = append(bad, "subject_transform is set")
	}
	if subs, ok := got["subjects"].([]any); !ok || len(subs) != 1 || subs[0] != subject {
		bad = append(bad, "subjects are not exactly "+subject)
	}
	if len(bad) > 0 {
		return fmt.Errorf("%w: %s: %s", ErrUnsafeStream, name, strings.Join(bad, ", "))
	}
	return nil
}

// set says whether a JSON value is there and not empty.
func set(v any) bool {
	switch x := v.(type) {
	case nil:
		return false
	case []any:
		return len(x) > 0
	case map[string]any:
		return len(x) > 0
	}
	return true
}
