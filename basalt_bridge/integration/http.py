"""Bounded direct HTTP requests to the configured Basalt origin."""

import base64
import http.client
import ipaddress
import json
import queue
import re
import socket
import ssl
import threading
import time
from dataclasses import dataclass, field
from enum import Enum

from ..config import parse_base_url, strict_json, validate_token
from ..types import BasaltError, ErrorCode
from ..messages import Message, validate_history, with_images

_DNS_SLOTS = threading.BoundedSemaphore(4)
MAX_VISION_BODY = 64 * 1024 * 1024
_PNG_URL = "data:image/png;base64,"


class ReadRoute(str, Enum):
    HEALTH = "/health"
    STATUS = "/v1/status"
    MODELS = "/v1/models"
    OPENAPI = "/openapi.json"
    PROPS = "/props"
    METRICS = "/metrics"


class PostRoute(str, Enum):
    CHAT = "/v1/chat/completions"
    LOAD = "/v1/load"
    UNLOAD = "/v1/unload"
    SLEEP = "/sleep"
    WAKE = "/wake"


@dataclass(frozen=True)
class HTTPPolicy:
    connect_timeout: float = 2.0
    read_timeout: float = 2.0
    request_timeout: float = 4.0
    max_body: int = 2 * 1024 * 1024


def _json_body(payload):
    try:
        return json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    except (ValueError, TypeError, RecursionError):
        raise BasaltError(ErrorCode.CONFIG, "Basalt request is not valid JSON.") from None


@dataclass(frozen=True)
class ChatBody:
    body: bytes = field(repr=False)
    model: str | None
    vision: bool
    seed: int | None
    image_count: int


def _chat_messages(payload):
    messages = payload["messages"]
    if type(messages) is tuple:
        return messages
    if any(not isinstance(message["content"], str) for message in messages):
        raise BasaltError(ErrorCode.CONFIG, "Basalt image parts must come from IMAGE inputs.")
    return tuple(Message(message["role"], message["content"]) for message in messages)


