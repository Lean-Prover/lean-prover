"""Local inference backends — llama.cpp (Tau /local parity, lean-adapted).

A ``LocalBackend`` describes a local model server (llama.cpp) reachable over an
OpenAI-compatible HTTP API. lean-prover does not install, start, stop, or scan
for llama.cpp; it probes a single configured endpoint, discovers model ids via
``/v1/models``, and records a safe integration snapshot (endpoint + selected
model + timestamp) so ``prove`` / the TUI can target the server.

Endpoint precedence: explicit > saved snapshot > ``LLAMA_BASE_URL`` > default.
API key: stored credential (provider ``llama.cpp``) > ``LLAMA_API_KEY``.
"""

from __future__ import annotations

import http.client
import json
import os
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .paths import ProverPaths

BACKEND_ID = "llama.cpp"
DEFAULT_ENDPOINT = "http://127.0.0.1:8080"
_SNAPSHOT_VERSION = 1
_DEFAULT_TIMEOUT = 10.0
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024


def _normalize_endpoint(url: str) -> str:
    cleaned = url.strip().rstrip("/")
    parsed = urllib.parse.urlparse(cleaned)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None
            or parsed.query or parsed.fragment):
        raise ValueError("endpoint must be an http(s) URL without credentials, query or fragment")
    if cleaned.endswith("/v1"):
        cleaned = cleaned[:-3].rstrip("/")
    return cleaned


class LocalBackend(Protocol):
    """A local inference server (provider-neutral, Tau local-backend parity)."""

    id: str

    def probe(self) -> list[str]:
        """Discovered model ids (exact ids from the server, never invented)."""
        ...

    def discover_models(self) -> list[dict]:
        """Discovered models as a list of ``{id}`` dicts."""
        ...

    def doctor(self) -> dict:
        """Reachability + discovery diagnostics."""
        ...


