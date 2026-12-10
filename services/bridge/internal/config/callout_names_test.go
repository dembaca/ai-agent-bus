package config

import (
	"strings"
	"testing"
)

// #318, RT-6.36 step 9: the bridge's credential from the login service's
// callout grants only its default bucket, stream, delivery and inbox names,
// and since 0.115.0 no static user grants others. Unset or set to the
// default, each starts; another value refuses the start and names the
// setting, the value and the default; the old spelling beside the new counts
// alike. CB_BRIDGE_RECORDS_BUCKET is no such name: it is gone with the slash
// commands (ADR-029) and refuses the start at any value (TestTheRecordsSettings).
func TestTheBridgeKeepsTheCalloutsNames(t *testing.T) {
	c, err := Load(mapEnv(loadable(), nil))
	if err != nil {
		t.Fatal(err)
	}
	if c.KVBucket != "BUS_BRIDGE" || c.SeenBucket != "BUS_BRIDGE_SEEN" ||
		c.NATSStream != "BUS" || c.Deliver != "deliver.bridge" || c.Inbox != "_INBOX_bridge" {
		t.Fatalf("the defaults: %+v", c)
	}
	for _, n := range calloutNames {
		env := loadable()
		env[n[0]] = n[1]
		if _, err := Load(mapEnv(env, nil)); err != nil {
			t.Errorf("%s set to its default %q: %v", n[0], n[1], err)
		}
		env[n[0]] = n[1] + "_OTHER"
		_, err := Load(mapEnv(env, nil))
		if err == nil {
			t.Errorf("%s %q started", n[0], n[1]+"_OTHER")
			continue
		}
		for _, want := range []string{n[0], n[1] + "_OTHER", n[1], "0.115.0"} {
			if !strings.Contains(err.Error(), want) {
				t.Errorf("%s: %v does not name %s", n[0], err, want)
			}
		}
	}
	// Both spellings set alike to another inbox pass the names' check of env.Get
	// (an old name alone is refused there since 0.106.0) and reach this one.
	env := loadable()
	env["BRIDGE_INBOX"], env["CB_BRIDGE_INBOX"] = "_INBOX_other", "_INBOX_other"
	if _, err := Load(mapEnv(env, nil)); err == nil || !strings.Contains(err.Error(), "callout grants only") {
		t.Fatalf("both spellings with another inbox: %v", err)
	}
}
