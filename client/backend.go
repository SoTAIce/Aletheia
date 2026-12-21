package main

// Starts, watches and stops the Python web backend (python -m app.api) for this client
// (docs/desktop_client_plan.md section 4). The backend listens on 127.0.0.1 on a free port; a fresh
// random access token is passed in the environment and kept only in this process's memory.

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"
)

// Settings the client passes itself; the backend reads every other setting from the repository's .env.
var overriddenEnv = []string{"WEB_ACCESS_TOKEN", "WEB_ALLOW_NO_TOKEN", "WEB_HOST", "WEB_PORT"}

type BackendConfig struct {
	Python        string        // interpreter, normally <repo>/.venv/Scripts/python.exe
	RepoRoot      string        // working directory: the repository root
	Args          []string      // extra arguments for python -m app.api
	Log           io.Writer     // backend stdout and stderr; nil discards
	HealthTimeout time.Duration // how long to wait for /api/health
}

type Backend struct {
	cfg BackendConfig

	mu      sync.Mutex
	base    *url.URL
	token   string
	ready   bool
	cmd     *exec.Cmd
	group   processGroup
	exited  chan struct{}
	exitErr error
}

func NewBackend(cfg BackendConfig) *Backend {
	if cfg.HealthTimeout <= 0 {
		cfg.HealthTimeout = 90 * time.Second
	}
	if cfg.Log == nil {
		cfg.Log = io.Discard
	}
	return &Backend{cfg: cfg}
}

// NewToken returns 32 random bytes as hex.
func NewToken() (string, error) {
	buf := make([]byte, 32)
	if _, err := rand.Read(buf); err != nil {
		return "", err
	}
	return hex.EncodeToString(buf), nil
}

// FreePort asks the system for a free port on 127.0.0.1.
func FreePort() (int, error) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		return 0, err
	}
	defer listener.Close()
	return listener.Addr().(*net.TCPAddr).Port, nil
}

// BackendEnv is the parent's environment without the overridden settings, plus this run's values.
func BackendEnv(parent []string, port int, token string) []string {
	env := make([]string, 0, len(parent)+6)
	for _, entry := range parent {
		name, _, _ := strings.Cut(entry, "=")
		skip := false
		for _, key := range overriddenEnv {
			if strings.EqualFold(name, key) {
				skip = true
				break
			}
		}
		if !skip {
			env = append(env, entry)
		}
	}
	return append(env,
		"WEB_HOST=127.0.0.1",
		"WEB_PORT="+strconv.Itoa(port),
		"WEB_ACCESS_TOKEN="+token,
		"PYTHONIOENCODING=utf-8",
		"PYTHONUNBUFFERED=1",
	)
}

// Start launches the backend and waits until /api/health answers. On failure the process is stopped.
func (b *Backend) Start(ctx context.Context) error {
	b.mu.Lock()
	if b.cmd != nil {
		b.mu.Unlock()
		return errors.New("backend already started")
	}
	port, err := FreePort()
	if err != nil {
		b.mu.Unlock()
		return fmt.Errorf("free port: %w", err)
	}
	token, err := NewToken()
	if err != nil {
		b.mu.Unlock()
		return fmt.Errorf("token: %w", err)
	}
	args := append([]string{"-m", "app.api"}, b.cfg.Args...)
	cmd := exec.Command(b.cfg.Python, args...)
	cmd.Dir = b.cfg.RepoRoot
	cmd.Env = BackendEnv(os.Environ(), port, token)
	cmd.Stdout = b.cfg.Log
	cmd.Stderr = b.cfg.Log
	hideWindow(cmd)
	group, err := newProcessGroup()
	if err != nil {
		b.mu.Unlock()
		return fmt.Errorf("process group: %w", err)
	}
	if err := cmd.Start(); err != nil {
		group.Close()
		b.mu.Unlock()
		return fmt.Errorf("start: %w", err)
	}
	if err := group.Add(cmd.Process); err != nil {
		_ = cmd.Process.Kill()
		group.Close()
		b.mu.Unlock()
		return fmt.Errorf("process group: %w", err)
	}
	exited := make(chan struct{})
	b.cmd, b.group, b.exited, b.token = cmd, group, exited, token
	b.base = &url.URL{Scheme: "http", Host: "127.0.0.1:" + strconv.Itoa(port)}
	b.mu.Unlock()

	go func() {
		err := cmd.Wait()
		b.mu.Lock()
		b.exitErr, b.ready = err, false
		b.mu.Unlock()
		close(exited)
	}()

	if err := b.waitHealthy(ctx); err != nil {
		b.Stop()
		return err
	}
	b.mu.Lock()
	b.ready = true
	b.mu.Unlock()
	return nil
}

func (b *Backend) waitHealthy(ctx context.Context) error {
	ctx, cancel := context.WithTimeout(ctx, b.cfg.HealthTimeout)
	defer cancel()
	client := &http.Client{Timeout: 2 * time.Second}
	health := b.base.JoinPath("/api/health").String()
	for {
		req, _ := http.NewRequestWithContext(ctx, http.MethodGet, health, nil)
		req.Header.Set("Authorization", "Bearer "+b.token)
		if resp, err := client.Do(req); err == nil {
			_, _ = io.Copy(io.Discard, resp.Body)
			resp.Body.Close()
			if resp.StatusCode == http.StatusOK {
				return nil
			}
		}
		select {
		case <-b.exited:
			return errors.New("backend exited before it was ready")
		case <-ctx.Done():
			return errors.New("backend did not become ready in time")
		case <-time.After(200 * time.Millisecond):
		}
	}
}

// Endpoint is the backend's address and token once it is ready.
func (b *Backend) Endpoint() (*url.URL, string, bool) {
	b.mu.Lock()
	defer b.mu.Unlock()
	if !b.ready {
		return nil, "", false
	}
	base := *b.base
	return &base, b.token, true
}

// Exited is closed when the backend process ends (nil before Start).
func (b *Backend) Exited() <-chan struct{} {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.exited
}

// Stop ends the backend and every process it started (the MCP servers, the sandbox launcher).
func (b *Backend) Stop() {
	b.mu.Lock()
	cmd, group, exited := b.cmd, b.group, b.exited
	b.ready = false
	b.mu.Unlock()
	if cmd == nil {
		return
	}
	group.Terminate()
	select {
	case <-exited:
	case <-time.After(5 * time.Second):
		_ = cmd.Process.Kill()
		<-exited
	}
	group.Close()
}

// FindRepoRoot walks up from each start directory to the first one holding app/api/__main__.py.
func FindRepoRoot(starts ...string) (string, error) {
	for _, start := range starts {
		dir, err := filepath.Abs(start)
		if err != nil {
			continue
		}
		for {
			if info, err := os.Stat(filepath.Join(dir, "app", "api", "__main__.py")); err == nil && !info.IsDir() {
				return dir, nil
			}
			parent := filepath.Dir(dir)
			if parent == dir {
				break
			}
			dir = parent
		}
	}
	return "", errors.New("repository root not found")
}

// DefaultPython is the repository's virtual environment interpreter.
func DefaultPython(repo string) string {
	return filepath.Join(repo, ".venv", "Scripts", "python.exe")
}
