package main

// The asset handler: the page's own files, and /api/* requests forwarded to the backend with the
// access token added (docs/desktop_client_plan.md section 4). The page never sees the token.
//
// On Windows the WebView2 asset server collects a whole response before handing it to the page, so a
// streamed response would never arrive. Run event streams therefore go through RunStreams (stream.go)
// and the Wails event bus; this handler refuses them.

import (
	"net/http"
	"net/http/httputil"
	"net/url"
	"strings"
)

// Endpoint gives the backend's address and token once it is ready.
type Endpoint interface {
	Endpoint() (*url.URL, string, bool)
}

func NewHandler(assets http.Handler, backend Endpoint) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api" && !strings.HasPrefix(r.URL.Path, "/api/") {
			assets.ServeHTTP(w, r)
			return
		}
		if strings.HasSuffix(r.URL.Path, "/events") {
			writeJSONError(w, http.StatusBadRequest, "use_event_bus", "事件流不经这里转发，请用客户端的事件通道。")
			return
		}
		base, token, ok := backend.Endpoint()
		if !ok {
			writeJSONError(w, http.StatusServiceUnavailable, "backend_not_ready", "后端还没有就绪。")
			return
		}
		proxy := &httputil.ReverseProxy{
			Rewrite: func(pr *httputil.ProxyRequest) {
				pr.SetURL(base)
				pr.Out.Host = base.Host
				// Only the client's own token reaches the backend; nothing the page set is passed on.
				pr.Out.Header.Del("Cookie")
				pr.Out.Header.Del("Origin")
				pr.Out.Header.Del("Referer")
				pr.Out.Header.Set("Authorization", "Bearer "+token)
			},
			ErrorHandler: func(w http.ResponseWriter, r *http.Request, err error) {
				writeJSONError(w, http.StatusBadGateway, "backend_unreachable", "连不上后端。")
			},
		}
		proxy.ServeHTTP(w, r)
	})
}

// writeJSONError answers in the backend's own error shape: {"code": "...", "message": "..."}.
func writeJSONError(w http.ResponseWriter, code int, kind, message string) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(code)
	_, _ = w.Write([]byte(`{"code":` + jsonString(kind) + `,"message":` + jsonString(message) + `}`))
}
