"""Small, non-model helpers for the OpenCode and Ollama runtime."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import stat
import time
from typing import Callable
import urllib.error
import urllib.parse
import urllib.request


DEFAULT_OLLAMA_HOST = "http://127.0.0.1:20261"
DEFAULT_MODEL_CONTROL_URL = "http://127.0.0.1:20268"
DEFAULT_OPENCODE_SERVER_URL = "http://127.0.0.1:20266"


def opencode_server_url() -> str:
    """Return a loopback-only OpenCode server URL for CLI client runs."""
    value = os.getenv("OPENCODE_SERVER_URL", DEFAULT_OPENCODE_SERVER_URL).rstrip("/")
    parsed = urllib.parse.urlparse(value)
    if (
        parsed.scheme != "http"
        or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError("OpenCode server URL must use loopback HTTP")
    if parsed.path or parsed.query or parsed.fragment:
        raise ValueError("OpenCode server URL must not include a path or query")
    return value


def _managed_service_password(url: str | None = None) -> str | None:
    """Read the managed-service password only when the URL targets that service.

    ``service.json`` describes the ``opencode serve --service`` instance, which
    listens on its own port.  The shared session server (default port 20266)
    takes its password from ``server.env`` instead; using the service password
    against the shared server yields HTTP 401 and breaks the idle-session gate.
    """
    path = Path.home() / ".config/opencode/service.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    target_url = url or child_env_url()
    try:
        service_port = int(data.get("port"))
        target_port = urllib.parse.urlsplit(target_url).port
    except (TypeError, ValueError):
        return None
    if target_port != service_port:
        return None
    value = data.get("password")
    return value if isinstance(value, str) and value else None


def child_env_url() -> str:
    """Return the configured shared-server URL without importing the client."""
    return os.getenv("OPENCODE_SERVER_URL", DEFAULT_OPENCODE_SERVER_URL)


def opencode_server_environment() -> dict[str, str]:
    """Load shared-server credentials, preferring its private env file.

    Desktop-launched shells can inherit a stale service password that differs
    from the shared server's ``server.env``. The private file is authoritative
    when present; environment credentials remain the fallback for hosts that
    intentionally provision them without a file.
    """
    child_env = os.environ.copy()
    managed_password = (
        None
        if "OPENCODE_SERVER_ENV_FILE" in child_env
        else _managed_service_password(child_env.get("OPENCODE_SERVER_URL"))
    )
    raw_env_file = child_env.get(
        "OPENCODE_SERVER_ENV_FILE", "~/.config/opencode/server.env"
    )
    env_file = Path(raw_env_file).expanduser()
    file_values: dict[str, str] = {}
    file_error: Exception | None = None
    try:
        mode = stat.S_IMODE(env_file.stat().st_mode)
        if mode & 0o077:
            raise PermissionError("OpenCode server.env must be private (mode 0600)")
        lines = env_file.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError as exc:
        file_error = exc
        lines = []
    except PermissionError as exc:
        file_error = exc
        lines = []
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, separator, raw_value = line.partition("=")
        if not separator or key.strip() not in {
            "OPENCODE_SERVER_PASSWORD", "OPENCODE_SERVER_USERNAME"
        }:
            continue
        try:
            parsed = shlex.split(raw_value, comments=True, posix=True)
        except ValueError as exc:
            raise ValueError("invalid OpenCode server.env value") from exc
        value = " ".join(parsed)
        if value:
            file_values[key.strip()] = value
    environment_password = (
        child_env.get("OPENCODE_PASSWORD")
        or child_env.get("OPENCODE_SERVER_PASSWORD")
    )
    file_password = file_values.get("OPENCODE_SERVER_PASSWORD")
    # Keep explicit service credentials scoped to their configured port. The
    # shared server uses server.env as its canonical source when available.
    password = (
        environment_password or managed_password or file_password
        if managed_password
        else file_password or environment_password
    )
    if not password:
        if file_error is not None:
            raise file_error
        raise RuntimeError("OPENCODE_SERVER_PASSWORD is missing from server.env")
    child_env.pop("OPENCODE_SERVER_PASSWORD", None)
    child_env["OPENCODE_PASSWORD"] = password
    if "OPENCODE_SERVER_USERNAME" in file_values:
        child_env["OPENCODE_SERVER_USERNAME"] = file_values["OPENCODE_SERVER_USERNAME"]
    elif file_password:
        child_env.pop("OPENCODE_SERVER_USERNAME", None)
    return child_env


def model_control_request(
    path: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
    timeout: float = 15.0,
) -> tuple[int, dict]:
    """Call the loopback model-control app and preserve HTTP error responses."""
    if not path.startswith("/") or path.startswith("//"):
        raise ValueError("model-control path must be an absolute local path")
    method = method.upper()
    if method not in {"GET", "POST"}:
        raise ValueError("model-control supports GET and POST only")
    base = os.getenv("OPENCODE_MODEL_CONTROL_URL", DEFAULT_MODEL_CONTROL_URL).rstrip("/")
    parsed = urllib.parse.urlparse(base)
    if parsed.scheme not in {"http", "https"} or parsed.hostname not in {
        "127.0.0.1", "localhost", "::1"
    }:
        raise ValueError("model-control URL must use loopback")
    headers = {"Accept": "application/json"}
    data = None
    if method == "POST":
        headers.update({"Content-Type": "application/json", "X-Model-Unload": "1"})
        data = json.dumps(payload or {}).encode("utf-8")
    request = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = response.status
            raw = response.read()
    except urllib.error.HTTPError as exc:
        status = exc.code
        raw = exc.read()
    try:
        body = json.loads(raw.decode("utf-8")) if raw else {}
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("model-control app returned invalid JSON") from exc
    if not isinstance(body, dict):
        raise ValueError("model-control app returned an unexpected response")
    return status, body


def _get_json(url: str, timeout: float) -> dict:
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("Ollama API returned an unexpected response")
    return payload


def _post_json(url: str, body: dict, timeout: float) -> None:
    data = json.dumps(body).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        response.read()


def release_ollama(
    host: str | None = None,
    timeout: float = 10.0,
    *,
    request_get: Callable | None = None,
    request_post: Callable | None = None,
) -> bool:
    """Unload every model in Ollama's resident list and confirm it is empty."""
    base = (host or os.getenv("OPENCODE_OLLAMA_HOST", DEFAULT_OLLAMA_HOST)).rstrip("/")
    if not base.startswith(("http://", "https://")):
        base = "http://" + base
    get = request_get or (lambda url, **kwargs: _get_json(url, kwargs.get("timeout", timeout)))
    post = request_post or (
        lambda url, **kwargs: _post_json(url, kwargs.get("json", {}), kwargs.get("timeout", timeout))
    )
    deadline = time.monotonic() + timeout
    try:
        response = get(base + "/api/ps", timeout=timeout)
        payload = response.json() if hasattr(response, "json") else response
        models = payload.get("models", [])
        if not isinstance(models, list):
            return False
        names = sorted({
            str(item.get("name") or item.get("model"))
            for item in models
            if isinstance(item, dict) and (item.get("name") or item.get("model"))
        })
        for name in names:
            response = post(
                base + "/api/generate",
                json={"model": name, "prompt": "", "keep_alive": 0, "stream": False},
                timeout=max(timeout, 60.0),
            )
            if hasattr(response, "raise_for_status"):
                response.raise_for_status()
        while True:
            response = get(base + "/api/ps", timeout=max(0.1, min(timeout, deadline - time.monotonic())))
            payload = response.json() if hasattr(response, "json") else response
            models = payload.get("models", [])
            if not models:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.25)
    except (OSError, ValueError, TypeError, TimeoutError, KeyError):
        return False


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RuntimeError("OpenCode API redirects are forbidden")


