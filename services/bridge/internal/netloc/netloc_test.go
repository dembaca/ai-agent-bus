package netloc

import (
	"encoding/json"
	"os"
	"strings"
	"testing"
)

func TestLoopback(t *testing.T) {
	for host, want := range map[string]bool{
		"127.0.0.1": true, "127.8.9.10": true, "::1": true, "localhost": true, "LocalHost": true,
		"localhost.example": false, "10.0.0.5": false, "chat.example": false, "": false, "::": false,
	} {
		if got := Loopback(host); got != want {
			t.Errorf("Loopback(%q) = %v, want %v", host, got, want)
		}
	}
}

// TestConsoleOriginSharedWithPython reads the console address vectors the MCP
// server's served.console_origin is checked against too (RT-6.6 step 7, #541).
func TestConsoleOriginSharedWithPython(t *testing.T) {
	raw, err := os.ReadFile("../header/testdata/console_urls.json")
	if err != nil {
		t.Fatal(err)
	}
	var v struct {
		Cases []struct {
			In   string  `json:"in"`
			Want *string `json:"want"`
			Why  string  `json:"why"`
		} `json:"cases"`
	}
	if err := json.Unmarshal(raw, &v); err != nil {
		t.Fatal(err)
	}
	if len(v.Cases) < 40 {
		t.Fatalf("%d cases", len(v.Cases))
	}
	for _, c := range v.Cases {
		got, err := ConsoleOrigin(c.In)
		switch {
		case c.Want == nil && err == nil:
			t.Errorf("%s: %q accepted as %q", c.Why, c.In, got)
		case c.Want != nil && err != nil:
			t.Errorf("%s: %q refused: %v", c.Why, c.In, err)
		case c.Want != nil && got != *c.Want:
			t.Errorf("%s: %q gave %q, want %q", c.Why, c.In, got, *c.Want)
		}
		if err != nil && c.In != "" && strings.Contains(err.Error(), c.In) {
			t.Errorf("%s: the error repeats the address: %v", c.Why, err)
		}
	}
}
