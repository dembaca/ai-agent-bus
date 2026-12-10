// bridged mirrors the posts of NATS homes into Mattermost with one bot
// (ADR-016 point 4, RT-6.36). NATS stays the source: the bridge reads a
// home's stream, writes each message once, and remembers the id so a restart
// goes on where it stopped. The other way it carries people's posts and
// reactions in those home channels onto NATS (step 2, RT-6.42): it reads its
// bot's Mattermost WebSocket and publishes on <bus>.hu.<home>.<anchor>.
package main

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/signal"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/dembaca/choirbus/services/bridge/internal/agentbots"
	"github.com/dembaca/choirbus/services/bridge/internal/commands"
	"github.com/dembaca/choirbus/services/bridge/internal/config"
	"github.com/dembaca/choirbus/services/bridge/internal/dmrelay"
	"github.com/dembaca/choirbus/services/bridge/internal/files"
	"github.com/dembaca/choirbus/services/bridge/internal/goal"
	"github.com/dembaca/choirbus/services/bridge/internal/history"
	"github.com/dembaca/choirbus/services/bridge/internal/homes"
	"github.com/dembaca/choirbus/services/bridge/internal/inbound"
	"github.com/dembaca/choirbus/services/bridge/internal/links"
	"github.com/dembaca/choirbus/services/bridge/internal/mirror"
	"github.com/dembaca/choirbus/services/bridge/internal/mm"
	"github.com/dembaca/choirbus/services/bridge/internal/mmws"
	"github.com/dembaca/choirbus/services/bridge/internal/permission"
	"github.com/dembaca/choirbus/services/bridge/internal/presence"
	"github.com/dembaca/choirbus/services/bridge/internal/reader"
	"github.com/dembaca/choirbus/services/bridge/internal/registrar/core"
	"github.com/dembaca/choirbus/services/bridge/internal/registrar/mattermost"
	"github.com/dembaca/choirbus/services/bridge/internal/release"
	"github.com/dembaca/choirbus/services/bridge/internal/requests"
	"github.com/dembaca/choirbus/services/bridge/internal/signing"
	"github.com/dembaca/choirbus/services/bridge/internal/store"
)

func main() {
	log := slog.New(slog.NewJSONHandler(os.Stderr, nil))
	if err := run(log); err != nil {
		log.Error("bridge: stopped", "error", err)
		os.Exit(1)
	}
}