def _chat_payload(payload, images):
    history = validate_history(with_images(_chat_messages(payload), images), for_chat=True)
    if not history or history[-1].role != "user":
        raise BasaltError(ErrorCode.CONFIG, "Basalt Chat requires a final user message.")
    messages = []
    attachments = []
    for turn in history:
        content = turn.text
        if turn.images:
            content = []
            for image in turn.images:
                url = {"url": _PNG_URL}
                content.append({"type": "image_url", "image_url": url})
                attachments.append((url, image.png))
            if turn.text:
                content.append({"type": "text", "text": turn.text})
        messages.append({"role": turn.role, "content": content})
    payload = payload | {"messages": messages}
    if attachments:
        # Base64 uses ASCII characters that require no JSON escaping.
        size = len(_json_body(payload)) + sum(4 * ((len(png) + 2) // 3) for _, png in attachments)
        if size > MAX_VISION_BODY:
            raise BasaltError(ErrorCode.CONFIG, "Basalt Vision Chat exceeds the UTF-8 JSON request size limit.")
    return payload, attachments


def validate_vision_chat(payload, images):
    """Check the full wire size using PNG lengths, before allocating Base64."""
    _chat_payload(payload, images)


def prepare_chat(payload, images, max_text_body, check):
    payload, attachments = _chat_payload(payload, images)
    limit = MAX_VISION_BODY if attachments else max_text_body
    for url, png in attachments:
        check()
        url["url"] += base64.b64encode(png).decode("ascii")
    body = _json_body(payload)
    if len(body) > limit:
        raise BasaltError(ErrorCode.CONFIG, "Basalt request exceeds the size limit.")
    check()
    seed = payload.get("seed")
    return ChatBody(body, payload.get("model") if payload.get("stream") is False else None,
                    bool(attachments), seed if type(seed) is int and 0 <= seed < 2**32 else None, len(attachments))


# Basalt's response ID belongs to this connection. Its Monitor uses a
# different identifier, and aggregate status cannot attribute a request.
_CHAT_ID = re.compile(r"chatcmpl-[0-9a-f]{24}")


@dataclass
class ChatAttempt:
    may_have_sent: bool = False
    response_id: str | None = None
    terminal: bool = False

    def observe_terminal(self, code, data, model):
        # Establish that this nonstreaming reply ended even if the node must
        # reject its content. Apply the full output contract separately.
        if (code != 200 or self.response_id is None or data.get("id") != self.response_id
                or data.get("model") != model or data.get("object") != "chat.completion" or "error" in data):
            return
        choices = data.get("choices")
        if isinstance(choices, list) and len(choices) == 1 and isinstance(choices[0], dict):
            choice = choices[0]
            self.terminal = (type(choice.get("index")) is int and choice["index"] == 0
                             and choice.get("finish_reason") in ("stop", "length", "tool_calls"))


def _remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError
    return left


def _addresses(host, port, deadline):
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None:
        return [(socket.AF_INET6 if address.version == 6 else socket.AF_INET,
                 socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (host, port))]

    # libc name resolution has no per-call timeout. Bound both the caller's wait
    # and the number of pending system lookups, including after caller timeout.
    if not _DNS_SLOTS.acquire(timeout=_remaining(deadline)):
        raise TimeoutError
    result = queue.Queue(maxsize=1)

    def resolve():
        try:
            result.put(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
        except OSError:
            result.put(None)
        finally:
            _DNS_SLOTS.release()

    worker = threading.Thread(target=resolve, daemon=True, name="basalt-dns")
    try:
        worker.start()
    except RuntimeError:
        _DNS_SLOTS.release()
        raise OSError from None
    try:
        addresses = result.get(timeout=_remaining(deadline))
    except queue.Empty:
        raise TimeoutError from None
    if not addresses:
        raise OSError("name resolution failed")
    return addresses


def _contains_key(value, key):
    if isinstance(value, dict):
        return any(_contains_key(name, key) or _contains_key(item, key) for name, item in value.items())
    if isinstance(value, list):
        return any(_contains_key(item, key) for item in value)
    return isinstance(value, str) and (value == key or (len(key) >= 16 and key in value))


class BasaltClient:
    def __init__(self, base_url: str, key: str | None, policy: HTTPPolicy = HTTPPolicy(), *, verify_peer=None, verify_connection=None):
        self._url = parse_base_url(base_url)
        if key is not None:
            validate_token(key)
        self._key = key
        self._policy = policy
        self._verify_peer = verify_peer
        self._verify_connection = verify_connection
        self._tls = None
        if self._url.scheme == "https":
            # Create the context without enabling SSLKEYLOGFILE.
            self._tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            self._tls.load_default_certs()

    def _dial(self, deadline):
        host = self._url.hostname
        port = self._url.port or (443 if self._tls else 80)
        for family, kind, proto, _, address in _addresses(host, port, deadline):
            sock = socket.socket(family, kind, proto)
            try:
                sock.settimeout(_remaining(deadline))
                sock.connect(address)
                if self._tls:
                    sock.settimeout(_remaining(deadline))
                    sock = self._tls.wrap_socket(sock, server_hostname=host)
            except (TimeoutError, ssl.SSLError):
                sock.close()
                raise
            except OSError:
                sock.close()
                continue
            return sock
        raise OSError("connection failed")

    def get(self, route: ReadRoute, deadline: float, *, authenticated=True, challenge=None, status_only=False, check=None) -> tuple[int, dict | None]:
        if not isinstance(route, ReadRoute):
            raise ValueError("Expected a Basalt read route")
        deadline = min(deadline, time.monotonic() + self._policy.request_timeout)
        return self._request("GET", route, deadline, authenticated=authenticated, challenge=challenge,
                             status_only=status_only, check=check, idle=self._policy.read_timeout)

    def post(self, route: PostRoute, payload: dict | ChatBody, deadline: float, *, check=None, attempt=None, before_send=None, on_send=None):
        if not isinstance(route, PostRoute) or (attempt is not None and route is not PostRoute.CHAT):
            raise ValueError("Expected a fixed Basalt POST route")
        if route is not PostRoute.CHAT and self._verify_connection is None:
            raise BasaltError(ErrorCode.PERMISSION, "External mode does not allow Basalt control operations.")
        if isinstance(payload, ChatBody):
            if route is not PostRoute.CHAT:
                raise ValueError("Expected a Basalt Chat route")
            body, model = payload.body, payload.model
            limit = MAX_VISION_BODY if payload.vision else self._policy.max_body
        else:
            body = _json_body(payload)
            model = payload.get("model") if attempt is not None and payload.get("stream") is False else None
            limit = self._policy.max_body
        if len(body) > limit:
            raise BasaltError(ErrorCode.CONFIG, "Basalt request exceeds the size limit.")
        return self._request("POST", route, deadline, body=body, check=check, attempt=attempt,
                             chat_model=model, before_send=before_send, on_send=on_send)

    def _request(self, method, route, deadline, *, authenticated=True, challenge=None, status_only=False,
                 body=None, check=None, idle=None, attempt=None, chat_model=None, before_send=None, on_send=None):
        owned_metrics = route is ReadRoute.METRICS
        if owned_metrics and (self._verify_connection is None or not authenticated or challenge is not None or not self._key):
            raise BasaltError(ErrorCode.PERMISSION, "Basalt metrics require an authenticated owned connection.")
        if check is not None:
            check()
        connection = http.client.HTTPConnection(self._url.hostname, self._url.port)
        key = challenge if challenge is not None else self._key if authenticated else None
        headers = {"Host": self._url.netloc, "Accept": "application/json", "Connection": "close"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if key:
            headers["Authorization"] = "Bearer " + key

        try:
            sock = self._dial(min(deadline, time.monotonic() + self._policy.connect_timeout))
        except TimeoutError:
            raise BasaltError(ErrorCode.DEADLINE, f"Connection to {route.value} exceeded its deadline.") from None
        except ssl.SSLError:
            raise BasaltError(ErrorCode.UNREACHABLE, "TLS verification failed. Check the External server certificate.") from None
        except OSError:
            raise BasaltError(ErrorCode.UNREACHABLE, f"Cannot connect to {route.value}. Check the server and URL.") from None

        def interrupt_read():
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        # Socket timeouts bound idle reads. The watchdog also ends a response
        # that continually drips bytes during header or chunk parsing.
        watchdog = None
        finished = threading.Event()
        cancellation = []

        def watch():
            while not finished.wait(max(0, min(0.1, deadline - time.monotonic()))):
                if time.monotonic() >= deadline:
                    interrupt_read()
                    return
                try:
                    check()
                except BaseException as error:
                    cancellation.append(error)
                    interrupt_read()
                    return

        try:
            if self._verify_peer is not None and not self._verify_peer():
                raise BasaltError(ErrorCode.OWNERSHIP, "The managed listener disappeared before the request.")
            if (method == "POST" or owned_metrics) and self._verify_connection is not None:
                self._verify_connection(sock, min(deadline, time.monotonic() + self._policy.connect_timeout))
            if check is not None:
                check()
            if before_send is not None:
                before_send()
            if check is not None:
                check()
            remaining = _remaining(deadline)
            sock.settimeout(min(remaining, idle) if idle is not None else remaining)
            connection.sock = sock
            connection.auto_open = False
            watchdog = (threading.Timer(remaining, interrupt_read) if check is None
                        else threading.Thread(target=watch, name="basalt-http-cancellation"))
            watchdog.daemon = True
            watchdog.start()
            if attempt is not None:
                # A failed write may have transmitted some or all of the request.
                attempt.may_have_sent = True
            if on_send is not None:
                on_send()
            connection.request(method, self._url.path.rstrip("/") + route.value, body=body, headers=headers)
            with connection.getresponse() as response:
                if attempt is not None:
                    response_id = response.getheader("X-Request-Id", "")
                    if _CHAT_ID.fullmatch(response_id):
                        attempt.response_id = response_id
                _remaining(deadline)
                if 300 <= response.status < 400:
                    raise BasaltError(ErrorCode.UNSUPPORTED, f"Redirect rejected for {route.value}.")
                if status_only or (method == "GET" and response.status not in (200, 503)):
                    return response.status, None
                if method == "POST" and self._key is not None and _contains_key(
                        [value for _, value in response.getheaders()], self._key):
                    raise BasaltError(ErrorCode.RESPONSE, "Credential echoed in Basalt response headers.")
                if response.getheader("Content-Encoding", "identity").lower() != "identity":
                    raise BasaltError(ErrorCode.RESPONSE, f"Unsupported content encoding for {route.value}.")
                length = response.getheader("Content-Length")
                transfer = response.getheader("Transfer-Encoding")
                if transfer is not None and (transfer.lower() != "chunked" or length is not None):
                    raise BasaltError(ErrorCode.RESPONSE, f"Invalid response framing for {route.value}.")
                if length is not None and (not length.isascii() or not length.isdecimal()
                                           or len(length) > 12 or int(length) > self._policy.max_body):
                    raise BasaltError(ErrorCode.RESPONSE, f"Invalid or excessive response size for {route.value}.")
                payload = response.read(self._policy.max_body + 1)
                _remaining(deadline)
                if length is not None and not response.chunked and len(payload) != int(length):
                    raise BasaltError(ErrorCode.RESPONSE, f"Incomplete response from {route.value}.")
                if len(payload) > self._policy.max_body:
                    raise BasaltError(ErrorCode.RESPONSE, f"Response too large for {route.value}.")
                if method == "POST" and not payload and response.status != 200:
                    return response.status, None
                data = strict_json(payload)
                if not isinstance(data, dict):
                    raise ValueError
                if self._key is not None and _contains_key(data, self._key):
                    raise BasaltError(ErrorCode.RESPONSE, f"Credential echoed by {route.value}. Check the server.")
                if attempt is not None and isinstance(chat_model, str):
                    attempt.observe_terminal(response.status, data, chat_model)
                _remaining(deadline)
                return response.status, data
        except TimeoutError:
            raise BasaltError(ErrorCode.DEADLINE, f"Read of {route.value} exceeded its deadline.") from None
        except (http.client.HTTPException, ConnectionResetError, BrokenPipeError, ValueError, RecursionError):
            if time.monotonic() >= deadline:
                raise BasaltError(ErrorCode.DEADLINE, f"Read of {route.value} exceeded its deadline.") from None
            raise BasaltError(ErrorCode.RESPONSE, f"Invalid HTTP or JSON from {route.value}.") from None
        except OSError:
            raise BasaltError(ErrorCode.UNREACHABLE, f"Connection interrupted while reading {route.value}.") from None
        finally:
            finished.set()
            if watchdog is not None and watchdog.ident is not None:
                if check is None:
                    watchdog.cancel()
                watchdog.join()
            connection.close()
            sock.close()
            if cancellation:
                raise cancellation[0]
            if check is not None:
                check()
