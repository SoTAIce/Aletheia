package main

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"
)

// ------------------------------------------------------------------ fakes

type fixedEndpoint struct {
	base  *url.URL
	token string
	ready bool
}

func (f fixedEndpoint) Endpoint() (*url.URL, string, bool) {
	if !f.ready {
		return nil, "", false
	}
	base := *f.base
	return &base, f.token, true
}

func endpointFor(t *testing.T, server *httptest.Server, token string) fixedEndpoint {
	t.Helper()
	base, err := url.Parse(server.URL)
	if err != nil {
		t.Fatal(err)
	}
	return fixedEndpoint{base: base, token: token, ready: true}
}

type emitted struct {
	name string
	data any
	at   time.Time
}

type recorder struct {
	mu     sync.Mutex
	events []emitted
	notify chan struct{}
}

func newRecorder() *recorder { return &recorder{notify: make(chan struct{}, 100)} }

func (r *recorder) Emit(name string, data ...any) bool {
	r.mu.Lock()
	var value any
	if len(data) > 0 {
		value = data[0]
	}
	r.events = append(r.events, emitted{name, value, time.Now()})
	r.mu.Unlock()
	r.notify <- struct{}{}
	return false
}

func (r *recorder) all() []emitted {
	r.mu.Lock()
	defer r.mu.Unlock()
	return append([]emitted(nil), r.events...)
}

func (r *recorder) waitFor(t *testing.T, name string, count int) []emitted {
	t.Helper()
	deadline := time.After(5 * time.Second)
	for {
		matched := []emitted{}
		for _, e := range r.all() {
			if e.name == name {
				matched = append(matched, e)
			}
		}
		if len(matched) >= count {
			return matched
		}
		select {
		case <-r.notify:
		case <-deadline:
			t.Fatalf("waited for %d %s events, got %d", count, name, len(matched))
		}
	}
}

// ------------------------------------------------------------------ backend

func TestBackendEnvReplacesOnlyTheClientsSettings(t *testing.T) {
	parent := []string{"PATH=x", "web_access_token=old", "WEB_PORT=1", "WEB_ALLOW_NO_TOKEN=true", "WEB_HOST=0.0.0.0", "OTHER=y"}
	env := BackendEnv(parent, 4321, "tok")
	joined := strings.Join(env, "\n")
	for _, gone := range []string{"web_access_token=old", "WEB_PORT=1", "WEB_ALLOW_NO_TOKEN", "WEB_HOST=0.0.0.0"} {
		if strings.Contains(joined, gone) {
			t.Fatalf("%s should be removed: %v", gone, env)
		}
	}
	for _, kept := range []string{"PATH=x", "OTHER=y", "WEB_HOST=127.0.0.1", "WEB_PORT=4321", "WEB_ACCESS_TOKEN=tok", "PYTHONIOENCODING=utf-8"} {
		if !strings.Contains(joined, kept) {
			t.Fatalf("%s missing: %v", kept, env)
		}
	}
}

func TestTokensAreRandomAndLong(t *testing.T) {
	a, _ := NewToken()
	b, _ := NewToken()
	if len(a) != 64 || a == b {
		t.Fatalf("bad tokens %q %q", a, b)
	}
}

