"""Bounded, authenticated calls from MCP tools to the local Console."""
import json
import sys
import threading
import time

import anyio
from anyio import from_thread
import httpx

CONNECT_TIMEOUT_MAX = 0.4
BACKOFF_INITIAL_SECONDS = 5.0
BACKOFF_MAX_SECONDS = 60.0
_BACKOFF_LOCK = threading.Lock()
_PORT_BACKOFF: dict[int, tuple[float, float]] = {}


class ConsoleHTTPError(Exception):
    def __init__(self, status, detail):
        super().__init__(f"Console 返回 HTTP {status}")
        self.status = status
        self.detail = detail


def _diagnostic(message):
    print(f"Jiedu MCP: {message}", file=sys.stderr, flush=True)


def reset_backoff(port: int | None = None) -> None:
    """Clear connect backoff for one port or all ports."""
    with _BACKOFF_LOCK:
        if port is None:
            _PORT_BACKOFF.clear()
        else:
            _PORT_BACKOFF.pop(int(port), None)


def _check_backoff(port: int) -> float:
    now = time.monotonic()
    with _BACKOFF_LOCK:
        state = _PORT_BACKOFF.get(port)
        if not state:
            return 0.0
        retry_after, _ = state
        return max(0.0, retry_after - now)


def _record_connect_failure(port: int) -> float:
    now = time.monotonic()
    with _BACKOFF_LOCK:
        prev = _PORT_BACKOFF.get(port)
        delay = BACKOFF_INITIAL_SECONDS if prev is None else min(BACKOFF_MAX_SECONDS, prev[1] * 2.0)
        _PORT_BACKOFF[port] = (now + delay, delay)
        return delay


def _clear_backoff(port: int) -> None:
    with _BACKOFF_LOCK:
        _PORT_BACKOFF.pop(port, None)


async def _post(url, payload, headers, timeout, max_bytes):
    with anyio.fail_after(timeout):
        async with httpx.AsyncClient(
            trust_env=False, follow_redirects=False,
            timeout=httpx.Timeout(timeout, connect=min(timeout, CONNECT_TIMEOUT_MAX)),
        ) as client:
            async with client.stream("POST", url, json=payload, headers=headers) as response:
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(data) + len(chunk) > max_bytes:
                        raise ConnectionError("界渡控制台的响应超过大小限制")
                    data.extend(chunk)
                try:
                    result = json.loads(data)
                except (ValueError, UnicodeError):
                    result = None
                if response.is_error or response.is_redirect:
                    detail = result.get("detail") if isinstance(result, dict) else None
                    raise ConsoleHTTPError(response.status_code, detail)
                if not isinstance(result, dict):
                    raise ConnectionError("界渡控制台返回了无效响应")
                return result


def post_console(port, path, payload, *, authorization, workspace_id=None,
                 timeout=20.0, max_bytes=16 * 1024 * 1024):
    port_num = int(port)
    remaining = _check_backoff(port_num)
    if remaining > 0:
        _diagnostic(f"local Console port {port_num} in connect backoff ({remaining:.1f}s remaining).")
        raise ConnectionError("界渡控制台当前离线，正在短暂退避后自动重试")
    headers = {"Authorization": authorization}
    if workspace_id is not None:
        headers["X-Jiedu-Workspace-ID"] = workspace_id
    url = f"http://127.0.0.1:{port_num}{path}"
    _diagnostic("connecting to local Console.")
    try:
        try:
            # The SDK runs sync tools in an AnyIO worker. Rejoin the request
            # scope so client disconnects also cancel the HTTP operation.
            result = from_thread.run(_post, url, payload, headers, timeout, max_bytes)
        except anyio.NoEventLoopError:
            result = anyio.run(_post, url, payload, headers, timeout, max_bytes)
    except httpx.ConnectTimeout:
        _record_connect_failure(port_num)
        _diagnostic("local Console connection timed out.")
        raise ConnectionError("无法连接界渡控制台，连接超时") from None
    except httpx.ConnectError:
        _record_connect_failure(port_num)
        _diagnostic("local Console connection failed.")
        raise ConnectionError("无法连接界渡控制台，请确认界渡已启动") from None
    except (TimeoutError, httpx.TimeoutException):
        _diagnostic("local Console request timed out.")
        raise TimeoutError("界渡控制台请求超时，请稍后重试") from None
    except httpx.RequestError:
        _diagnostic("local Console request error.")
        raise ConnectionError("无法连接界渡控制台，请确认界渡已启动") from None
    except ConsoleHTTPError:
        _clear_backoff(port_num)
        _diagnostic("local Console returned an HTTP error.")
        raise
    except ConnectionError:
        _diagnostic("local Console returned an invalid response.")
        raise
    _clear_backoff(port_num)
    _diagnostic("local Console response received.")
    return result
