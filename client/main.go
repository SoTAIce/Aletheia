package main

// Aletheia desktop client (docs/desktop_client_plan.md): a Wails v3 window around the existing web API.
// Go starts the Python backend, forwards the page's /api/* requests with the access token, and passes
// run events to the page over the Wails event bus. The backend itself is unchanged.

import (
	"context"
	"embed"
	"io"
	"io/fs"
	"log"
	"os"
	"path/filepath"
	"strings"

	"github.com/wailsapp/wails/v3/pkg/application"
)

//go:embed all:frontend/dist
var assets embed.FS

type backendRunner interface {
	Endpoint
	Start(ctx context.Context) error
	Stop()
}

func init() {
	application.RegisterEvent[RunEvent](EventRunEvent)
	application.RegisterEvent[RunEnd](EventRunEnd)
	application.RegisterEvent[BackendStatus](EventBackendStatus)
}

func main() {
	probe := newProbe()
	logFile := openBackendLog()
	defer logFile.Close()

	var backend backendRunner
	if fake := probe.backend(); fake != nil {
		backend = fake
	} else {
		backend = pythonBackend(logFile)
	}
	client := NewClientService()
	streams := NewRunStreams(backend, nil)
	native := NewNativeService(backend)

	dist, err := fs.Sub(assets, "frontend/dist")
	if err != nil {
		log.Fatal(err)
	}
	app := application.New(application.Options{
		Name:        "Aletheia",
		Description: "Aletheia desktop client",
		Services: []application.Service{
			application.NewService(client),
			application.NewService(streams),
			application.NewService(native),
			application.NewService(probe),
		},
		Assets: application.AssetOptions{
			Handler: NewHandler(application.AssetFileServerFS(dist), backend),
		},
		OnShutdown: func() {
			streams.stopAll()
			backend.Stop()
		},
	})
	streams.setEmitter(app.Event)
	client.setEmitter(app.Event)
	native.attach(app)
	probe.attach(app)

	app.Window.NewWithOptions(application.WebviewWindowOptions{
		Title:            "Aletheia",
		Width:            1200,
		Height:           800,
		MinWidth:         720,
		MinHeight:        480,
		BackgroundColour: application.NewRGB(250, 250, 249),
		URL:              "/",
	})

	go func() {
		client.set(BackendStatus{State: "starting"})
		if err := backend.Start(context.Background()); err != nil {
			client.set(BackendStatus{State: "failed", Message: err.Error()})
			return
		}
		client.set(BackendStatus{State: "ready"})
		if exits, ok := backend.(interface{ Exited() <-chan struct{} }); ok {
			<-exits.Exited()
			client.set(BackendStatus{State: "exited", Message: "后端已退出。"})
		}
	}()

	if err := app.Run(); err != nil {
		log.Fatal(err)
	}
}

func pythonBackend(logOut io.Writer) *Backend {
	repo := os.Getenv("ALETHEIA_REPO")
	if repo == "" {
		starts := []string{}
		if exe, err := os.Executable(); err == nil {
			starts = append(starts, filepath.Dir(exe))
		}
		if wd, err := os.Getwd(); err == nil {
			starts = append(starts, wd)
		}
		repo, _ = FindRepoRoot(starts...)
	}
	python := os.Getenv("ALETHEIA_PYTHON")
	if python == "" && repo != "" {
		python = DefaultPython(repo)
	}
	// M0 starts the backend read-only without the knowledge base; settings come in M2 (plan section 5).
	args := []string{"--no-knowledge"}
	if extra := strings.Fields(os.Getenv("ALETHEIA_BACKEND_ARGS")); len(extra) > 0 {
		args = extra
	}
	return NewBackend(BackendConfig{Python: python, RepoRoot: repo, Args: args, Log: logOut})
}

// openBackendLog opens logs/backend.log under the user's local app data (or ALETHEIA_CLIENT_LOG_DIR),
// moving a log over 5 MB to backend.log.1 first.
func openBackendLog() io.WriteCloser {
	dir := os.Getenv("ALETHEIA_CLIENT_LOG_DIR")
	if dir == "" {
		cache, err := os.UserCacheDir()
		if err != nil {
			return nopCloser{io.Discard}
		}
		dir = filepath.Join(cache, "Aletheia", "logs")
	}
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return nopCloser{io.Discard}
	}
	path := filepath.Join(dir, "backend.log")
	if info, err := os.Stat(path); err == nil && info.Size() > 5<<20 {
		_ = os.Rename(path, path+".1")
	}
	file, err := os.OpenFile(path, os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o600)
	if err != nil {
		return nopCloser{io.Discard}
	}
	return file
}

type nopCloser struct{ io.Writer }

func (nopCloser) Close() error { return nil }