@dataclass(frozen=True, slots=True)
class LlamaCppBackend:
    """llama.cpp server over its OpenAI-compatible HTTP API.

    ``endpoint`` / ``api_key`` are explicit overrides; when unset they resolve
    from the saved snapshot, ``LLAMA_BASE_URL`` / ``LLAMA_API_KEY``, then the
    default endpoint. ``config_dir`` is injectable for tests.
    """

    endpoint: str | None = None
    api_key: str | None = None
    config_dir: Path | None = None

    @property
    def id(self) -> str:
        return BACKEND_ID

    def _dir(self) -> Path:
        return self.config_dir or ProverPaths().config_dir

    @property
    def snapshot_path(self) -> Path:
        return self._dir() / "state" / f"{BACKEND_ID}.json"

    # ------------------------------------------------------------- resolution

    def effective_endpoint(self) -> str:
        raw: str | None = None
        if self.endpoint:
            raw = self.endpoint
        else:
            snap = self._load_snapshot()
            if snap and snap.get("endpoint"):
                raw = str(snap["endpoint"])
            else:
                env = os.environ.get("LLAMA_BASE_URL")
                if env:
                    raw = env
        if not raw:
            return DEFAULT_ENDPOINT
        cleaned = raw.strip().rstrip("/")
        if cleaned.endswith("/v1"):
            cleaned = cleaned[:-3].rstrip("/")
        return cleaned or DEFAULT_ENDPOINT

    def effective_api_key(self) -> str | None:
        if self.api_key:
            return self.api_key
        from .credentials import FileCredentialStore

        cred = FileCredentialStore(self._dir() / "credentials").get(BACKEND_ID)
        if cred and cred.access_token:
            scoped = (cred.extras or {}).get("endpoint")
            if not scoped or scoped == self.effective_endpoint():
                return cred.access_token
        return os.environ.get("LLAMA_API_KEY")

    # ---------------------------------------------------------------- probing

    def _http_json(self, path: str, timeout: float = _DEFAULT_TIMEOUT) -> dict:
        from .provider_config import check_endpoint, is_loopback

        endpoint = _normalize_endpoint(self.effective_endpoint())
        check_endpoint(endpoint)
        url = f"{endpoint}{path}"
        req = urllib.request.Request(url)
        key = self.effective_api_key()
        if key:
            req.add_header("Authorization", f"Bearer {key}")
        try:
            # Never forward a local credential to a redirect or env proxy.
            class NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, *args):
                    return None

            handlers = [NoRedirect()]
            if is_loopback(endpoint):
                handlers.append(urllib.request.ProxyHandler({}))
            with urllib.request.build_opener(*handlers).open(req, timeout=timeout) as resp:
                raw = resp.read(_MAX_RESPONSE_BYTES + 1)
        except http.client.HTTPException as exc:
            raise OSError(f"{endpoint} did not answer with valid HTTP: {exc!r}") from exc
        if len(raw) > _MAX_RESPONSE_BYTES:
            raise ValueError(f"response exceeded {_MAX_RESPONSE_BYTES} bytes")
        return json.loads(raw.decode("utf-8"))

    def probe(self) -> list[str]:
        """Discover model ids from ``/v1/models`` (exact ids, never invented)."""
        data = self._http_json("/v1/models")
        models = data.get("data") if isinstance(data, dict) else None
        if not isinstance(models, list):
            return []
        ids: list[str] = []
        for model in models:
            if isinstance(model, dict) and model.get("id"):
                ids.append(str(model["id"]))
        return ids

    def discover_models(self) -> list[dict]:
        return [{"id": mid} for mid in self.probe()]

    def doctor(self) -> dict:
        """Probe reachability and discovery. Only doctor --live tests streaming."""
        result = {
            "endpoint": self.effective_endpoint(),
            "reachable": False,
            "models": [],
            "streaming": None,
            "warning": None,
        }
        try:
            ids = self.probe()
            result["models"] = ids
            result["reachable"] = True
        except (
            urllib.error.URLError,
            urllib.error.HTTPError,
            OSError,
            ValueError,
            UnicodeDecodeError,
        ) as exc:
            result["warning"] = str(exc)
        return result

    # ------------------------------------------------------------- persistence

    def _load_snapshot(self) -> dict:
        path = self.snapshot_path
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (ValueError, RecursionError, OSError):
            return {}

    def snapshot(self) -> dict:
        """The safe integration snapshot (endpoint, model, timestamp)."""
        snap = self._load_snapshot()
        return {
            "version": _SNAPSHOT_VERSION,
            "endpoint": snap.get("endpoint"),
            "model": snap.get("model"),
            "timestamp": snap.get("timestamp"),
        }

    def configure(
        self,
        endpoint: str | None = None,
        model: str | None = None,
        api_key: str | None = None,
    ) -> dict:
        """Persist endpoint + optional model (safe snapshot) and optional key.

        ``api_key`` is stored in the credential store (never the snapshot).
        """
        effective = _normalize_endpoint(endpoint) if endpoint is not None else _normalize_endpoint(self.effective_endpoint())
        if api_key:
            from .credentials import FileCredentialStore, OAuthCredential

            FileCredentialStore(self._dir() / "credentials").set(
                OAuthCredential(provider=BACKEND_ID, access_token=api_key, extras={"endpoint": effective})
            )
        body = {
            "version": _SNAPSHOT_VERSION,
            "endpoint": effective,
            "model": model,
            "timestamp": time.time(),
        }
        path = self.snapshot_path
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".llama-")
        try:
            try:
                os.fchmod(fd, 0o600)
            except (AttributeError, OSError):
                os.chmod(tmp, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                fd = -1
                json.dump(body, file, indent=2)
                file.flush()
                os.fsync(file.fileno())
            os.replace(tmp, path)
        except BaseException:
            if fd != -1:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return body

    def reset(self) -> None:
        """Remove only lean-prover's integration settings + snapshot.

        Never stops the external server or deletes model files.
        """
        try:
            self.snapshot_path.unlink(missing_ok=True)
        except OSError:
            pass
        from .credentials import FileCredentialStore

        FileCredentialStore(self._dir() / "credentials").delete(BACKEND_ID)

    # ------------------------------------------------------------ provider

    def provider_config(self):
        """An ``openai_compatible`` provider config targeting this endpoint.

        Lets a resolved model route to the local server without touching the
        engine (``prover local use --model <id>`` registers a model profile
        backed by this config).
        """
        from .provider_config import ProviderConfig

        return ProviderConfig(
            name=BACKEND_ID,
            kind="openai_compatible",
            base_url=f"{self.effective_endpoint()}/v1",
            env_key="LLAMA_API_KEY",
            api_key=self.effective_api_key(),
        )