func TestFindRepoRootWalksUp(t *testing.T) {
	root := t.TempDir()
	if err := os.MkdirAll(filepath.Join(root, "app", "api"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(root, "app", "api", "__main__.py"), nil, 0o600); err != nil {
		t.Fatal(err)
	}
	deep := filepath.Join(root, "client", "bin")
	if err := os.MkdirAll(deep, 0o700); err != nil {
		t.Fatal(err)
	}
	found, err := FindRepoRoot(t.TempDir(), deep)
	if err != nil || found != root {
		t.Fatalf("found %q, %v", found, err)
	}
	if _, err := FindRepoRoot(t.TempDir()); err == nil {
		t.Fatal("expected not found")
	}
}

// The test binary stands in for python: run as a helper it serves /api/health with the token from
// its environment, and starts a child that should die with it.
func TestMain(m *testing.M) {
	switch os.Getenv("CLIENT_TEST_HELPER") {
	case "server":
		fakePythonServer()
		return
	case "sleeper":
		time.Sleep(time.Minute)
		return
	case "exit":
		os.Exit(3)
	}
	os.Exit(m.Run())
}

func fakePythonServer() {
	token := os.Getenv("WEB_ACCESS_TOKEN")
	child := exec.Command(os.Args[0])
	child.Env = append(os.Environ(), "CLIENT_TEST_HELPER=sleeper")
	_ = child.Start()
	if pidFile := os.Getenv("CLIENT_TEST_CHILD_PID"); pidFile != "" && child.Process != nil {
		_ = os.WriteFile(pidFile, []byte(strconv.Itoa(child.Process.Pid)), 0o600)
	}
	http.HandleFunc("/api/health", func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer "+token {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		_, _ = w.Write([]byte(`{"status":"ok"}`))
	})
	_ = http.ListenAndServe(os.Getenv("WEB_HOST")+":"+os.Getenv("WEB_PORT"), nil)
}

func helperBackend(t *testing.T, mode string) *Backend {
	t.Helper()
	t.Setenv("CLIENT_TEST_HELPER", mode)
	return NewBackend(BackendConfig{Python: os.Args[0], RepoRoot: t.TempDir(), HealthTimeout: 10 * time.Second})
}

func processAlive(pid int) bool {
	out, _ := exec.Command("tasklist", "/FI", fmt.Sprintf("PID eq %d", pid), "/NH").Output()
	return strings.Contains(string(out), strconv.Itoa(pid))
}

func TestBackendStartsWaitsForHealthAndStopsItsChildren(t *testing.T) {
	pidFile := filepath.Join(t.TempDir(), "child.pid")
	t.Setenv("CLIENT_TEST_CHILD_PID", pidFile)
	backend := helperBackend(t, "server")
	if _, _, ok := backend.Endpoint(); ok {
		t.Fatal("ready before start")
	}
	if err := backend.Start(context.Background()); err != nil {
		t.Fatal(err)
	}
	base, token, ok := backend.Endpoint()
	if !ok || base.Hostname() != "127.0.0.1" || len(token) != 64 {
		t.Fatalf("endpoint %v %q %v", base, token, ok)
	}
	raw, err := os.ReadFile(pidFile)
	if err != nil {
		t.Fatal(err)
	}
	child, _ := strconv.Atoi(string(raw))
	if !processAlive(child) {
		t.Fatal("child not running")
	}
	backend.Stop()
	if _, _, ok := backend.Endpoint(); ok {
		t.Fatal("still ready after stop")
	}
	select {
	case <-backend.Exited():
	case <-time.After(5 * time.Second):
		t.Fatal("backend did not exit")
	}
	deadline := time.Now().Add(5 * time.Second)
	for processAlive(child) {
		if time.Now().After(deadline) {
			t.Fatal("the backend's child survived Stop")
		}
		time.Sleep(100 * time.Millisecond)
	}
}

func TestBackendThatExitsEarlyFailsFast(t *testing.T) {
	backend := helperBackend(t, "exit")
	started := time.Now()
	err := backend.Start(context.Background())
	if err == nil || !strings.Contains(err.Error(), "exited") {
		t.Fatalf("got %v", err)
	}
	if time.Since(started) > 5*time.Second {
		t.Fatal("did not fail fast")
	}
}

func TestMissingInterpreterFails(t *testing.T) {
	backend := NewBackend(BackendConfig{Python: filepath.Join(t.TempDir(), "none.exe"), RepoRoot: t.TempDir()})
	if err := backend.Start(context.Background()); err == nil {
		t.Fatal("expected an error")
	}
}

// ------------------------------------------------------------------ proxy

