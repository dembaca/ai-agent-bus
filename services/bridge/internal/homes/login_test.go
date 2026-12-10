package homes

import (
	"context"
	"encoding/json"
	"reflect"
	"strings"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"
)

func loginRig(t *testing.T) (NATSLogin, *nats.Conn) {
	t.Helper()
	srv, err := natsserver.NewServer(&natsserver.Options{Host: "127.0.0.1", Port: -1, NoLog: true, NoSigs: true})
	if err != nil {
		t.Fatal(err)
	}
	go srv.Start()
	if !srv.ReadyForConnections(5 * time.Second) {
		t.Fatal("nats-server not ready")
	}
	t.Cleanup(srv.Shutdown)
	nc, err := nats.Connect(srv.ClientURL())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	return NATSLogin{NC: nc}, nc
}

func respond(t *testing.T, nc *nats.Conn, subject, reply string) chan []byte {
	t.Helper()
	got := make(chan []byte, 4)
	if _, err := nc.Subscribe(subject, func(m *nats.Msg) {
		got <- m.Data
		_ = m.Respond([]byte(reply))
	}); err != nil {
		t.Fatal(err)
	}
	if err := nc.Flush(); err != nil {
		t.Fatal(err)
	}
	return got
}

func TestReportChatID(t *testing.T) {
	l, nc := loginRig(t)
	ctx := context.Background()
	reply := `{"v":1,"ok":true}`
	sub, err := nc.Subscribe("bridge.chatid.mattermost.web-app", func(m *nats.Msg) { _ = m.Respond([]byte(reply)) })
	if err != nil {
		t.Fatal(err)
	}
	_ = nc.Flush()
	if err := l.ReportChatID(ctx, "web-app", mmID); err != nil {
		t.Fatal(err)
	}
	for _, c := range []struct{ reply, want string }{
		{`{"v":1,"error":"already set"}`, "already set"},
		{`{"v":1}`, "not acknowledged"},
		{`not json`, "not of the form"},
		{`{"v":2,"ok":true}`, "not of the form"},
	} {
		reply = c.reply
		err := l.ReportChatID(ctx, "web-app", mmID)
		if err == nil || !strings.Contains(err.Error(), c.want) {
			t.Errorf("%s: err %v, want %q", c.reply, err, c.want)
		}
	}
	_ = sub.Unsubscribe()
	_ = nc.Flush()
	if err := l.ReportChatID(ctx, "web-app", mmID); err == nil {
		t.Error("no responder: no error")
	}
}

func TestReportChatIDSendsTheID(t *testing.T) {
	l, nc := loginRig(t)
	got := respond(t, nc, "bridge.chatid.mattermost.web-app", `{"v":1,"ok":true}`)
	if err := l.ReportChatID(context.Background(), "web-app", mmID); err != nil {
		t.Fatal(err)
	}
	var body map[string]any
	if err := json.Unmarshal(<-got, &body); err != nil || body["v"] != float64(1) || body["id"] != mmID {
		t.Fatalf("body %v %v", body, err)
	}
}

func TestPeople(t *testing.T) {
	l, nc := loginRig(t)
	ctx := context.Background()
	reply := `{"v":1,"channel":"web-app","owner":"a1","members":["a2","","a1","a3","a2"]}`
	if _, err := nc.Subscribe("bridge.members.mattermost.web-app", func(m *nats.Msg) { _ = m.Respond([]byte(reply)) }); err != nil {
		t.Fatal(err)
	}
	_ = nc.Flush()
	got, err := l.People(ctx, "web-app")
	if err != nil || !reflect.DeepEqual(got, []string{"a1", "a2", "a3"}) {
		t.Fatalf("got %v %v", got, err)
	}
	reply = `{"v":1,"channel":"other","owner":"a1"}`
	if _, err := l.People(ctx, "web-app"); err == nil {
		t.Fatal("another channel accepted")
	}
	reply = `{"v":1,"channel":"web-app","owner":"","members":[]}`
	if got, err := l.People(ctx, "web-app"); err != nil || len(got) != 0 {
		t.Fatalf("got %v %v", got, err)
	}
}