def opencode_api_request(path: str, *, method='GET', payload=None,
                         timeout=10.0) -> tuple[int, dict]:
    """Authenticated loopback v2 API; never follow redirects."""
    import base64
    if not path.startswith('/') or path.startswith('//') or '#' in path:
        raise ValueError('invalid OpenCode API path')
    if method not in {'GET', 'POST', 'PATCH'}:
        raise ValueError('unsupported OpenCode API method')
    env = opencode_server_environment()
    token = base64.b64encode((env.get('OPENCODE_SERVER_USERNAME', 'opencode') +
                             ':' + env['OPENCODE_PASSWORD']).encode()).decode()
    headers = {'Accept': 'application/json', 'Authorization': 'Basic ' + token}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers['Content-Type'] = 'application/json'
    request = urllib.request.Request(opencode_server_url() + path, data=data,
                                     headers=headers, method=method)
    try:
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=timeout) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read()
    try:
        body = json.loads(raw.decode()) if raw else {} if status == 204 else None
    except (ValueError, UnicodeError) as exc:
        raise RuntimeError('invalid OpenCode API JSON') from exc
    if not isinstance(body, dict):
        raise RuntimeError('invalid OpenCode API response')
    return status, body


def active_opencode_sessions(*, timeout=10.0) -> dict:
    try:
        code, body = opencode_api_request('/api/session/active', timeout=timeout)
        data = body.get('data')
        if (code != 200 or not isinstance(data, dict) or
            any(not isinstance(k, str) or not k.startswith('ses') or
                not isinstance(v, dict) or v != {'type': 'running'}
                for k, v in data.items())):
            raise ValueError('invalid active state')
        return data
    except (OSError, ValueError, RuntimeError) as exc:
        raise RuntimeError('OpenCode active session state unavailable') from exc


