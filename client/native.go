package main

// NativeService is bound to the page: things a web page cannot do safely on its own
// (docs/desktop_client_plan.md section 5 item 6 and section 6).

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"strings"

	"github.com/wailsapp/wails/v3/pkg/application"
)

// Same limits as the backend's session ids and output refs.
var (
	sessionIDPattern = regexp.MustCompile(`^[A-Za-z0-9._:-]{1,128}$`)
	outputRefPattern = regexp.MustCompile(`^[A-Za-z0-9._:-]{1,200}$`)
)

type NativeService struct {
	app     *application.App
	backend Endpoint
	client  *http.Client
}

func NewNativeService(backend Endpoint) *NativeService {
	return &NativeService{backend: backend, client: &http.Client{}}
}

func (n *NativeService) attach(app *application.App) { n.app = app }

// PickDirectory opens the system's choose-a-folder window; it returns "" when nothing was chosen.
func (n *NativeService) PickDirectory(initial string) (string, error) {
	if n.app == nil {
		return "", errors.New("not ready")
	}
	dialog := n.app.Dialog.OpenFile().
		CanChooseDirectories(true).
		CanChooseFiles(false).
		CanCreateDirectories(true).
		SetTitle("选择工作目录")
	if initial != "" {
		if info, err := os.Stat(initial); err == nil && info.IsDir() {
			dialog = dialog.SetDirectory(initial)
		}
	}
	path, err := dialog.PromptForSingleSelection()
	if err != nil {
		return "", errors.New("dialog failed")
	}
	return path, nil
}

// SafeLink returns the link when it may be opened outside the client: http or https only, with a host.
func SafeLink(raw string) (string, bool) {
	link, err := url.Parse(strings.TrimSpace(raw))
	if err != nil || (link.Scheme != "http" && link.Scheme != "https") || link.Host == "" || link.User != nil {
		return "", false
	}
	return link.String(), true
}

// OpenLink opens an http or https link in the system browser; anything else is refused.
func (n *NativeService) OpenLink(raw string) error {
	link, ok := SafeLink(raw)
	if !ok {
		return errors.New("only http and https links are opened")
	}
	if n.app == nil {
		return errors.New("not ready")
	}
	return n.app.Browser.OpenURL(link)
}

// SaveOutput asks where to save one analysis output of a session and writes it there. It returns the
// saved path, or "" when the user cancelled.
func (n *NativeService) SaveOutput(sessionID, ref, name string) (string, error) {
	if !validID(sessionIDPattern, sessionID) || !validID(outputRefPattern, ref) {
		return "", errors.New("invalid output")
	}
	if n.app == nil {
		return "", errors.New("not ready")
	}
	target, err := n.app.Dialog.SaveFile().
		SetFilename(SafeFileName(name)).
		CanCreateDirectories(true).
		PromptForSingleSelection()
	if err != nil {
		return "", errors.New("dialog failed")
	}
	if target == "" {
		return "", nil
	}
	if err := n.download(context.Background(), sessionID, ref, target); err != nil {
		return "", err
	}
	return target, nil
}

func (n *NativeService) download(ctx context.Context, sessionID, ref, target string) error {
	base, token, ok := n.backend.Endpoint()
	if !ok {
		return errors.New("backend not ready")
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet,
		base.JoinPath("/api/sessions", sessionID, "outputs", ref).String(), nil)
	if err != nil {
		return errors.New("bad request")
	}
	req.Header.Set("Authorization", "Bearer "+token)
	resp, err := n.client.Do(req)
	if err != nil {
		return errors.New("connection failed")
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return fmt.Errorf("status %d", resp.StatusCode)
	}
	// Written next to the target first, so a failed download leaves no half file under the chosen name.
	temp, err := os.CreateTemp(filepath.Dir(target), ".aletheia-download-*")
	if err != nil {
		return errors.New("cannot write there")
	}
	_, copyErr := io.Copy(temp, resp.Body)
	closeErr := temp.Close()
	if copyErr != nil || closeErr != nil {
		_ = os.Remove(temp.Name())
		return errors.New("download failed")
	}
	if err := os.Rename(temp.Name(), target); err != nil {
		_ = os.Remove(temp.Name())
		return errors.New("cannot write there")
	}
	return nil
}

// SafeFileName keeps the base name only and replaces characters Windows does not allow.
func SafeFileName(name string) string {
	name = filepath.Base(strings.ReplaceAll(name, "\\", "/"))
	name = strings.Map(func(r rune) rune {
		if r < 32 || strings.ContainsRune(`<>:"/\|?*`, r) {
			return '_'
		}
		return r
	}, name)
	name = strings.Trim(name, ". ")
	if name == "" {
		return "output"
	}
	return name
}
