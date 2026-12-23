"""HTTP clients for model calls that share one set of certificates (D-142)."""

import asyncio
import ssl
import threading

import httpx
from openai import DefaultAsyncHttpxClient

_lock = threading.Lock()
_context: ssl.SSLContext | None = None


def shared_ssl_context() -> ssl.SSLContext:
    """httpx's default certificates, read once per process. Reading takes most of a second."""
    global _context
    with _lock:
        if _context is None:
            _context = httpx.create_ssl_context()
        return _context


async def model_http_client() -> httpx.AsyncClient:
    """The OpenAI client's own defaults, without reading the certificates for every client.

    A client otherwise reads them once for direct connections and once per system proxy, on the
    event loop: every task stopped the whole backend for about two seconds. The caller owns the
    client; only the certificates are shared.
    """
    context = _context if _context is not None else await asyncio.to_thread(shared_ssl_context)
    return DefaultAsyncHttpxClient(verify=context)
