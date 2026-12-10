package store

import (
	"context"
	"reflect"
	"testing"

	"github.com/dembaca/choirbus/services/bridge/internal/homes"
)

func TestHomeNoteRoundTrip(t *testing.T) {
	kv, _ := open(t)
	ctx := context.Background()
	if _, ok, err := kv.HomeNote(ctx, "web-app"); ok || err != nil {
		t.Fatalf("missing: ok %v err %v", ok, err)
	}
	want := homes.Note{Made: "abcdefghij0123456789abcdef", State: homes.Retired, At: 1700000000, Archived: true}
	if err := kv.SetHomeNote(ctx, "web-app", want); err != nil {
		t.Fatal(err)
	}
	got, ok, err := kv.HomeNote(ctx, "web-app")
	if err != nil || !ok || !reflect.DeepEqual(got, want) {
		t.Fatalf("got %+v ok %v err %v", got, ok, err)
	}
	if _, ok, _ := kv.HomeNote(ctx, "other"); ok {
		t.Fatal("another home's note found")
	}
}

func TestHomeNoteInvalidKey(t *testing.T) {
	kv, _ := open(t)
	ctx := context.Background()
	for _, home := range []string{"a.b", ""} {
		if _, ok, err := kv.HomeNote(ctx, home); ok || err != nil {
			t.Errorf("HomeNote(%q): ok %v err %v", home, ok, err)
		}
		if err := kv.SetHomeNote(ctx, home, homes.Note{State: homes.Active}); err == nil {
			t.Errorf("SetHomeNote(%q): no error", home)
		}
	}
}