func run(log *slog.Logger) error {
	cfg, err := config.FromEnv(log.Warn)
	if err != nil {
		return err
	}
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	nc, err := connect(cfg)
	if err != nil {
		return err
	}
	defer nc.Close()
	kv, err := store.Open(ctx, nc, cfg.KVBucket)
	if err != nil {
		return err
	}
	seen, err := store.OpenSeen(ctx, nc, cfg.SeenBucket)
	if err != nil {
		return err
	}
	client := mm.New(cfg.MMURL, cfg.MMToken)
	botID, err := client.Me(ctx)
	if err != nil {
		return fmt.Errorf("the bridge bot: %w", err)
	}
	// The homes carried (#318): the login service's records of the homes bound
	// to mattermost, or the homes CB_BRIDGE_HOMES pins, read through the
	// bridge's own consumer bridge_homes made at every start.
	set := homeSet(cfg, client)

	// `shown_as` needs the presence of the names and the home's roster; without
	// presences the bridge runs as before, naming the NATS name.
	snapshot := presence.New()
	// The account records map a person's account to the anchor (RT-6.42) and,
	// the other way round, an agent bot's owner to the account (RT-6.44).
	accounts := &inbound.Accounts{Log: log, Deliver: cfg.Deliver + ".accounts", Stream: "PRESENCE"}
	// The login service's attestations of the agents, read through the bridge's
	// own consumer (made here so the agents' bots can read the readable names
	// #413, ADR-018): piece 10 reads whose request it is and whom it may reach,
	// and the crown records whether each claimant has a fresh record (#400).
	attests := &presence.Attestations{Now: snapshot.ServerNow}
	bots, err := agentBots(ctx, cfg, snapshot, accounts, attests, nc, kv, log)
	if err != nil {
		return err
	}
	h := &health{}
	var wg sync.WaitGroup
	// The homes' rights (#318, RT-6.36): through the login service's callout the
	// credential names each carried home, so the bridge connects again when the
	// carried homes change.
	homesChanged := set.Watch()
	woke := &reconnects{} // a home's reader that stopped tries again at once
	wg.Add(1)
	go func() {
		defer wg.Done()
		renewOnHomes(ctx, nc, set.List, set.CaughtUp, homesChanged, woke, log)
	}()
	permissionDMs := false // set once the permission handler is wired (plan B piece 10)
	fileCopies := false    // set once the file handler is wired (plan B piece 8)
	// Plan B piece 8 (RT-6.33, #411): the copies of the posts with files, written
	// by the homes' mirrors and read by the file request's copy op.
	copies := &mirror.Copies{}
	// Plan B's switches per channel, as the login service writes them from the channel
	// directory (RT-6.39 step 5), through the bridge's own consumer bridge_planb made at
	// every start: the mirror reads piece 6 (asks, RT-6.11) and piece 7 (replies and
	// reactions to a person's post, RT-6.42 step 13), piece 4 decides how a person's post
	// binds (inbound.ProofPiece, #266), and pieces 5, 9 and 12 read them too.
	planb := &presence.Switches{}
	// Plan B piece 9 (piece9.go): the agents' bots show their status, and the
	// crown holder's header line is written with its own bot; nil without
	// the agents' own bots.
	// The crown claims (crowns.go): one view for piece 9 and the crown records.
	claims := newClaims(cfg, snapshot)
	p9 := newPiece9(cfg, set, log, client, bots, snapshot, planb, claims)
	unreadOnDisconnect(nc, claims, attests)
	if attestReaderOn(cfg) {
		// the agent bots' readable names (#413) need the records too
		ar := &presence.AttestReader{Log: log, Deliver: cfg.Deliver + ".attest", Stream: "PRESENCE", Into: attests}
		wg.Add(1)
		go func() {
			defer wg.Done()
			if err := ar.Run(ctx, nc); err != nil && ctx.Err() == nil {
				log.Error("bridge: the attestations stopped", "error", err)
			}
		}()
	}
	// The request scaffold (ADR-014 phase 5): requests on <req>.<kind>.<agent>
	// get this phase's "not built" answer on deliver.<agent>.req.<request id>
	// until a piece is wired in; piece 5 answers the history read and piece 8
	// the files. A lost
	// message fails the request; the handler retries a refused subscription
	// once a minute and only reports why it is not answering, so an image
	// rolled out before the lab's NATS rights leaves requests unanswered and
	// never stops the bridge; /healthz names the failure.
	if cfg.ReqPrefix != "" {
		handlers := p9.handlers()
		// Plan B piece 10 (RT-6.13): a tool permission prompt is DMed to the agent's
		// responsible human, with the agent's own bot when it has one, else the
		// bridge bot; the human's reply or reaction there goes back over NATS on
		// <bus>.hu.dm.<agent>.<anchor token>. A proof of the binding in a home with
		// piece 4 on needs the admin token (without it, no prompt is sent there).
		// Whose request it is and whom it may reach come from the login service's
		// attestations of the agents (attests).
		perm := &permission.Handler{Log: log, Homes: set, Switches: planb, Accounts: accounts,
			Bridge: client, Publisher: inbound.Confirmed{NC: nc}, BusPrefix: cfg.BusPrefix,
			Presence: snapshot, Attest: attests}
		if cfg.AdminToken != "" {
			perm.Users = mm.New(cfg.MMURL, cfg.AdminToken)
		}
		if bots != nil {
			perm.Bots = permissionBots{bots}
		}
		handlers["permission"] = perm.Piece
		permissionDMs = true
		wg.Add(1)
		go func() {
			defer wg.Done()
			perm.Run(ctx)
		}()
		hist := &history.Handler{Log: log, Team: cfg.MMTeam, Homes: set, Presence: snapshot,
			Switches: planb, People: accounts}
		if bots != nil {
			hist.Bots = bots
		}
		handlers["history"] = hist.Piece
		fh := &files.Handler{Log: log, Team: cfg.MMTeam, Presence: snapshot,
			Switches: planb, People: accounts, Copies: copies, Positions: kv, Homes: set}
		if bots != nil {
			fh.Bots = bots
		}
		handlers["file"] = fh.Piece
		// The goal record (RT-6.46): the home's crown holder writes it, the
		// claims - read from the start while this writer is wired, whatever piece
		// 9's switches say (crownClaims) - decide whether
		// the sender is that holder, and only this write reaches the GOALS
		// stream.
		gw := goalWriter(set, cfg, claims, snapshot, goal.NATS{NC: nc})
		handlers["goal"] = gw.Piece
		fileCopies = true
		// the history names files' ids by the same rule as the live event (RT-6.42 step 2, #528)
		hist.FileCopies = fileCopies
		// The DM relay (#460, RT-6.47): a session without a Mattermost bot DMs an
		// agent that reads no NATS DM lane through its OWN bridge-made bot, never
		// the bridge bot; the recipient bot's replies come back on
		// <bus>.relay.dm.<agent>.<user id>. Without the agents' own bots every
		// relay is refused.
		relay := &dmrelay.Handler{Log: log, BotMarker: agentbots.Marker, PropsPrefix: cfg.Prefix,
			Publisher: inbound.Confirmed{NC: nc}, BusPrefix: cfg.BusPrefix}
		if bots != nil {
			relay.Bots = relayBots{bots}
		}
		if cfg.AdminToken != "" {
			// a reply names its bot's owner only as checked against the owner
			// Mattermost keeps, which only the admin token reads (#461 review)
			relay.Owners = adminOwners{mm.New(cfg.MMURL, cfg.AdminToken)}
		}
		// ... and by the anchor the login service's account record binds that
		// owner's account to (#472): without it the bot stays foreign to a
		// bot-less session whose owners are compared by anchors.
		relay.Anchors = accounts
		if me, err := client.Me(ctx); err == nil {
			relay.BridgeBotID = me
		} else {
			log.Warn("bridge: the bridge bot's id was not read; the DM relay cannot refuse it as a recipient", "error", err)
		}
		handlers["dm"] = relay.Piece
		wg.Add(1)
		go func() {
			defer wg.Done()
			relay.Run(ctx)
		}()
		rq := &requests.Handler{Log: log, Prefix: cfg.ReqPrefix, Handlers: handlers}
		h.requests = rq
		wg.Add(1)
		go func() {
			defer wg.Done()
			if err := rq.Run(ctx, nc); err != nil && ctx.Err() == nil {
				log.Error("bridge: the request scaffold stopped", "error", err)
			}
		}()
	}
	pr := &presence.Reader{Log: log, Deliver: cfg.Deliver + ".presence", Into: snapshot}
	pbr := &presence.PlanBReader{Log: log, Deliver: cfg.Deliver + ".planb", Stream: "PRESENCE", Into: planb}
	pr.Shown = p9.shownStore()
	wg.Add(1)
	go func() {
		defer wg.Done()
		if err := pbr.Run(ctx, nc); err != nil && ctx.Err() == nil {
			log.Error("bridge: plan B switches stopped", "error", err)
		}
	}()
	hr := &presence.RecordReader{Log: log, What: "homes", Name: homes.Consumer, Filter: homes.Filter,
		Deliver: cfg.Deliver + ".homes", Stream: "PRESENCE", Into: homes.Sink{Set: set, Log: log}}
	wg.Add(1)
	go func() {
		defer wg.Done()
		if err := hr.Run(ctx, nc); err != nil && ctx.Err() == nil {
			log.Error("bridge: the home records stopped", "error", err)
		}
	}()
	// The memberships the history read checks (RT-6.37, RT-6.42 step 11),
	// through the bridge's own consumer made at every start: the operator's
	// presence consumer carries only presence.*.*, and a restart must have
	// every membership the stream still holds.
	mr := &presence.MembersReader{Log: log, Deliver: cfg.Deliver + ".members", Stream: "PRESENCE", Into: snapshot}
	wg.Add(1)
	go func() {
		defer wg.Done()
		if err := mr.Run(ctx, nc); err != nil && ctx.Err() == nil {
			log.Error("bridge: the memberships stopped", "error", err)
		}
	}()
	wg.Add(1)
	go func() {
		defer wg.Done()
		if err := pr.Run(ctx, nc); err != nil && ctx.Err() == nil {
			log.Error("bridge: presence stopped", "error", err)
			h.failed.Store(true)
			stop()
		}
	}()
	postLinks := newPostLinker(cfg, set, client, kv, log)
	// The post map refuses every write once it is full (discard: new): say so before it is.
	wg.Add(1)
	go func() {
		defer wg.Done()
		kv.WatchSize(ctx, log)
	}()
	// Each carried home's reader, started and stopped as the set changes (#318).
	car := &carrier{set: set, log: log, stuck: h.stuckOn, unnoted: h.answersMissing, reconnected: woke, pipeline: func(home string) (*reader.Reader, *reader.FilterCheck) {
		cid := func(ctx context.Context) (string, error) { return set.ChannelID(ctx, home) }
		lk := &links.Resolver{Presence: snapshot, Roster: roster{client: client, cid: cid},
			Window: 90 * time.Second, TTL: 30 * time.Second}
		mr := &mirror.Mirror{Home: home, Prefix: cfg.Prefix, Log: log, Sink: client, Store: kv, Links: lk,
			Switches: planb, People: client, Directory: accounts, Targets: client, Copies: copies,
			PostLinks: postLinks,
			// RT-6.42 step 14: a console answer noted in the ask's thread, naming
			// the person by the login service's account records.
			Owners: accounts, Usernames: client, Answers: kv, Notes: client}
		if bots != nil {
			mr.Bots = bots
		}
		r := &reader.Reader{Home: home, Deliver: cfg.Deliver + "." + home, Stream: cfg.NATSStream,
			Log: log, Store: kv, Prefix: cfg.BusPrefix, PropsPrefix: cfg.Prefix, Mirror: mr}
		// RT-6.42 step 14: whether the home's consumer carries the console's
		// answers, at the start and hourly; it only logs and names it on /healthz.
		fc := &reader.FilterCheck{Home: home, Stream: cfg.NATSStream, Prefix: cfg.BusPrefix, Log: log,
			Missing: h.answersMissing}
		return r, fc
	}}
	wg.Add(1)
	go func() {
		defer wg.Done()
		car.run(ctx, nc)
	}()

	// People onto NATS (RT-6.42): the account records, the WebSocket and the
	// inbound path. A lost socket or a stopped home does not stop the bridge:
	// the signal runs out and sessions read people on Mattermost (step 9); a
	// subscription to the account records that cannot be made does.
	wg.Add(1)
	go func() {
		defer wg.Done()
		if err := accounts.Run(ctx, nc); err != nil && ctx.Err() == nil {
			log.Error("bridge: the account records stopped", "error", err)
			h.failed.Store(true)
			stop()
		}
	}()
	ws := mmws.New(cfg.MMURL, cfg.MMToken).WithPlainHTTP(cfg.MMAllowHTTP)
	if cfg.MMPlainHTTP {
		log.Warn("bridge: CB_BRIDGE_MM_URL is http to a host that is not loopback (CB_BRIDGE_MM_ALLOW_HTTP);" +
			" the bot token goes to Mattermost in clear text")
	}
	wg.Add(2)
	go func() {
		defer wg.Done()
		_ = ws.Run(ctx)
	}()
	in := &inbound.Bridge{Homes: set, Team: cfg.MMTeam, BusPrefix: cfg.BusPrefix, Log: log,
		MM: client, NATS: inbound.Confirmed{NC: nc}, Store: kv, Seen: seen, Anchors: accounts, Events: ws.Events(), Up: ws.Up}
	// In a home with plan B piece 4 on, a person's post binds by the proof of
	// the account's binding, which only a system admin's token can compare
	// (auth_service, auth_data; RT-6.42 step 3, #266): the admin account's. Without
	// it, every person of such a home goes out under "-" (one warning when the
	// bridge first meets one); with piece 4 off, the record alone binds. The
	// signal names pieces 6 and 7 while each is on (RT-6.11 step 7, RT-6.42 step 13).
	in.Switches = planb
	if cfg.AdminToken != "" {
		in.Users = mm.New(cfg.MMURL, cfg.AdminToken)
	}
	// The signal names piece 10 (RT-6.13) while its switch is on, once the
	// permission handler above is wired.
	in.PermissionDMs = permissionDMs
	in.FileCopies = fileCopies
	if bots != nil {
		in.BotPrefix = cfg.BotPrefix
	}
	go func() {
		defer wg.Done()
		_ = in.Run(ctx)
	}()

	// The sweep of the agents' idle bots (RT-6.44 step 8): in memory, every
	// bot counts as seen at this start.
	if bots != nil {
		sw := &agentbots.Sweeper{Bots: bots, Keep: cfg.BotKeep, Start: time.Now()}
		wg.Add(1)
		go func() {
			defer wg.Done()
			sw.Run(ctx, agentbots.SweepInterval)
		}()
		// the bot records (RT-6.44 step 3): at the start and every minute,
		// valid for three, each bot that holds a client, and by the find-only
		// pass the existing bot of each present agent that holds none
		wg.Add(1)
		go func() {
			defer wg.Done()
			bots.RunRecords(ctx, agentbots.RecordEvery)
		}()
		// the team's room for the bots (#505): a warning and a note on /healthz before the limit
		wg.Add(1)
		go func() {
			defer wg.Done()
			bots.WatchTeam(ctx, cfg.BotKeep, h.teamNote)
		}()
	}
	p9.run(ctx, &wg)

	mux := http.NewServeMux()
	mux.Handle("GET /healthz", h)

	// The slash commands and their signed records (issue #151 step 3) and the
	// release record (step 4): the bridge's own key, the operator's records
	// bucket, and a listener of their own for the commands. Off while
	// CB_BRIDGE_COMMANDS_LISTEN_ADDR is empty and no release is configured.
	started := time.Now()
	var att *core.Attestor
	if cfg.CommandsListen != "" || cfg.ReleaseOn() {
		var err error
		if att, err = signing.Open(cfg.SigningKeyFile); err != nil {
			return err
		}
	}
	var cmds *commands.Server
	if cfg.CommandsListen != "" {
		records, err := store.OpenRecords(ctx, nc, cfg.RecordsBucket)
		if err != nil {
			return err
		}
		cmds, err = commands.New(commands.Config{
			MMURL: cfg.MMURL, MMTeam: cfg.MMTeam, AdminToken: cfg.AdminToken, AllowHTTP: cfg.MMAllowHTTP,
			Attestor: att, Persister: records, ModeTokens: cfg.ModeCommandTokens,
			MandateTokens: cfg.MandateCommandTokens, DebugTokens: cfg.DebugCommandTokens,
			TrustedProxies: cfg.TrustedProxies, Log: log,
		})
		if err != nil {
			return err
		}
		cmds.PruneDebug(ctx)
		// The crown records (RT-6.26, RT-6.38): who holds each bridged home's
		// crown by the claims, for a mandate's session without a bot.
		cmds.SetCrowns(crownView(set, claims, snapshot, attests, planb, nc, log, set.ChannelID))
		cmds.Reads(mux)
		log.Info("bridge: slash commands on", "addr", cfg.CommandsListen, "kid", att.Kid(),
			"mode", len(cfg.ModeCommandTokens) > 0, "mandate", len(cfg.MandateCommandTokens) > 0,
			"debug", len(cfg.DebugCommandTokens) > 0)
		if cfg.CommandsPlainHTTP {
			log.Warn("bridge: CB_BRIDGE_COMMANDS_LISTEN_ADDR is not loopback and has no TLS " +
				"(CB_BRIDGE_COMMANDS_ALLOW_HTTP); the command tokens and the records go in clear text")
		}
	}
	// The Mattermost side of the directory's homes (#318, ADR-023 points 4 and
	// 6): a new home's channel, a halt's and a lift's line, a retired home's
	// channel archived, a mandate ended.
	keeper := homeKeeper(cfg, set, client, botID, accounts, kv, nc, cmds, log)
	wg.Add(1)
	go func() {
		defer wg.Done()
		keeper.Run(ctx)
	}()
	// The goal record's writer (RT-6.46) needs the claims whatever piece 9's
	// switches say: it is wired with the request prefix.
	crowns, goals := cmds != nil, cfg.ReqPrefix != ""
	(&crownClaims{claims: claims, deliver: cfg.Deliver + ".crown", log: log,
		want: func() bool { return crowns || goals || p9.on() }}).run(ctx, &wg, nc)
	// The release record (RT-6.30, #151 step 4): the registrar's route is always
	// answered, with the registrar's exact 404 while no release is set — a host
	// treats it as normal, and an absent route would count as a failed read. The
	// record itself is signed with the same key.
	var rel http.Handler = http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusNotFound)
		_, _ = io.WriteString(w, `{"error":"no release set"}`)
	})
	if cfg.ReleaseOn() {
		var text string
		if cfg.ReleaseSignersFile != "" {
			var err error
			if text, err = release.SignersText(cfg.ReleaseSignersFile); err != nil {
				return fmt.Errorf("CB_BRIDGE_RELEASE_SIGNERS_FILE: %w", err)
			}
		}
		h, err := release.New(text, cfg.ReleaseVersion, cfg.ReleaseWithdrawn, att, started)
		if err != nil {
			return err
		}
		rel = h
		log.Info("bridge: the release record is served", "version", cfg.ReleaseVersion,
			"withdrawn", h.Withdrawn, "signers", cfg.ReleaseSignersFile != "", "kid", att.Kid())
	}
	gated, err := commands.ReadLimit(rel, cfg.TrustedProxies)
	if err != nil {
		return err
	}
	mux.Handle("GET /register/v1/release", gated)
	mainLn, err := net.Listen("tcp", cfg.Listen)
	if err != nil {
		return fmt.Errorf("CB_BRIDGE_LISTEN_ADDR: %w", err)
	}
	srv := &http.Server{Handler: mux, ReadHeaderTimeout: 5 * time.Second,
		ReadTimeout: 30 * time.Second, IdleTimeout: 120 * time.Second}
	go func() {
		if err := srv.Serve(mainLn); err != nil && !errors.Is(err, http.ErrServerClosed) {
			log.Error("bridge: healthz", "error", err)
		}
	}()
	var cmdSrv *http.Server
	if cmds != nil {
		cmdLn, err := net.Listen("tcp", cfg.CommandsListen)
		if err != nil {
			return fmt.Errorf("CB_BRIDGE_COMMANDS_LISTEN_ADDR: %w", err)
		}
		if cfg.CommandsTLSCertFile != "" {
			tcfg, err := commands.TLSConfig(cfg.CommandsTLSCertFile, cfg.CommandsTLSKeyFile)
			if err != nil {
				return err
			}
			cmdLn = tls.NewListener(cmdLn, tcfg)
		}
		cmdSrv = &http.Server{Handler: cmds.Commands(), ReadHeaderTimeout: 5 * time.Second,
			ReadTimeout: 30 * time.Second, IdleTimeout: 120 * time.Second}
		go func() {
			if err := cmdSrv.Serve(cmdLn); err != nil && !errors.Is(err, http.ErrServerClosed) {
				log.Error("bridge: the slash commands stopped", "error", err)
			}
		}()
	}
	log.Info("bridge: up", "homes", set.List(), "pinned", set.IsPinned(), "listen", cfg.Listen)

	<-ctx.Done()
	_ = srv.Shutdown(context.Background())
	if cmdSrv != nil {
		_ = cmdSrv.Shutdown(context.Background())
	}
	wg.Wait()
	if h.failed.Load() {
		return errors.New("a part of the bridge stopped; it exits so the supervisor restarts it")
	}
	return nil
}

