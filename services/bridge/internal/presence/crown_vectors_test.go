package presence

import (
	"encoding/json"
	"os"
	"testing"
	"time"
)

// crownVector is one case of tests/vectors/crown-handover.json (#618): the MCP
// server's test reads the same cases, so both decide the holder alike.
type crownVector struct {
	Name   string `json:"name"`
	Events []struct {
		At   float64 `json:"at"`
		Name string  `json:"name"`
		Take bool    `json:"take"`
		To   string  `json:"to"`
	} `json:"events"`
	Now    float64 `json:"now"`
	Beat   float64 `json:"beat"`
	Holder string  `json:"holder"`
}

func secs(s float64) time.Duration { return time.Duration(s * float64(time.Second)) }

func TestTheHandoverVectorsHoldAsOnTheMCPServer(t *testing.T) {
	raw, err := os.ReadFile("../../../../tests/vectors/crown-handover.json")
	if err != nil {
		t.Fatal(err)
	}
	var doc struct {
		Cases []crownVector `json:"cases"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil || len(doc.Cases) == 0 {
		t.Fatalf("vectors: %v", err)
	}
	for _, v := range doc.Cases {
		t.Run(v.Name, func(t *testing.T) {
			e := newHandover(t)
			e.c.Beat = secs(v.Beat)
			for _, ev := range v.Events {
				e.at(secs(ev.At))
				e.claim(ev.Name, Claim{Take: ev.Take, To: ev.To})
			}
			e.at(secs(v.Now))
			e.holder(v.Holder)
		})
	}
}