func TestProxyAddsTheTokenAndDropsWhatThePageSent(t *testing.T) {
	var seen *http.Request
	var body string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		seen = r
		raw, _ := io.ReadAll(r.Body)
		body = string(raw)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusCreated)
		_, _ = w.Write([]byte(`{"ok":true}`))
	}))
	defer server.Close()
	handler := NewHandler(http.NotFoundHandler(), endpointFor(t, server, "secret"))
	req := httptest.NewRequest(http.MethodPost, "http://wails.localhost/api/sessions/s1/messages?x=1", strings.NewReader(`{"text":"你好"}`))
	req.Header.Set("Authorization", "Bearer page")
	req.Header.Set("Cookie", "a=b")
	req.Header.Set("Origin", "http://wails.localhost")
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, req)
	if rec.Code != http.StatusCreated || rec.Body.String() != `{"ok":true}` {
		t.Fatalf("got %d %s", rec.Code, rec.Body.String())
	}
	if seen.Header.Get("Authorization") != "Bearer secret" || seen.Header.Get("Cookie") != "" || seen.Header.Get("Origin") != "" {
		t.Fatalf("headers %v", seen.Header)
	}
	if seen.URL.Path != "/api/sessions/s1/messages" || seen.URL.RawQuery != "x=1" || body != `{"text":"你好"}` {
		t.Fatalf("forwarded %s %s %s", seen.URL.Path, seen.URL.RawQuery, body)
	}
}

func TestProxyLeavesOtherPathsToTheAssets(t *testing.T) {
	assets := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { _, _ = w.Write([]byte("asset " + r.URL.Path)) })
	handler := NewHandler(assets, fixedEndpoint{})
	for _, path := range []string{"/", "/assets/a.js", "/apiary", "/static/app.js"} {
		rec := httptest.NewRecorder()
		handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "http://wails.localhost"+path, nil))
		if rec.Body.String() != "asset "+path {
			t.Fatalf("%s: %s", path, rec.Body.String())
		}
	}
}

func TestProxyRefusesEventStreamsAndAnswersBeforeReady(t *testing.T) {
	handler := NewHandler(http.NotFoundHandler(), fixedEndpoint{})
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "http://wails.localhost/api/sessions", nil))
	if rec.Code != http.StatusServiceUnavailable || !strings.Contains(rec.Body.String(), `"code":"backend_not_ready"`) {
		t.Fatalf("not ready: %d %s", rec.Code, rec.Body.String())
	}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { t.Error("must not be forwarded") }))
	defer server.Close()
	handler = NewHandler(http.NotFoundHandler(), endpointFor(t, server, "secret"))
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "http://wails.localhost/api/runs/r1/events", nil))
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("events: %d", rec.Code)
	}
}

func TestProxyReportsAnUnreachableBackend(t *testing.T) {
	server := httptest.NewServer(http.NotFoundHandler())
	endpoint := endpointFor(t, server, "secret")
	server.Close()
	rec := httptest.NewRecorder()
	NewHandler(http.NotFoundHandler(), endpoint).ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "http://wails.localhost/api/health", nil))
	if rec.Code != http.StatusBadGateway || strings.Contains(rec.Body.String(), "127.0.0.1") {
		t.Fatalf("got %d %s", rec.Code, rec.Body.String())
	}
}

// ------------------------------------------------------------------ event streams

func TestParseSSE(t *testing.T) {
	stream := ": comment\r\nid: 1\r\nevent: step\r\ndata: {\"a\":1}\r\n\r\n" +
		"id: 2\nevent: completed\ndata: line1\ndata: line2\nretry: 5\n\n" +
		"event: empty\n\n" + "id: 3\ndata: tail"
	var got []RunEvent
	if err := ParseSSE(strings.NewReader(stream), func(e RunEvent) { got = append(got, e) }); err != nil {
		t.Fatal(err)
	}
	if len(got) != 2 || got[0].ID != 1 || got[0].Type != "step" || got[0].Data != `{"a":1}` ||
		got[1].ID != 2 || got[1].Data != "line1\nline2" {
		t.Fatalf("%+v", got)
	}
}

