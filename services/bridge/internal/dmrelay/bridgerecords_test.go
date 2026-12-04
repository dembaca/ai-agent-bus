package dmrelay

import (
	"bytes"
	"flag"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/dembaca/ai-agent-bus/services/bridge/internal/mm"
)

// A relayed DM reply (RT-6.47 step 4) as a host reads it (#566): the bytes
// encode writes for one carried post are the fixture the MCP server's rows run
// through the readers of today and of the older hosts.
func TestTheRelayedReplyIsTheHostFixture(t *testing.T) {
	data, err := encode(mm.Post{ID: "pst0000000000000000000000c", Message: "Looks good to me.", FileCount: 1,
		CreateAt: fixtureNow.UnixMilli()}, "carol-helper", "Answers review questions", "carol", "carol.x")
	if err != nil {
		t.Fatal(err)
	}
	checkBridgeRecord(t, "dm_relay.json", data)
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
