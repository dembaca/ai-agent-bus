package homes

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"time"

	"github.com/nats-io/nats.go"
)

// The login service's two requests for the bridge (#318): only the bridge's
// NATS user may publish them, and their answers come back on its own inbox
// prefix (CB_BRIDGE_INBOX).
const (
	chatIDSubject  = "bridge.chatid." + Product + "."
	membersSubject = "bridge.members." + Product + "."
	requestTimeout = 5 * time.Second
)

// NATSLogin asks the login service over NATS.
type NATSLogin struct {
	NC *nats.Conn
}

type answer struct {
	V       int      `json:"v"`
	OK      bool     `json:"ok"`
	Error   string   `json:"error"`
	Channel string   `json:"channel"`
	Owner   string   `json:"owner"`
	Members []string `json:"members"`
}

func (l NATSLogin) ask(ctx context.Context, subject string, body any) (answer, error) {
	data, err := json.Marshal(body)
	if err != nil {
		return answer{}, err
	}
	rctx, cancel := context.WithTimeout(ctx, requestTimeout)
	defer cancel()
	m, err := l.NC.RequestWithContext(rctx, subject, data)
	if err != nil {
		return answer{}, fmt.Errorf("%s: %w", subject, err)
	}
	var a answer
	if err := json.Unmarshal(m.Data, &a); err != nil || a.V != 1 {
		return answer{}, fmt.Errorf("%s: an answer not of the form v 1", subject)
	}
	if a.Error != "" {
		return answer{}, fmt.Errorf("%s: the login service: %s", subject, a.Error)
	}
	return a, nil
}

// ReportChatID reports the Mattermost channel the bridge made for a new home;
// the login service writes it once (the same id again is ok).
func (l NATSLogin) ReportChatID(ctx context.Context, home, id string) error {
	a, err := l.ask(ctx, chatIDSubject+home, map[string]any{"v": 1, "id": id})
	if err != nil {
		return err
	}
	if !a.OK {
		return errors.New(chatIDSubject + home + ": not acknowledged")
	}
	return nil
}

// People are the home's owner and members as anchors, each once.
func (l NATSLogin) People(ctx context.Context, home string) ([]string, error) {
	a, err := l.ask(ctx, membersSubject+home, map[string]any{})
	if err != nil {
		return nil, err
	}
	if a.Channel != home {
		return nil, fmt.Errorf("%s: the answer is of another home", membersSubject+home)
	}
	out := make([]string, 0, len(a.Members)+1)
	seen := map[string]bool{}
	for _, anchor := range append([]string{a.Owner}, a.Members...) {
		if anchor != "" && !seen[anchor] {
			seen[anchor] = true
			out = append(out, anchor)
		}
	}
	return out, nil
}
