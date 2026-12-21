//go:build probe

package main

// M0 self-test (docs/desktop_client_plan.md section 8): built with -tags probe and run with
// ALETHEIA_CLIENT_PROBE=<result file>. Instead of Python it starts a fake backend that checks the token
// and sends five events 400 ms apart; the page runs its checks, reports, and the client quits.

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"strconv"
	"sync"
	"time"

	"github.com/wailsapp/wails/v3/pkg/application"
)

type Probe struct {
	live bool
	out  string
	app  *application.App
	fake *fakeBackend
	once sync.Once
}

func newProbe() *Probe {
	p := &Probe{out: os.Getenv("ALETHEIA_CLIENT_PROBE"), live: os.Getenv("ALETHEIA_CLIENT_PROBE_LIVE") == "1"}
	if p.out != "" && !p.live {
		p.fake = &fakeBackend{}
	}
	return p
}

func (p *Probe) Enabled() bool { return p.out != "" }

// Live: the real Python backend runs and the page only reads (sessions, one session's turns); no
// message is sent, so no model is called.
func (p *Probe) Live() bool { return p.live }

// Directory, in a live probe, is chosen as the working directory before the message is sent
// (ALETHEIA_CLIENT_PROBE_DIR), through the same check as the page's dialog.
func (p *Probe) Directory() string {
	if !p.live {
		return ""
	}
	return os.Getenv("ALETHEIA_CLIENT_PROBE_DIR")
}

// Message, in a live probe, is sent once in a new session (ALETHEIA_CLIENT_PROBE_SEND): this calls the
// real model, so it is set only with the user's consent.
func (p *Probe) Message() string {
	if !p.live {
		return ""
	}
	return os.Getenv("ALETHEIA_CLIENT_PROBE_SEND")
}

// Report writes the page's result next to the Go side's timings and quits.
func (p *Probe) Report(result string) {
	p.finish(result)
}

func (p *Probe) finish(result string) {
	p.once.Do(func() {
		record := map[string]any{"page": json.RawMessage(result), "sent_ms": p.fake.sentTimes(), "posted": p.fake.postedBodies()}
		if !json.Valid([]byte(result)) {
			record["page"] = result
		}
		data, _ := json.MarshalIndent(record, "", "  ")
		_ = os.WriteFile(p.out, data, 0o600)
		if p.app != nil {
			go p.app.Quit()
		}
	})
}

func (p *Probe) attach(app *application.App) {
	p.app = app
	if p.out != "" {
		go func() {
			wait := 60 * time.Second
			if p.live {
				wait = 600 * time.Second
			}
			time.Sleep(wait)
			p.finish(`{"timeout":true}`)
		}()
	}
}

func (p *Probe) backend() backendRunner {
	if p.fake == nil {
		return nil
	}
	return p.fake
}

type fakeBackend struct {
	approved chan string // the decision the page sent for the run's approval card
	posted   []string    // message bodies the page sent

	mu     sync.Mutex
	server *http.Server
	base   *url.URL
	token  string
	ready  bool
	start  time.Time
	sent   []int64
}

func (f *fakeBackend) Start(ctx context.Context) error {
	port, err := FreePort()
	if err != nil {
		return err
	}
	token, err := NewToken()
	if err != nil {
		return err
	}
	mux := http.NewServeMux()
	auth := func(r *http.Request) bool { return r.Header.Get("Authorization") == "Bearer "+token }
	mux.HandleFunc("GET /api/health", func(w http.ResponseWriter, r *http.Request) {
		if !auth(r) {
			http.Error(w, `{"detail":"unauthorized"}`, http.StatusUnauthorized)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(probeHealth))
	})
	f.addConversation(mux, auth)
	mux.HandleFunc("POST /api/echo", func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		reply, _ := json.Marshal(map[string]any{
			"auth": auth(r), "cookie": r.Header.Get("Cookie") != "", "origin": r.Header.Get("Origin"),
			"body": string(body),
		})
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write(reply)
	})
	mux.HandleFunc("GET /api/runs/probe/events", func(w http.ResponseWriter, r *http.Request) {
		if !auth(r) {
			http.Error(w, "unauthorized", http.StatusUnauthorized)
			return
		}
		after, _ := strconv.Atoi(r.Header.Get("Last-Event-ID"))
		w.Header().Set("Content-Type", "text/event-stream")
		flusher := w.(http.Flusher)
		for id := after + 1; id <= 6; id++ {
			kind, data := "step", fmt.Sprintf(`{"type":"step","n":%d,"text":"第 %d 步"}`, id, id)
			if id == 6 {
				kind, data = "completed", `{"type":"completed","content":"完成"}`
			}
			_, _ = fmt.Fprintf(w, "id: %d\nevent: %s\ndata: %s\n\n", id, kind, data)
			flusher.Flush()
			f.mu.Lock()
			f.sent = append(f.sent, time.Since(f.start).Milliseconds())
			f.mu.Unlock()
			if id < 6 {
				select {
				case <-time.After(400 * time.Millisecond):
				case <-r.Context().Done():
					return
				}
			}
		}
	})
	f.mu.Lock()
	f.token, f.start = token, time.Now()
	f.base = &url.URL{Scheme: "http", Host: "127.0.0.1:" + strconv.Itoa(port)}
	f.server = &http.Server{Addr: f.base.Host, Handler: mux}
	f.mu.Unlock()
	go func() { _ = f.server.ListenAndServe() }()
	for i := 0; i < 50; i++ {
		if resp, err := http.Get(f.base.String() + "/api/none"); err == nil {
			resp.Body.Close()
			break
		}
		time.Sleep(20 * time.Millisecond)
	}
	f.mu.Lock()
	f.ready = true
	f.mu.Unlock()
	return nil
}

