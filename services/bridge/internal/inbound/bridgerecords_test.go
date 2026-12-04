package inbound

import (
	"bytes"
	"flag"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// A person's post and reaction (RT-6.42 step 2) and the bridge's signal
// (RT-6.42 step 7) as a host reads them (#566): the bytes EncodePost,
// EncodeReaction and the running bridge's signal write are the fixtures the
// MCP server's rows run through the readers of today and of the older hosts.
// A permission prompt's answer (permission/poll.go) is written by the same
// EncodePost and EncodeReaction, so it has no fixture of its own.
func TestThePeopleRecordsAndTheSignalAreTheHostFixtures(t *testing.T) {
	post, err := EncodePost(PostBody{Text: "Ship it once the rows are green.", Name: "alice",
		MM: "pst0000000000000000000000a", MMRoot: "pst0000000000000000000000r", Root: 41, Files: 2})
	if err != nil {
		t.Fatal(err)
	}
	checkBridgeRecord(t, "person_post.json", post)
	reaction, err := EncodeReaction(ReactionBody{Emoji: "white_check_mark", Name: "alice",
		MM: "pst0000000000000000000000r", Ref: 41}, true)
	if err != nil {
		t.Fatal(err)
	}
	checkBridgeRecord(t, "person_reaction.json", reaction)
	// the signal as Run publishes it: without bot_prefix and pieces (what every
	// host reads), and with both (the agents' own bots, plan B pieces 6 and 7)
	for _, tc := range []struct {
		file string
		set  func(*Bridge)
	}{
		{"bridge_signal.json", func(b *Bridge) { b.Now = func() time.Time { return fixtureNow } }},
		{"bridge_signal_prefix_pieces.json", func(b *Bridge) {
			b.Now = func() time.Time { return fixtureNow }
			b.BotPrefix, b.Switches = "ab-", allOn{6: true, 7: true}
		}},
	} {
		r := newRigWith(t, nil, tc.set)
		r.connect(1)
		m := waitSignal(t, r.sig)
		if m.Subject != "presence.bridge.home.v1" {
			t.Fatalf("%s: published on %q", tc.file, m.Subject)
		}
		checkBridgeRecord(t, tc.file, m.Data)
	}
}

// updateBridgeRecords rewrites this package's host fixtures from the code
// (#566), the one way they change; without it the committed files are the
// contract the MCP server's rows read (mcp/tests/test_bridge_records_older_hosts.py).
var updateBridgeRecords = flag.Bool("update-bridge-records", false, "rewrite mcp/tests/testdata/bridge_records/*.json")

// bridgeRecordsDir is where the MCP server's tests read the fixtures.
var bridgeRecordsDir = filepath.Join("..", "..", "..", "..", "mcp", "tests", "testdata", "bridge_records")

// checkBridgeRecord compares what the bridge wrote with the fixture, or
// rewrites the fixture under -update-bridge-records.
func checkBridgeRecord(t *testing.T, name string, got []byte) {
	t.Helper()
	path := filepath.Join(bridgeRecordsDir, name)
	if *updateBridgeRecords {
		if err := os.MkdirAll(bridgeRecordsDir, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, append(bytes.Clone(got), '\n'), 0o644); err != nil {
			t.Fatal(err)
		}
		return
	}
	want, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("%s: %v (rerun with -update-bridge-records)", path, err)
	}
	if w := strings.TrimSpace(string(want)); w != string(got) {
		t.Fatalf("%s is not what the bridge writes; a host reads it (#566): rerun with "+
			"-update-bridge-records, then the MCP rows with the tags\n got  %s\n want %s", path, got, w)
	}
}

// fixtureNow is the fixtures' clock: 2027-01-15T08:00:00Z, as the signed records'.
var fixtureNow = time.Unix(1800000000, 0)