// agentBots is the agents' own bots (RT-6.44) when CB_BRIDGE_MM_ADMIN_TOKEN_FILE
// is set, after the start checks; nil keeps the one bridge bot.
// attestReaderOn says whether the bridge reads the login service's
// attestations (#413): the request paths do (pieces 10 and the commands),
// and the agent bots' readable names do too — a bridge that never learns a
// name silently names every bot by the NATS hash.
func attestReaderOn(cfg config.Config) bool {
	return cfg.ReqPrefix != "" || cfg.CommandsListen != "" || cfg.AdminToken != ""
}

func agentBots(ctx context.Context, cfg config.Config, snapshot *presence.Snapshot,
	accounts *inbound.Accounts, attests *presence.Attestations, nc *nats.Conn,
	kv *store.KV, log *slog.Logger) (*agentbots.Bots, error) {
	if cfg.AdminToken == "" {
		return nil, nil
	}
	adm, err := mattermost.New(mattermost.Config{URL: cfg.MMURL, AllowHTTP: cfg.MMAllowHTTP,
		Token: cfg.AdminToken, Team: cfg.MMTeam, HideBotDM: cfg.HideBotDM,
		TokenDescription: agentbots.TokenDescription}, log)
	if err != nil {
		return nil, err
	}
	bots := &agentbots.Bots{Admin: adm, Presence: snapshot, Owners: accounts, Aliases: attests, Prefix: cfg.BotPrefix, URL: cfg.MMURL, Log: log,
		NATS: inbound.Confirmed{NC: nc}, Joins: kv, Usernames: kv}
	if err := bots.Check(ctx, cfg.MMToken); err != nil {
		return nil, err
	}
	log.Info("bridge: the agents' copies go under their own bots", "prefix", cfg.BotPrefix, "keep", cfg.BotKeep.String())
	return bots, nil
}