func sseServer(t *testing.T, gap time.Duration) (*httptest.Server, *[]string) {
	t.Helper()
	var mu sync.Mutex
	lastIDs := []string{}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer secret" || r.URL.Path != "/api/runs/r1/events" {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		mu.Lock()
		lastIDs = append(lastIDs, r.Header.Get("Last-Event-ID"))
		mu.Unlock()
		after, _ := strconv.Atoi(r.Header.Get("Last-Event-ID"))
		flusher := w.(http.Flusher)
		for id := after + 1; id <= 3; id++ {
			fmt.Fprintf(w, "id: %d\nevent: step\ndata: {\"n\":%d}\n\n", id, id)
			flusher.Flush()
			select {
			case <-time.After(gap):
			case <-r.Context().Done():
				return
			}
		}
	}))
	return server, &lastIDs
}

func TestFollowEmitsEachEventAsItArrivesThenTheEnd(t *testing.T) {
	server, _ := sseServer(t, 150*time.Millisecond)
	defer server.Close()
	rec := newRecorder()
	streams := NewRunStreams(endpointFor(t, server, "secret"), rec)
	if err := streams.Follow("r1", 0); err != nil {
		t.Fatal(err)
	}
	events := rec.waitFor(t, EventRunEvent, 3)
	if gap := events[2].at.Sub(events[0].at); gap < 200*time.Millisecond {
		t.Fatalf("events were not passed on one by one: %v", gap)
	}
	for i, e := range events {
		event := e.data.(RunEvent)
		if event.RunID != "r1" || event.ID != i+1 || event.Data != fmt.Sprintf(`{"n":%d}`, i+1) {
			t.Fatalf("%+v", event)
		}
	}
	end := rec.waitFor(t, EventRunEnd, 1)[0].data.(RunEnd)
	if end.RunID != "r1" || end.Error != "" {
		t.Fatalf("%+v", end)
	}
}

func TestFollowResumesAfterTheLastEventID(t *testing.T) {
	server, lastIDs := sseServer(t, time.Millisecond)
	defer server.Close()
	rec := newRecorder()
	streams := NewRunStreams(endpointFor(t, server, "secret"), rec)
	if err := streams.Follow("r1", 2); err != nil {
		t.Fatal(err)
	}
	rec.waitFor(t, EventRunEnd, 1)
	events := rec.waitFor(t, EventRunEvent, 1)
	if len(events) != 1 || events[0].data.(RunEvent).ID != 3 || (*lastIDs)[0] != "2" {
		t.Fatalf("%+v %v", events, *lastIDs)
	}
}

func TestStopEndsTheStreamWithoutAnEndEvent(t *testing.T) {
	server, _ := sseServer(t, time.Second)
	defer server.Close()
	rec := newRecorder()
	streams := NewRunStreams(endpointFor(t, server, "secret"), rec)
	_ = streams.Follow("r1", 0)
	rec.waitFor(t, EventRunEvent, 1)
	streams.Stop("r1")
	time.Sleep(300 * time.Millisecond)
	for _, e := range rec.all() {
		if e.name == EventRunEnd {
			t.Fatal("end event after Stop")
		}
	}
	if len(rec.all()) != 1 {
		t.Fatalf("events after stop: %d", len(rec.all()))
	}
}

func TestFollowReportsAFailedStreamByReasonOnly(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusNotFound)
		_, _ = w.Write([]byte(`{"detail":"secret detail"}`))
	}))
	defer server.Close()
	rec := newRecorder()
	_ = NewRunStreams(endpointFor(t, server, "secret"), rec).Follow("r1", 0)
	end := rec.waitFor(t, EventRunEnd, 1)[0].data.(RunEnd)
	if end.Error != "status 404" {
		t.Fatalf("%+v", end)
	}
}

func TestFollowRejectsBadRunIDsAndAnUnreadyBackend(t *testing.T) {
	server, _ := sseServer(t, time.Millisecond)
	defer server.Close()
	streams := NewRunStreams(endpointFor(t, server, "secret"), newRecorder())
	for _, id := range []string{"", "..", ".", "../sessions", "a/b", "a b", "a?b", strings.Repeat("x", 129)} {
		if err := streams.Follow(id, 0); err == nil {
			t.Fatalf("accepted %q", id)
		}
	}
	if err := NewRunStreams(fixedEndpoint{}, newRecorder()).Follow("r1", 0); err == nil {
		t.Fatal("accepted before ready")
	}
}

