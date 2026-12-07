package linkguard

import (
	"encoding/json"
	"os"
	"testing"
)

// vector is one case of tests/vectors/links.json: `out` is what the MCP
// server's links.send(in, post_url="") returns.
type vector struct {
	Why string `json:"why"`
	In  string `json:"in"`
	Out string `json:"out"`
}

// TestGuardMatchesTheMCPServersLinkGuard holds the bridge's guard to the vectors
// the MCP server's links.py is tested with too (RT-6.15 step 4, #627): the same
// text in, the same text out, odd links written out and the rest as it was.
func TestGuardMatchesTheMCPServersLinkGuard(t *testing.T) {
	raw, err := os.ReadFile("../../../../tests/vectors/links.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases []vector
	if err := json.Unmarshal(raw, &cases); err != nil || len(cases) < 60 {
		t.Fatalf("the vectors: %v, %d cases", err, len(cases))
	}
	for _, c := range cases {
		if got := Guard(c.In); got != c.Out {
			t.Errorf("%s: Guard(%q)\n got  %q\n want %q", c.Why, c.In, got, c.Out)
		}
		if again := Guard(c.Out); again != c.Out && c.Out == c.In {
			t.Errorf("%s: a text that stays changes on a second pass: %q", c.Why, again)
		}
	}
}

func TestPunycode(t *testing.T) {
	for in, want := range map[string]string{"gіthub": "xn--gthub-n2e", "bücher": "xn--bcher-kva", "рф": "xn--p1ai"} {
		if got, ok := toASCII(in); !ok || got != want {
			t.Errorf("toASCII(%q) = %q, %v; want %q", in, got, ok, want)
		}
	}
}

// TestKnownDifferencesFromPythonIDNA pins where x/net's IDNA (the host name to
// ASCII) and Python's str.encode("idna") (IDNA 2003 with nameprep) still differ.
// Go-only: these hosts are not in the shared vectors. Where x/net refuses a host
// the guard writes it %-encoded (as Python's `except UnicodeError` branch does),
// never a form of its own, so the real characters stay visible and the host never
// shows as the label's.
func TestKnownDifferencesFromPythonIDNA(t *testing.T) {
	for _, c := range []struct{ host, python, golang string }{
		// a label with a leading or trailing hyphen: x/net's label check refuses
		{"-é.de", "xn----bga.de", "-%C3%A9.de"},
		{"é-.de", "xn----9fa.de", "%C3%A9-.de"},
		// a label that starts with a combining mark
		{"́é.de", "xn--9ca58h.de", "%CC%81%C3%A9.de"},
		// a code point unassigned in x/net's Unicode tables (U+0378)
		{"é͸.de", "xn--9ca42k.de", "%C3%A9%CD%B8.de"},
	} {
		if got := ascii("http://" + c.host + "/p"); got != "http://"+c.golang+"/p" {
			t.Errorf("ascii(%q) = %q; Python gives http://%s/p, Go has been http://%s/p", c.host, got, c.python, c.golang)
		}
	}
	// The same on both sides, though the 2003 and 2008 rules differ: sharp s and
	// final sigma fold as in 2003 (transitional processing), joiners map to nothing.
	for in, want := range map[string]string{"faß.de": "fass.de", "ςx.gr": "xn--x-zmb.gr", "a‍b.de": "ab.de"} {
		if got := ascii("http://" + in + "/p"); got != "http://"+want+"/p" {
			t.Errorf("ascii(%q) = %q, want %q", in, got, want)
		}
	}
}
