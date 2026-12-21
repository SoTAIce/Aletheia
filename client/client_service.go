package main

// ClientService is bound to the page: the backend's state, also pushed as the backend:status event.

import "sync"

const EventBackendStatus = "backend:status"

// BackendStatus.State is starting, ready, failed or exited; Message is a short reason, never a secret.
type BackendStatus struct {
	State   string `json:"state"`
	Message string `json:"message"`
}

type ClientService struct {
	mu      sync.Mutex
	status  BackendStatus
	emitter Emitter
}

func NewClientService() *ClientService {
	return &ClientService{status: BackendStatus{State: "starting"}}
}

func (c *ClientService) setEmitter(emitter Emitter) {
	c.mu.Lock()
	c.emitter = emitter
	c.mu.Unlock()
}

// Status is the backend's current state.
func (c *ClientService) Status() BackendStatus {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.status
}

func (c *ClientService) set(status BackendStatus) {
	c.mu.Lock()
	c.status = status
	emitter := c.emitter
	c.mu.Unlock()
	if emitter != nil {
		emitter.Emit(EventBackendStatus, status)
	}
}
