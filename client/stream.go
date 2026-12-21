package main

// Run event streams (GET /api/runs/{id}/events, server-sent events) read in Go and passed to the page
// one by one over the Wails event bus: the asset server on Windows cannot stream (proxy.go).

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"sync"
)

const (
	EventRunEvent = "run:event"
	EventRunEnd   = "run:end"
)

// RunEvent is one server-sent event; Data is the event's JSON text as the backend sent it.
type RunEvent struct {
	RunID string `json:"run_id"`
	ID    int    `json:"id"`
	Type  string `json:"type"`
	Data  string `json:"data"`
}

// RunEnd says a stream stopped: Error is empty when the backend closed it, otherwise a short reason.
type RunEnd struct {
	RunID string `json:"run_id"`
	Error string `json:"error"`
}

type Emitter interface {
	Emit(name string, data ...any) bool
}

// The backend's id rule (app/api/app.py _ID); an id made only of dots is refused because it would
// change the path.
var runIDPattern = regexp.MustCompile(`^[A-Za-z0-9._:-]{1,128}$`)

func validID(pattern *regexp.Regexp, id string) bool {
	return pattern.MatchString(id) && strings.Trim(id, ".") != ""
}

// RunStreams is bound to the page: Follow(runID, lastEventID) and Stop(runID).
type RunStreams struct {
	backend Endpoint
	emitter Emitter
	client  *http.Client

	mu     sync.Mutex
	active map[string]*follow
}

type follow struct{ cancel context.CancelFunc }

func NewRunStreams(backend Endpoint, emitter Emitter) *RunStreams {
	return &RunStreams{backend: backend, emitter: emitter, client: &http.Client{},
		active: map[string]*follow{}}
}

// setEmitter is used once the Wails application exists.
func (s *RunStreams) setEmitter(emitter Emitter) { s.emitter = emitter }

// Follow starts reading the run's events after lastEventID; it returns at once. Following a run that
// is already followed restarts it from lastEventID.
func (s *RunStreams) Follow(runID string, lastEventID int) error {
	if !validID(runIDPattern, runID) {
		return errors.New("invalid run id")
	}
	base, token, ok := s.backend.Endpoint()
	if !ok {
		return errors.New("backend not ready")
	}
	ctx, cancel := context.WithCancel(context.Background())
	mine := &follow{cancel: cancel}
	s.mu.Lock()
	if previous, found := s.active[runID]; found {
		previous.cancel()
	}
	s.active[runID] = mine
	s.mu.Unlock()

	go func() {
		err := s.read(ctx, base.JoinPath("/api/runs", runID, "events").String(), token, runID, lastEventID)
		s.mu.Lock()
		current := s.active[runID] == mine
		if current {
			delete(s.active, runID)
		}
		stopped := ctx.Err() != nil // read before cancel() below, which always sets it
		s.mu.Unlock()
		cancel()
		if !current || stopped {
			return // stopped or replaced: the page asked for it and needs no end event
		}
		end := RunEnd{RunID: runID}
		if err != nil {
			end.Error = err.Error()
		}
		s.emitter.Emit(EventRunEnd, end)
	}()
	return nil
}

// Stop ends following the run; no end event is sent.
func (s *RunStreams) Stop(runID string) {
	s.mu.Lock()
	current, found := s.active[runID]
	delete(s.active, runID)
	s.mu.Unlock()
	if found {
		current.cancel()
	}
}

// stopAll is called when the client shuts down.
func (s *RunStreams) stopAll() {
	s.mu.Lock()
	all := s.active
	s.active = map[string]*follow{}
	s.mu.Unlock()
	for _, current := range all {
		current.cancel()
	}
}

func (s *RunStreams) read(ctx context.Context, target, token, runID string, lastEventID int) error {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, target, nil)
	if err != nil {
		return errors.New("bad request")
	}
	req.Header.Set("Authorization", "Bearer "+token)
	req.Header.Set("Accept", "text/event-stream")
	if lastEventID > 0 {
		req.Header.Set("Last-Event-ID", strconv.Itoa(lastEventID))
	}
	resp, err := s.client.Do(req)
	if err != nil {
		return errors.New("connection failed")
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return fmt.Errorf("status %d", resp.StatusCode)
	}
	err = ParseSSE(resp.Body, func(event RunEvent) {
		event.RunID = runID
		s.emitter.Emit(EventRunEvent, event)
	})
	if err != nil && ctx.Err() == nil {
		return errors.New("connection lost")
	}
	return nil
}

// ParseSSE reads server-sent events until the stream ends, calling emit for each complete event that
// has data. Comment lines and unknown fields are ignored.
func ParseSSE(body io.Reader, emit func(RunEvent)) error {
	reader := bufio.NewReader(body)
	var event RunEvent
	var data []string
	for {
		line, err := reader.ReadString('\n')
		if line != "" || err == nil {
			line = strings.TrimRight(line, "\r\n")
			switch {
			case line == "":
				if len(data) > 0 {
					event.Data = strings.Join(data, "\n")
					emit(event)
				}
				event, data = RunEvent{}, nil
			case strings.HasPrefix(line, ":"):
			default:
				field, value, _ := strings.Cut(line, ":")
				value = strings.TrimPrefix(value, " ")
				switch field {
				case "id":
					if id, convErr := strconv.Atoi(value); convErr == nil {
						event.ID = id
					}
				case "event":
					event.Type = value
				case "data":
					data = append(data, value)
				}
			}
		}
		if err != nil {
			if errors.Is(err, io.EOF) {
				return nil
			}
			return err
		}
	}
}

func jsonString(s string) string {
	out, _ := json.Marshal(s)
	return string(out)
}
