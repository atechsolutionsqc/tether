"""
webhook_service.py — Outbound webhook delivery for Tether.

Each tenant can configure a webhook URL + secret. When significant events occur
(asset created/updated/deleted, request status change, warranty alert), this
module POSTs a signed JSON payload to that URL, in the background.

Signature: X-Tether-Signature header = "sha256=<hmac_hex>" where the HMAC is
computed over the raw JSON body using the tenant's webhook_secret.

Delivery is best-effort with up to 3 attempts (exponential back-off).

The address is typed in by a client, so by default only public https addresses are
allowed: otherwise a client could make this server call machines on its own network.
WEBHOOK_ALLOW_PRIVATE=true also allows http and private addresses, for an
installation where the receiver is on the same network. Redirects are never followed.
"""
import hashlib
import hmac
import http.client
import ipaddress
import json
import logging
import os
import socket
import ssl
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

_MAX_RETRIES = 3
_TIMEOUT     = 10  # seconds per attempt
_pool        = ThreadPoolExecutor(max_workers=4, thread_name_prefix="webhook")


def _allow_private() -> bool:
    return os.environ.get("WEBHOOK_ALLOW_PRIVATE", "false").lower() == "true"


def check_url(url: str):
    """Raises ValueError when this address may not be used. Does not look up the name."""
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        raise ValueError("The webhook address is not valid")
    allowed = ("https", "http") if _allow_private() else ("https",)
    if parts.scheme not in allowed or not host:
        raise ValueError("The webhook address must start with https://")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and not _public(ip):
        raise ValueError("The webhook address may not be on a private network")
    return parts, host, port or (443 if parts.scheme == "https" else 80)


def _public(ip) -> bool:
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return _allow_private() or (ip.is_global and not ip.is_multicast)


def _post(url: str, body: bytes, headers: dict) -> int:
    parts, host, port = check_url(url)
    addresses = [info[4][0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]
    if not addresses or not all(_public(ipaddress.ip_address(a.split("%")[0])) for a in addresses):
        raise ValueError("webhook host is on a private network")
    # Connect to the address that was just checked, so the name cannot change in between.
    sock = socket.create_connection((addresses[0], port), timeout=_TIMEOUT)
    try:
        if parts.scheme == "https":
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host)
        conn = http.client.HTTPConnection(host, port, timeout=_TIMEOUT)
        conn.sock = sock
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        conn.request("POST", path, body=body, headers={**headers, "Host": parts.netloc.rpartition("@")[2],
                                                       "Connection": "close"})
        return conn.getresponse().status
    finally:
        sock.close()


def _deliver(url: str, event: str, body: bytes, headers: dict) -> bool:
    host = urlsplit(url).hostname        # the full address can contain a key: keep it out of the log
    for attempt in range(1, _MAX_RETRIES + 1):
        try:
            status = _post(url, body, headers)
            if 200 <= status < 300:
                log.info("Webhook %s → %s: %s", event, host, status)
                return True
            log.warning("Webhook %s → %s attempt %d: HTTP %s", event, host, attempt, status)
        except Exception as exc:
            log.warning("Webhook %s → %s attempt %d failed: %s", event, host, attempt, exc)
        if attempt < _MAX_RETRIES:
            time.sleep(2 ** attempt)
    log.error("Webhook %s → %s failed after %d attempts", event, host, _MAX_RETRIES)
    return False


def fire(tenant, event: str, payload: dict):
    """
    Queue a webhook if this tenant has one. Returns at once: None when there is nothing
    to send, else a Future with the result (True = delivered).
    """
    if not tenant or not tenant.webhook_url:
        return None

    # Read everything from the database object now; the background thread may not touch it.
    body = json.dumps({
        "event":      event,
        "tenant":     tenant.slug,
        "timestamp":  datetime.utcnow().isoformat() + "Z",
        "data":       payload,
    }, default=str).encode()
    headers = {"Content-Type": "application/json", "User-Agent": "Tether"}
    if tenant.webhook_secret:
        sig = hmac.new(tenant.webhook_secret.encode(), body, digestmod=hashlib.sha256).hexdigest()
        headers["X-Tether-Signature"] = f"sha256={sig}"
    return _pool.submit(_deliver, tenant.webhook_url, event, body, headers)
