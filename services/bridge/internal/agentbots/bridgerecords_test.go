package agentbots

import (
	"bytes"
	"flag"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/dembaca/ai-agent-bus/services/bridge/internal/registrar/core"
)

// The bot record as a host reads it (#566, RT-6.44 step 3): the bytes
// announce publishes are the fixtures the MCP server's rows run through the
// readers of today and of the older hosts. Made-up names: a hash-form agent
// name, an owner alice, the bridge's prefix ab-.
const (
	fxAgent = "q7k2m9x4p3r5t6v2w3y4z5a6b"  // an agent's NATS name, its hash form
	fxBot   = "bot0000000000000000000000a" // the bot's Mattermost id
	fxOwner = "acc0000000000000000000000a" // the owner's Mattermost account id
)

// rawPubs keeps the exact bytes of the last publish.
type rawPubs struct {
	subject string
	data    []byte
}

func (p *rawPubs) Publish(subject string, data []byte) error {
	p.subject, p.data = subject, bytes.Clone(data)
	return nil
}

// #566: the record of a bot under the hash form (<prefix><NATS name>), of one
// under the readable form (<prefix><owner>-<short>, #413), which a 0.108.0
// host refuses, and of a bot that is gone (all three null).
func TestTheBotRecordsAreTheHostFixtures(t *testing.T) {
	for _, tc := range []struct {
		file, username string
		aliases        Aliases
	}{
		{"bot_record_hash.json", "ab-" + fxAgent, nil},
		{"bot_record_readable.json", "ab-alice-q7k2", fakeAliases{fxAgent: "alice-q7k2"}},
		{"bot_record_gone.json", "", nil},
	} {
		p := &rawPubs{}
		b := &Bots{Prefix: "ab-", Log: quiet(), NATS: p, Aliases: tc.aliases,
			Now: func() time.Time { return fixtureNow }}
		if tc.username == "" {
			b.announce(fxAgent, nil, "")
		} else {
			name := b.botName(fxAgent)
			if name != tc.username {
				t.Fatalf("%s: the bot is made as %q, want %q", tc.file, name, tc.username)
			}
			b.announce(fxAgent, &core.Agent{ID: fxBot, Username: name}, fxOwner)
		}
		if p.subject != RecordPrefix+fxAgent+".v1" {
			t.Fatalf("%s: published on %q", tc.file, p.subject)
		}
		checkBridgeRecord(t, tc.file, p.data)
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