// connect is the bridge's own NATS user: it reads the bus and publishes only
// people's events and its signal in its homes (RT-6.36, RT-6.42).
func connect(cfg config.Config) (*nats.Conn, error) {
	// The answers to the bridge's own requests go to its own inbox prefix: with
	// the shared _INBOX.> it would read every answer the login service's user
	// gets — the channel directory's raw values among them (RT-6.36 step 1).
	opts := []nats.Option{nats.Name("bridge"), nats.MaxReconnects(-1),
		nats.ReconnectWait(2 * time.Second), nats.CustomInboxPrefix(cfg.Inbox),
		// Through the login service's callout a login is refused while the login
		// service is down or its brake is on (#318, RT-6.36 step 9): the bridge
		// keeps trying, where nats.go would close the connection for good after
		// the same refusal twice.
		nats.IgnoreAuthErrorAbort(),
		// A refused publish or subscribe is logged with its subject; the inbound
		// path also sees its own refusals as errors (inbound.Confirmed).
		nats.ErrorHandler(func(_ *nats.Conn, _ *nats.Subscription, err error) {
			slog.Error("bridge: NATS refused", "error", err)
		})}
	seed, err := nats.NkeyOptionFromSeed(cfg.SeedFile)
	if err != nil {
		return nil, fmt.Errorf("CB_BRIDGE_NATS_SEED_FILE: %w", err)
	}
	opts = append(opts, seed)
	if tlsFirst(cfg.NATSURL) {
		// Over tls:// the handshake comes first, as the login service and the
		// hosts do (RT-6.36): the lab server needs handshake_first in its tls
		// block, and a CA file is only needed when the system does not know it.
		tcfg := &tls.Config{MinVersion: tls.VersionTLS12}
		if cfg.CAFile != "" {
			pool := x509.NewCertPool()
			pem, err := os.ReadFile(cfg.CAFile)
			if err != nil {
				return nil, fmt.Errorf("CB_BRIDGE_CA_FILE: %w", err)
			}
			if !pool.AppendCertsFromPEM(pem) {
				return nil, fmt.Errorf("CB_BRIDGE_CA_FILE %s holds no certificate", cfg.CAFile)
			}
			tcfg.RootCAs = pool
		}
		opts = append(opts, nats.Secure(tcfg), nats.TLSHandshakeFirst())
	}
	return nats.Connect(cfg.NATSURL, opts...)
}

