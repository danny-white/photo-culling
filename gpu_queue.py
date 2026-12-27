"""GPU scheduler adapter for photo-culling and photo-review (DAN-385 / DAN-362).

Reads ``PHOTO_CULL_GPU_QUEUE=on|off`` (default ``off``).
- When ``off``: zero ``gpu_scheduler`` imports, zero credential reads, zero network calls.
- When ``on``: acquires stage-level leases from the local ``gpu-scheduler`` controller
  (default ``http://127.0.0.1:8793``) using per-app 0600 credentials under
  ``~/.config/homelab/secrets/gpu-scheduler/{app}.token`` (or ``GPU_SCHEDULER_CREDENTIAL_FILE``).
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

log = logging.getLogger(__name__)

DEFAULT_SCHEDULER_ROOT = "~/gpu-scheduler"
DEFAULT_SCHEDULER_URL = "http://127.0.0.1:8793"
DEFAULT_SECRETS_DIR = "~/.config/homelab/secrets/gpu-scheduler"

# Default timeouts (seconds)
INGEST_ACQUIRE_TIMEOUT = 3600.0   # background ingest waits patiently for interactive work
INTERACTIVE_QUERY_TIMEOUT = 5.0   # nomic-query is outage=open; keep UI search responsive
WARMUP_QUERY_TIMEOUT = 15.0
SCHEDULED_KEEP_ALIVE = "5m"
EXPORT_ACQUIRE_TIMEOUT = 3.0      # matches GpuGate default; falls back to CPU if busy

_lock = threading.Lock()
_clients: dict[str, object] = {}
_client_factory = None


class QueueCancelled(Exception):
    """Raised when the operator cancels a queued or active workflow/step from the dashboard."""


class _NullLease:
    """No-op lease yielded when scheduling is disabled or bypassed on open outage."""

    scheduled = False

    def __init__(self, *, skipped: bool = False):
        self.skipped = skipped

    @property
    def should_yield(self) -> bool:
        return False

    @property
    def cancelled(self) -> bool:
        return False

    def check_active(self) -> None:
        return None

    def progress(self, phase: str, done: int) -> None:
        return None

    def finish(self, outcome: str, proof: str, done: int = 1, *,
               load_ms: int | None = None, run_ms: int | None = None) -> None:
        return None


class _LeaseHandle:
    """Thin wrapper around a live ``gpu_scheduler.client.Lease``."""

    scheduled = True
    skipped = False

    def __init__(self, raw):
        self._raw = raw
        self._finished = False
        job = getattr(raw, "job", None)
        self._done = int(job["done"]) if isinstance(job, dict) and "done" in job else 0

    @property
    def id(self) -> str:
        return self._raw.id

    @property
    def should_yield(self) -> bool:
        return bool(self._raw.should_yield)

    @property
    def cancelled(self) -> bool:
        return bool(self._raw.cancelled)

    def check_active(self) -> None:
        self._raw.check_active()

    def progress(self, phase: str, done: int) -> None:
        self._done = max(self._done, int(done))
        try:
            self._raw.progress(phase, done)
        except Exception:  # noqa: BLE001 - best-effort progress update
            pass

    def finish(self, outcome: str, proof: str, done: int = 1, *,
               load_ms: int | None = None, run_ms: int | None = None) -> None:
        self._finished = True
        self._raw.finish(outcome=outcome, proof=proof, done=done, load_ms=load_ms, run_ms=run_ms)


def mode() -> str:
    """Return ``'on'`` or ``'off'``. Fails closed on invalid values."""
    raw = os.environ.get("PHOTO_CULL_GPU_QUEUE", "off").strip().lower()
    if raw in ("", "off", "0", "false", "no"):
        return "off"
    if raw in ("on", "1", "true", "yes"):
        return "on"
    raise RuntimeError(f"Invalid PHOTO_CULL_GPU_QUEUE={raw!r} (expected 'on' or 'off')")


def is_enabled() -> bool:
    return mode() == "on"


def set_client_factory(factory) -> None:
    """Test hook: inject a callable ``(app: str) -> Client`` and clear cached clients."""
    global _client_factory
    with _lock:
        _client_factory = factory
        _clients.clear()


def reset_clients() -> None:
    """Clear cached scheduler clients (e.g. between tests)."""
    with _lock:
        _clients.clear()


def _import_client_module():
    root = Path(os.environ.get("GPU_SCHEDULER_ROOT", DEFAULT_SCHEDULER_ROOT)).expanduser().resolve()
    root_str = str(root)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
    import gpu_scheduler.client as gs_client
    return gs_client


def _credential_path(app: str) -> Path:
    explicit = os.environ.get("GPU_SCHEDULER_CREDENTIAL_FILE", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    secrets_dir = Path(os.environ.get("GPU_SCHEDULER_SECRETS_DIR", DEFAULT_SECRETS_DIR)).expanduser()
    return secrets_dir / f"{app}.token"


def get_client(app: str):
    with _lock:
        cached = _clients.get(app)
        if cached is not None:
            return cached
        if _client_factory is not None:
            client = _client_factory(app)
        else:
            gs_client = _import_client_module()
            url = os.environ.get("GPU_SCHEDULER_URL", DEFAULT_SCHEDULER_URL).strip() or DEFAULT_SCHEDULER_URL
            cred = _credential_path(app)
            client = gs_client.Client(url, credential_file=cred, mode="queue")
        _clients[app] = client
        return client


def _is_unavailable_error(err: Exception, gs_client) -> bool:
    return isinstance(err, (
        gs_client.AcquireTimeout,
        gs_client.UnavailableError,
        gs_client.TransportError,
        gs_client.BusyError,
        gs_client.PausedJobError,
        gs_client.TerminalJobError,
    ))


def is_scheduler_error(err: BaseException) -> bool:
    """True for an error about the GPU turn itself (not granted, lost, or the scheduler not
    answering), as opposed to one from the work done during it."""
    return is_enabled() and isinstance(err, _import_client_module().ClientError)


def is_paused_error(err: BaseException) -> bool:
    """True when acquiring a step fails because the job is currently paused in the scheduler."""
    return is_enabled() and isinstance(err, _import_client_module().PausedJobError)


def wait_while_paused(app: str, job_id: str, poll_interval: float = 1.0) -> None:
    """Block until a paused workflow or step is resumed; raise QueueCancelled if cancelled."""
    if not is_enabled():
        return
    client = get_client(app)
    while True:
        st = client.status(job_id)
        state = st["state"]
        if state == "cancelled":
            raise QueueCancelled("job_cancelled")
        if state != "paused":
            return
        time.sleep(poll_interval)


@contextmanager
def lease(
    app: str,
    profile: str,
    *,
    priority: str | None = None,
    parent: str | None = None,
    timeout: float | None = None,
    total: int = 1,
    key: str | None = None,
    on_unavailable: str = "raise",
):
    """Acquire a GPU scheduler lease for one atomic unit of work.

    Parameters
    ----------
    app:
        Registered app alias (``'photo-ingest'`` or ``'photo-review'``).
    profile:
        Catalog profile ID (e.g. ``'photo-caption9.v1'``, ``'nomic-query.v1'``).
    priority:
        ``'interactive'``, ``'standard'``, or ``'background'``. Omit when ``parent`` is set
        so the child inherits dashboard edits on the parent workflow.
    parent:
        Optional parent workflow ID.
    timeout:
        Maximum seconds to wait for a grant.
    total:
        Work units in this lease (default 1).
    on_unavailable:
        - ``'raise'``: propagate scheduler errors (default for closed background profiles).
        - ``'bypass'``: log a warning and yield ``_NullLease(skipped=False)`` so caller runs
          directly (for ``outage=open`` interactive ``nomic-query.v1``).
        - ``'skip'``: yield ``_NullLease(skipped=True)`` so caller falls back to CPU
          (for ``photo-export.v1`` in ``GpuGate``).
    """
    if not is_enabled():
        yield _NullLease(skipped=False)
        return

    if on_unavailable not in ("raise", "bypass", "skip"):
        raise ValueError(f"Invalid on_unavailable={on_unavailable!r}")

    gs_client = _import_client_module()
    try:
        client = get_client(app)
    except Exception as err:  # noqa: BLE001
        if on_unavailable == "bypass":
            log.warning("gpu-scheduler client init failed for %s/%s (%s); running direct",
                        app, profile, type(err).__name__)
            yield _NullLease(skipped=False)
            return
        if on_unavailable == "skip":
            log.warning("gpu-scheduler client init failed for %s/%s (%s); skipping GPU",
                        app, profile, type(err).__name__)
            yield _NullLease(skipped=True)
            return
        raise

    step_key = key or str(uuid4())
    effective_priority = None if parent is not None else priority
    cm = client.lease(
        profile,
        key=step_key,
        parent=parent,
        priority=effective_priority,
        timeout=timeout,
        total=total,
    )
    try:
        raw = cm.__enter__()
    except Exception as err:  # noqa: BLE001
        if isinstance(err, gs_client.AcquireTimeout) and on_unavailable in ("bypass", "skip"):
            # Best-effort cancel the timed-out queued job so it does not linger on the dashboard.
            try:
                stale = client.submit(
                    profile,
                    key=step_key,
                    parent=parent,
                    priority=effective_priority,
                    total=total,
                )
                if stale["state"] in ("queued", "paused", "reserved"):
                    client.control(stale["id"], stale["rev"], "cancel")
            except Exception:  # noqa: BLE001
                pass
        if isinstance(err, gs_client.TerminalJobError) and getattr(err, "job", {}).get("state") == "cancelled":
            if on_unavailable == "raise":
                raise QueueCancelled("cancelled_in_scheduler") from err
        if on_unavailable == "bypass" and _is_unavailable_error(err, gs_client):
            log.warning("gpu-scheduler unavailable for %s/%s (%s); running direct",
                        app, profile, type(err).__name__)
            yield _NullLease(skipped=False)
            return
        if on_unavailable == "skip" and _is_unavailable_error(err, gs_client):
            log.info("gpu-scheduler busy/unavailable for %s/%s (%s); falling back to CPU",
                     app, profile, type(err).__name__)
            yield _NullLease(skipped=True)
            return
        raise

    handle = _LeaseHandle(raw)
    exc_info = (None, None, None)
    try:
        yield handle
    except BaseException:
        exc_info = sys.exc_info()
        if not handle._finished:
            err = exc_info[1]
            if isinstance(err, (KeyboardInterrupt, QueueCancelled)):
                outcome = "cancelled"
            else:
                outcome = "error"
            try:
                handle.finish(outcome=outcome, proof="unknown", done=handle._done)
            except Exception:  # noqa: BLE001
                pass
        raise
    finally:
        try:
            cm.__exit__(*exc_info)
        except gs_client.ReleaseUnconfirmed as err:
            log.warning("gpu-scheduler release unconfirmed for %s/%s: %s",
                        app, profile, type(err).__name__)
            if exc_info[0] is not None:
                pass  # preserve original caller exception


class Workflow:
    """Optional parent workflow for multi-item photo-ingest runs (run / embed / daysum / pets).

    When scheduling is off, every method is a no-op.
    When on, submits a ``kind='workflow'`` parent so the dashboard shows batch progress and
    lets the operator pause, resume, reprioritize, or cancel between photos/chunks.
    """

    def __init__(self, app: str, *, priority: str = "background", total: int = 1):
        self.app = app
        self.priority = priority
        self.total = max(1, int(total))
        self.id: str | None = None
        self._client = None
        self._done = 0
        self._failed = False
        self._sealed = False

    def __enter__(self) -> Workflow:
        if not is_enabled():
            return self
        self._client = get_client(self.app)
        job = self._client.submit(
            key=str(uuid4()),
            kind="workflow",
            priority=self.priority,
            total=self.total,
        )
        self.id = job["id"]
        return self

    def wait_if_paused(self, poll_interval: float = 1.0) -> None:
        """Honor dashboard pause/cancel between workflow items."""
        if self.id is None or self._client is None:
            return
        while True:
            st = self._client.status(self.id)
            state = st["state"]
            if state == "cancelled":
                raise QueueCancelled("workflow_cancelled")
            if state != "paused":
                return
            time.sleep(poll_interval)

    def advance(self, done: int) -> None:
        """Report monotone absolute progress on the parent workflow."""
        if self.id is None or self._client is None:
            return
        clamped = max(self._done, min(int(done), self.total))
        if clamped == self._done:
            return
        self._done = clamped
        try:
            self._client.progress(self.id, clamped)
        except Exception as err:  # noqa: BLE001
            log.warning("gpu-scheduler workflow progress update failed: %s", type(err).__name__)

    def mark_failed(self) -> None:
        self._failed = True

    def seal(self, outcome: str | None = None) -> None:
        if self._sealed or self.id is None or self._client is None:
            return
        self._sealed = True
        final = outcome or ("error" if self._failed else "ok")
        try:
            st = self._client.status(self.id)
            if st["state"] in ("open", "paused"):
                self._client.seal(self.id, st["rev"], final)
        except Exception as err:  # noqa: BLE001
            log.warning("gpu-scheduler workflow seal failed: %s", type(err).__name__)

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if exc_type is not None:
            self._failed = True
        self.seal()


def ollama_keep_alive(default: str) -> str | int:
    """In scheduled queue mode, keep the model loaded for a few minutes so the next photo skips the load.
    The scheduler unloads it before any job that needs the card begins (gpu_scheduler/clear.py)."""
    if not is_enabled():
        return default
    override = os.environ.get("PHOTO_CULL_SCHEDULED_KEEP_ALIVE", "").strip()
    if override:
        return 0 if override == "0" else override
    return SCHEDULED_KEEP_ALIVE