// ------------------------------------------------------------------ live (opt-in)

// ALETHEIA_CLIENT_LIVE=1 starts the real backend from this repository (no model is called: only
// /api/health and /api/sessions) and checks that Stop leaves nothing behind.
func TestLivePythonBackend(t *testing.T) {
	if os.Getenv("ALETHEIA_CLIENT_LIVE") != "1" {
		t.Skip("set ALETHEIA_CLIENT_LIVE=1 to start the real backend")
	}
	repo, err := FindRepoRoot(".")
	if err != nil {
		t.Fatal(err)
	}
	backend := NewBackend(BackendConfig{Python: DefaultPython(repo), RepoRoot: repo, Args: []string{"--no-knowledge"}})
	if err := backend.Start(context.Background()); err != nil {
		t.Fatal(err)
	}
	defer backend.Stop()
	base, token, _ := backend.Endpoint()
	handler := NewHandler(http.NotFoundHandler(), backend)
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "http://wails.localhost/api/sessions", nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("sessions through the proxy: %d", rec.Code)
	}
	resp, err := http.Get(base.JoinPath("/api/sessions").String())
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusUnauthorized || token == "" {
		t.Fatalf("without the token: %d", resp.StatusCode)
	}
	backend.Stop()
	select {
	case <-backend.Exited():
	case <-time.After(10 * time.Second):
		t.Fatal("backend still running")
	}
}

// ------------------------------------------------------------------ native

func TestSafeLinkAllowsOnlyHTTPAndHTTPS(t *testing.T) {
	for raw, want := range map[string]bool{
		"https://example.org/a?b=1": true, "http://127.0.0.1:8000/": true,
		"javascript:alert(1)": false, "file:///C:/Windows": false, "data:text/html,x": false,
		"https://user:pw@example.org/": false, "//example.org": false, "": false, "ms-settings:": false,
	} {
		if _, ok := SafeLink(raw); ok != want {
			t.Fatalf("%q: got %v", raw, ok)
		}
	}
}

func TestSafeFileName(t *testing.T) {
	for raw, want := range map[string]string{
		"chart.png": "chart.png", `..\..\evil.exe`: "evil.exe", "a/b/c.csv": "c.csv",
		`we:ird*na?me.txt`: "we_ird_na_me.txt", "...": "output", "": "output",
	} {
		if got := SafeFileName(raw); got != want {
			t.Fatalf("%q: got %q", raw, got)
		}
	}
}

func TestDownloadWritesTheOutputWithTheToken(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer secret" || r.URL.Path != "/api/sessions/s1/outputs/o.1" {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		_, _ = w.Write([]byte("a,b\n1,2\n"))
	}))
	defer server.Close()
	native := NewNativeService(endpointFor(t, server, "secret"))
	dir := t.TempDir()
	target := filepath.Join(dir, "out.csv")
	if err := native.download(context.Background(), "s1", "o.1", target); err != nil {
		t.Fatal(err)
	}
	data, _ := os.ReadFile(target)
	if string(data) != "a,b\n1,2\n" {
		t.Fatalf("got %q", data)
	}
	if err := native.download(context.Background(), "s1", "missing", filepath.Join(dir, "x.csv")); err == nil {
		t.Fatal("expected an error")
	}
	entries, _ := os.ReadDir(dir)
	if len(entries) != 1 {
		t.Fatalf("a failed download left files: %v", entries)
	}
}

func TestSaveOutputRefusesBadIDs(t *testing.T) {
	native := NewNativeService(fixedEndpoint{})
	for _, ids := range [][2]string{{"..", "o"}, {"s1", ".."}, {"s/1", "o"}, {"s1", "a/b"}} {
		if _, err := native.SaveOutput(ids[0], ids[1], "x"); err == nil || err.Error() != "invalid output" {
			t.Fatalf("%v: %v", ids, err)
		}
	}
}
