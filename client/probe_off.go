//go:build !probe

package main

// Probe is the M0 self-test (probe_on.go, built with -tags probe). In a normal build it does nothing;
// the methods exist so the page's bindings are the same in both builds.

import "github.com/wailsapp/wails/v3/pkg/application"

type Probe struct{}

func newProbe() *Probe { return &Probe{} }

// Enabled is false outside the probe build.
func (p *Probe) Enabled() bool { return false }

// Live is false outside the probe build.
func (p *Probe) Live() bool { return false }

// Directory is empty outside the probe build.
func (p *Probe) Directory() string { return "" }

// Message is empty outside the probe build.
func (p *Probe) Message() string { return "" }

// Report is ignored outside the probe build.
func (p *Probe) Report(result string) {}

func (p *Probe) attach(app *application.App) {}

func (p *Probe) backend() backendRunner { return nil }