func (f *fakeBackend) Endpoint() (*url.URL, string, bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if !f.ready {
		return nil, "", false
	}
	base := *f.base
	return &base, f.token, true
}

func (f *fakeBackend) Stop() {
	f.mu.Lock()
	server := f.server
	f.mu.Unlock()
	if server != nil {
		_ = server.Close()
	}
}

func (f *fakeBackend) sentTimes() []int64 {
	if f == nil {
		return nil
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]int64(nil), f.sent...)
}

// ---- M1: a scripted conversation for the page's UI check ---------------------------------------

const probeHealth = `{"status":"ok","longterm_memory":false,"write_enabled":false,"project_instructions":false,` +
	`"active_runs":0,"options":{"modes":["single"],"default_mode":"single","runners":["loop"],"default_runner":"loop",` +
	`"write_available":false,"write_default":false,"memory_available":false,"memory_default":false}}`

// The note text the fake backend sends; the page must show it as given (D-127).
const probeJSONNotice = "（探针）后端写好的提示文字"

// The final answer exercises the renderer: a code block, a link, a table, a script that must stay text.
const probeAnswer = "## 结果\n\n文件里只有一行。\n\n```python\nprint(\"hi\")\n```\n\n" +
	"[说明](https://example.org/doc)\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n<script>window.bad=1</script>"

func (f *fakeBackend) addConversation(mux *http.ServeMux, auth func(*http.Request) bool) {
	f.approved = make(chan string, 1)
	json200 := func(w http.ResponseWriter, body string) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(body))
	}
	mux.HandleFunc("GET /api/sessions", func(w http.ResponseWriter, r *http.Request) { json200(w, `{"sessions":[]}`) })
	mux.HandleFunc("GET /api/sessions/{id}/turns", func(w http.ResponseWriter, r *http.Request) { json200(w, `{"turns":[]}`) })
	mux.HandleFunc("POST /api/sessions/{id}/messages", func(w http.ResponseWriter, r *http.Request) {
		if !auth(r) {
			http.Error(w, "unauthorized", http.StatusUnauthorized)
			return
		}
		body, _ := io.ReadAll(r.Body)
		f.mu.Lock()
		f.posted = append(f.posted, string(body))
		f.mu.Unlock()
		w.WriteHeader(http.StatusAccepted)
		json200(w, `{"run_id":"probe-run","events":"/api/runs/probe-run/events","created":true}`)
	})
	mux.HandleFunc("POST /api/runs/probe-run/approvals", func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			ApprovalID string `json:"approval_id"`
			Decision   string `json:"decision"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		if body.ApprovalID == "a1" {
			select {
			case f.approved <- body.Decision:
			default:
			}
		}
		json200(w, `{"status":"running"}`)
	})
	mux.HandleFunc("GET /api/runs/probe-run/events", func(w http.ResponseWriter, r *http.Request) {
		if !auth(r) {
			http.Error(w, "unauthorized", http.StatusUnauthorized)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		flusher := w.(http.Flusher)
		send := func(id int, kind string, data map[string]any) {
			data["type"] = kind
			raw, _ := json.Marshal(data)
			_, _ = fmt.Fprintf(w, "id: %d\nevent: %s\ndata: %s\n\n", id, kind, raw)
			flusher.Flush()
		}
		send(1, "route", map[string]any{"mode": "single", "options": map[string]any{"runner": "loop"}, "read_only": true})
		send(2, "plan", map[string]any{"revision": 1, "steps": []string{"读文件", "回答"}, "step_ids": []string{"s1", "s2"}})
		send(3, "step", map[string]any{"step_id": "s1", "step": 1, "outcome": "succeeded", "seconds": 0.4,
			"tools": []map[string]any{{"tool": "read_file", "success": true}}})
		send(4, "approval_required", map[string]any{"approval_id": "a1", "tool": "write_file",
			"args_summary": map[string]any{"path": "note.txt", "content": map[string]any{"chars": 5}},
			"args_preview": map[string]any{"path": "note.txt", "overwrite": false, "content": map[string]any{"text": "<b>hi</b>", "chars": 9}}})
		var decision string
		select {
		case decision = <-f.approved:
		case <-time.After(20 * time.Second):
			decision = "timeout"
		case <-r.Context().Done():
			return
		}
		send(5, "approval_resolved", map[string]any{"approval_id": "a1", "decision": decision})
		send(6, "step", map[string]any{"step_id": "s2", "step": 2, "outcome": "succeeded", "seconds": 0.2, "tools": []any{}})
		send(7, "completed", map[string]any{"task_id": "probe-task", "content": probeAnswer,
			"usage": map[string]any{"model_calls": 2, "total_tokens": 1234, "seconds": 1.5, "json_answer": true,
				"notices": []map[string]any{{"code": "json_answer", "text": probeJSONNotice}}},
			"changes": []map[string]any{{"path": "note.txt", "status": "added", "added": 1, "deleted": 0}}})
	})
}

func (f *fakeBackend) postedBodies() []string {
	if f == nil {
		return nil
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]string(nil), f.posted...)
}