// tlsFirst is true when every URL of the list is tls:// (one pool, one scheme).
func tlsFirst(urls string) bool {
	for _, raw := range strings.Split(urls, ",") {
		u := strings.TrimSpace(raw)
		if !strings.HasPrefix(strings.ToLower(u), "tls://") {
			return false
		}
	}
	return urls != ""
}

// roster is the home's member list for the links resolver.
type roster struct {
	client *mm.Client
	cid    func(context.Context) (string, error)
}

// Members implements links.Roster.
func (r roster) Members(ctx context.Context) ([]links.Member, error) {
	cid, err := r.cid(ctx)
	if err != nil {
		return nil, err
	}
	users, err := r.client.Members(ctx, cid)
	if err != nil {
		return nil, err
	}
	out := make([]links.Member, 0, len(users))
	for _, u := range users {
		out = append(out, links.Member{ID: u.ID, Username: u.Username, Status: u.Status})
	}
	return out, nil
}

// homeSet is the homes CB_BRIDGE_HOMES pins, their channels found by name as
// before #318, or else the directory's records alone; in both, an id the
// directory holds is checked once against the team's channel of the binding's
// name.
func homeSet(cfg config.Config, client *mm.Client) *homes.Set {
	byName := func(ctx context.Context, name string) (string, error) {
		return client.ChannelIDByName(ctx, cfg.MMTeam, name)
	}
	if len(cfg.Homes) == 0 {
		return homes.Directory(byName)
	}
	return homes.Pinned(cfg.Homes, byName)
}

// homeKeeper carries out the directory's homes in Mattermost: with the admin
// token it makes a new home's channel and archives a retired one; without it,
// it only posts the lines and ends the mandates.
func homeKeeper(cfg config.Config, set *homes.Set, client *mm.Client, botID string,
	accounts *inbound.Accounts, kv *store.KV, nc *nats.Conn, cmds *commands.Server,
	log *slog.Logger) *homes.Keeper {
	k := &homes.Keeper{Set: set, Bot: client, BotID: botID, Dir: homes.NATSLogin{NC: nc},
		Accounts: accounts, Notes: kv, Log: log, AccountsChanged: accounts.Watch()}
	if cfg.AdminToken != "" {
		// the same configuration agentBots checked at the start
		if adm, err := mattermost.New(mattermost.Config{URL: cfg.MMURL, AllowHTTP: cfg.MMAllowHTTP,
			Token: cfg.AdminToken, Team: cfg.MMTeam}, log); err == nil {
			k.Admin = adm
		} else {
			log.Error("bridge: no new home gets its channel: the admin token's client", "error", err)
		}
	}
	if cmds != nil {
		k.Mandates = cmds
	}
	return k
}