def require_idle_sessions(*, timeout=10.0) -> None:
    import math
    if not math.isfinite(timeout) or timeout <= 0:
        raise RuntimeError("idle confirmation requires a finite positive timeout")
    deadline = time.monotonic() + timeout
    if active_opencode_sessions(timeout=timeout):
        raise RuntimeError('OpenCode sessions are active')
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError('idle confirmation deadline expired')
        code, body = model_control_request('/sessions', timeout=remaining)
        if code != 200 or body.get('sessions') != [] or body.get('error'):
            raise ValueError('model-control sessions are active or unknown')
    except (OSError, ValueError, RuntimeError) as exc:
        raise RuntimeError('cannot confirm idle model-control sessions') from exc


class OpenCodeSession:
    """Private ownership journal and bounded shutdown for one fresh session tree."""
    def __init__(self, workspace: Path, record_path: Path, *, timeout=30.0):
        import uuid
        import math
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("session cleanup requires a finite positive timeout")
        self.workspace = Path(workspace).resolve()
        self.record_path = Path(record_path).absolute()
        self.timeout = timeout
        self.session_id = 'ses' + uuid.uuid4().hex
        self.record = {'session_id': self.session_id, 'server_url': opencode_server_url(),
                       'workspace': str(self.workspace), 'state': 'pending',
                       'descendants': [], 'ownership_token': uuid.uuid4().hex}
        self._started = False

    def _save(self, *, initial=False):
        import tempfile
        self.record_path.parent.mkdir(parents=True, exist_ok=True)
        if initial:
            fd = os.open(self.record_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                         os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'w') as stream:
                json.dump(self.record, stream)
                stream.flush()
                os.fsync(stream.fileno())
            return
        fd, temporary = tempfile.mkstemp(dir=self.record_path.parent, prefix='.session-')
        try:
            with os.fdopen(fd, 'w') as stream:
                json.dump(self.record, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.record_path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    @classmethod
    def recover(cls, record_path: Path, *, timeout=30.0):
        fd = os.open(record_path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd) as stream:
            info = os.fstat(stream.fileno())
            if (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077
                or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
                raise RuntimeError('session record is not private and owned')
            record = json.load(stream)
        if (not isinstance(record, dict) or record.get('server_url') != opencode_server_url()
            or record.get('state') not in {'pending', 'created', 'closed', 'unconfirmed'}
            or not isinstance(record.get('descendants'), list)
            or any(not isinstance(sid, str) or not sid.startswith('ses')
                   for sid in record.get('descendants', []))
            or not isinstance(record.get('ownership_token'), str)
            or len(record['ownership_token']) != 32
            or any(c not in '0123456789abcdef' for c in record['ownership_token'])
            or not isinstance(record.get('session_id'), str)
            or not record['session_id'].startswith('ses')
            or not isinstance(record.get('workspace'), str)
            or not Path(record['workspace']).is_absolute()):
            raise RuntimeError('invalid session ownership record')
        obj = cls(Path(record['workspace']), Path(record_path), timeout=timeout)
        obj.session_id, obj.record, obj._started = record['session_id'], record, True
        return obj

    def _request(self, path, **kwargs):
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError('session cleanup deadline expired')
        return opencode_api_request(path, timeout=max(.01, min(10., remaining)), **kwargs)

    def _info(self, sid):
        code, body = self._request('/api/session/' + urllib.parse.quote(sid, safe=''))
        if code == 404:
            return None
        data = body.get('data')
        if code != 200 or not isinstance(data, dict) or data.get('id') != sid:
            raise RuntimeError('session metadata unavailable')
        return data

    def _verify_root(self):
        root = self._info(self.session_id)
        if root is not None and (
            root.get('metadata', {}).get('workflow_ownership') != self.record['ownership_token']
            or root.get('location', {}).get('directory') != str(self.workspace)
            or root.get('parentID') is not None):
            raise RuntimeError('session ownership mismatch')
        return root

    def start(self, title: str) -> str:
        if self._started:
            raise RuntimeError('session already started')
        self._save(initial=True)
        self._started = True
        self._deadline = time.monotonic() + self.timeout
        if self._info(self.session_id) is not None:
            self.record['state'] = 'unconfirmed'
            self._save()
            raise RuntimeError('fresh session ID already exists')
        code, body = self._request('/api/session', method='POST', payload={
            'id': self.session_id, 'title': title,
            'location': {'directory': str(self.workspace)},
            'metadata': {'workflow_ownership': self.record['ownership_token']}})
        if code != 200 or body.get('data', {}).get('id') != self.session_id:
            raise RuntimeError('session creation failed or ambiguous')
        self._verify_root()
        self.record['state'] = 'created'
        self._save()
        return self.session_id

    def _discover(self):
        found = set()
        pending = [self.session_id]
        while pending:
            parent = pending.pop()
            cursor = None
            seen = set()
            while True:
                query = {'parentID': parent, 'limit': '100'}
                if cursor:
                    query['cursor'] = cursor
                code, body = self._request('/api/session?' + urllib.parse.urlencode(query))
                if code != 200 or not isinstance(body.get('data'), list) or not isinstance(body.get('cursor'), dict):
                    raise RuntimeError('session children unavailable')
                for item in body['data']:
                    sid = item.get('id') if isinstance(item, dict) else None
                    if (not isinstance(sid, str) or not sid.startswith('ses') or
                        item.get('parentID') != parent or
                        item.get('location', {}).get('directory') != str(self.workspace)):
                        raise RuntimeError('invalid child session metadata')
                    if sid == self.session_id:
                        raise RuntimeError('session parent cycle')
                    if sid not in found:
                        found.add(sid)
                        pending.append(sid)
                cursor = body['cursor'].get('next')
                if cursor is None:
                    break
                if not isinstance(cursor, str) or cursor in seen:
                    raise RuntimeError('invalid child pagination')
                seen.add(cursor)
        return found

    def close(self) -> None:
        if not self._started:
            return
        self._deadline = time.monotonic() + self.timeout
        try:
            root = self._verify_root()
            known = set(self.record['descendants'])
            while True:
                discovered = self._discover()
                if root is None and discovered:
                    raise RuntimeError('missing root cannot authenticate descendant ownership')
                if not known.issubset(discovered):
                    # Previously recorded IDs must remain linked; never trust journal IDs alone.
                    raise RuntimeError('recorded child ownership cannot be verified')
                known |= discovered
                self.record['descendants'] = sorted(known)
                self.record['state'] = 'unconfirmed'
                self._save()
                owned = known | ({self.session_id} if root is not None else set())
                for sid in [self.session_id, *sorted(known)]:
                    if sid not in owned:
                        continue
                    code, _ = self._request('/api/session/' + urllib.parse.quote(sid, safe='') +
                                            '/interrupt?resume=false', method='POST')
                    if code != 200:
                        raise RuntimeError('session interruption unconfirmed')
                active = active_opencode_sessions(timeout=max(.01, min(10., self._deadline-time.monotonic())))
                fresh = self._discover()
                if fresh != known or (known | {self.session_id}).intersection(active):
                    if time.monotonic() >= self._deadline:
                        raise RuntimeError('session execution remains active')
                    time.sleep(.1)
                    continue
                for sid in sorted(owned):
                    code, _ = self._request('/api/session/' + urllib.parse.quote(sid, safe=''),
                                            method='PATCH', payload={'archived': True})
                    if code != 204:
                        raise RuntimeError('session archival unconfirmed')
                    info = self._info(sid)
                    if info is None or not info.get('time', {}).get('archived'):
                        raise RuntimeError('session archive metadata unconfirmed')
                if self._discover() != known or (known | {self.session_id}).intersection(active_opencode_sessions(
                        timeout=max(.01, min(10., self._deadline-time.monotonic())))):
                    continue
                self.record['state'] = 'closed'
                self._save()
                return
        except BaseException:
            self.record['state'] = 'unconfirmed'
            self._save()
            raise
