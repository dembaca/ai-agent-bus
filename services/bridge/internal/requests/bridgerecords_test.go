package requests

import (
	"bytes"
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

// A request's answer (RT-6.42 step 11) as a host reads it (#566): the bytes
// the running handler publishes for a result and for a coded error are the
// fixtures the MCP server's rows run through the readers of today and of the
// older hosts.
func TestTheRequestAnswersAreTheHostFixtures(t *testing.T) {
	srv, nc := start(t)
	ch := watch(t, nc)
	var calls atomic.Int32
	startHandler(t, srv, nc, &Handler{Log: quiet, Prefix: "req",
		Handlers: map[string]Piece{"history": func(context.Context, string, Request) ([]Reply, error) {
			if calls.Add(1) == 1 {
				return []Reply{{Result: json.RawMessage(`{"messages":[{"id":"pst0000000000000000000000a","text":"Ship it."}]}`)}}, nil
			}
			return nil, fmt.Errorf("history: %w", codedError{"not this channel", "not_this_channel"})
		}}})
	for _, file := range []string{"request_answer.json", "request_answer_error.json"} {
		publish(t, nc, "req.history.alice", body("history", goodID))
		m := want(t, ch, time.Second)
		if m.Subject != "deliver.alice.req."+goodID {
			t.Fatalf("%s: published on %q", file, m.Subject)
		}
		checkBridgeRecord(t, file, m.Data)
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
