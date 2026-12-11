"""Search and install local translation / multilingual LLM models (Ollama & Hugging Face GGUF).

Pure Python standard library only. Strictly validates model identifiers and only
contacts loopback ``127.0.0.1`` for Ollama pulls (``POST /api/pull``) and HTTPS
``huggingface.co`` for opt-in GGUF search queries.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import plugin_ai  # noqa: E402

DEFAULT_OLLAMA_PORT = 11434
_OLLAMA_SIMPLE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}(?::[A-Za-z0-9][A-Za-z0-9._-]{0,63})?$")
_OLLAMA_NS_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}/[a-z0-9][a-z0-9._-]{0,63}(?::[A-Za-z0-9][A-Za-z0-9._-]{0,63})?$")
_HF_MODEL_RE = re.compile(r"^hf\.co/[A-Za-z0-9][A-Za-z0-9._-]{0,63}/[A-Za-z0-9][A-Za-z0-9._-]{0,95}(?::[A-Za-z0-9][A-Za-z0-9._-]{0,63})?$")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_MAX_QUERY_CHARS = 160
_MAX_PULL_LINE_BYTES = 64 * 1024
_MAX_PULL_TOTAL_BYTES = 16 * 1024 * 1024
_MAX_PULL_LINES = 200_000
_MAX_PULL_SECONDS = 1800.0


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


def _clean_text(value: str, max_chars: int = 120) -> str:
    return _CTRL_RE.sub("", value).strip()[:max_chars]


@dataclass(frozen=True)
class TranslationModelSpec:
    id: str
    label: str
    description: str
    size_label: str
    source: str = "ollama"


TRANSLATION_MODEL_CATALOG: tuple[TranslationModelSpec, ...] = (
    TranslationModelSpec(
        id="translategemma:4b",
        label="TranslateGemma 4B",
        description="Dedicated 55-language translation model (fast, recommended)",
        size_label="3.3 GB",
    ),
    TranslationModelSpec(
        id="translategemma:12b",
        label="TranslateGemma 12B",
        description="Dedicated 55-language translation model (higher accuracy)",
        size_label="8.1 GB",
    ),
    TranslationModelSpec(
        id="gemma3:4b",
        label="Gemma 3 4B",
        description="Compact multilingual model for fast live captions",
        size_label="3.3 GB",
    ),
    TranslationModelSpec(
        id="qwen2.5:7b",
        label="Qwen 2.5 7B",
        description="Strong European & Asian language translation",
        size_label="4.7 GB",
    ),
    TranslationModelSpec(
        id="qwen3:8b",
        label="Qwen 3 8B",
        description="High-quality multilingual translation & context",
        size_label="5.2 GB",
    ),
    TranslationModelSpec(
        id="aya-expanse:8b",
        label="Aya Expanse 8B",
        description="Specialized multilingual model (23+ languages)",
        size_label="5.1 GB",
    ),
)


@dataclass(frozen=True)
class TranslationModelPullProgress:
    status: str
    fraction: float | None = None


def is_valid_translation_model_id(model_id: str) -> bool:
    """Validate an Ollama library name (``model[:tag]`` or ``namespace/model[:tag]``)
    or Hugging Face GGUF reference (``hf.co/owner/repo[:quant]``), capped at 128 chars
    (matching ``plugin_ai``'s helper ID limit).

    Explicitly rejects arbitrary third-party registries (e.g. ``evil.com/model`` or
    ``localhost:5000/model``).
    """
    trimmed = (model_id or "").strip()
    if not trimmed or len(trimmed) > 128 or ".." in trimmed:
        return False
    return bool(
        _OLLAMA_SIMPLE_RE.match(trimmed)
        or _OLLAMA_NS_RE.match(trimmed)
        or _HF_MODEL_RE.match(trimmed)
    )


def search_translation_models(
    query: str,
    *,
    include_huggingface: bool = True,
    timeout: float = 8.0,
) -> list[TranslationModelSpec]:
    """Search curated Ollama translation models and optionally Hugging Face GGUF models."""
    q = _clean_text(query or "", _MAX_QUERY_CHARS)
    q_lower = q.lower()
    out: list[TranslationModelSpec] = []
    seen: set[str] = set()

    for spec in TRANSLATION_MODEL_CATALOG:
        if (
            not q_lower
            or q_lower in spec.id.lower()
            or q_lower in spec.label.lower()
            or q_lower in spec.description.lower()
        ):
            key = spec.id.lower()
            if key not in seen:
                seen.add(key)
                out.append(spec)

    if q and include_huggingface:
        params = urllib.parse.urlencode(
            {
                "search": q,
                "filter": "gguf",
                "sort": "downloads",
                "direction": "-1",
                "limit": "8",
            }
        )
        url = f"https://huggingface.co/api/models?{params}"
        req = urllib.request.Request(
            url,
            headers={"Accept": "application/json", "User-Agent": "Omarchy-Audio-Atlas/1.0"},
        )
        opener = urllib.request.build_opener(_NoRedirect())
        try:
            with opener.open(req, timeout=timeout) as resp:
                if getattr(resp, "status", 200) == 200:
                    raw = resp.read(512 * 1024).decode("utf-8", "replace")
                    decoded = json.loads(raw)
                    if isinstance(decoded, list):
                        for item in decoded:
                            if not isinstance(item, dict):
                                continue
                            repo_id = _clean_text(str(item.get("id") or ""), 140)
                            if not repo_id or "/" not in repo_id:
                                continue
                            pull_id = f"hf.co/{repo_id}"
                            if not is_valid_translation_model_id(pull_id):
                                continue
                            key = pull_id.lower()
                            if key in seen:
                                continue
                            seen.add(key)
                            downloads = item.get("downloads")
                            if isinstance(downloads, int) and downloads > 0:
                                dl_text = (
                                    f"{downloads / 1000:.1f}k downloads"
                                    if downloads >= 1000
                                    else f"{downloads} downloads"
                                )
                            else:
                                dl_text = "Hugging Face GGUF"
                            out.append(
                                TranslationModelSpec(
                                    id=pull_id,
                                    label=_clean_text(repo_id.split("/")[-1], 80),
                                    description=_clean_text(f"{repo_id} · {dl_text}", 140),
                                    size_label="GGUF",
                                    source="huggingface",
                                )
                            )
        except (OSError, urllib.error.URLError, ValueError):
            pass

    if q and is_valid_translation_model_id(q) and q.lower() not in seen:
        out.insert(
            0,
            TranslationModelSpec(
                id=q,
                label=q,
                description="Pull directly from Ollama / Hugging Face",
                size_label="Custom",
                source="ollama",
            ),
        )

    return out


def pull_ollama_translation_model(
    model_id: str,
    *,
    ollama_port: int = DEFAULT_OLLAMA_PORT,
    on_progress: Callable[[TranslationModelPullProgress], None] | None = None,
    cancel: threading.Event | Callable[[], bool] | None = None,
    timeout: float = 30.0,
    max_duration: float = _MAX_PULL_SECONDS,
    check_peer: Callable[[Any, int], None] | None = None,
) -> None:
    """Pull ``model_id`` into loopback Ollama (``127.0.0.1:<ollama_port>``) with NDJSON progress.

    Verifies the connected loopback socket owner via ``plugin_ai.check_peer`` before sending
    any bytes, interrupts the active socket immediately on ``cancel``, enforces an overall
    deadline and cumulative response budget, and requires Ollama's terminal ``status: "success"``.
    """
    clean_id = (model_id or "").strip()
    if not is_valid_translation_model_id(clean_id):
        raise ValueError(f"Invalid model identifier: {model_id!r}")
    port = int(ollama_port)
    if not (0 < port < 65536):
        raise ValueError(f"Invalid loopback port: {ollama_port!r}")

    def _is_cancelled() -> bool:
        if cancel is None:
            return False
        if isinstance(cancel, threading.Event):
            return cancel.is_set()
        return bool(cancel())

    peer_checker = plugin_ai.check_peer if check_peer is None else check_peer
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    done = threading.Event()
    deadline = time.monotonic() + max(1.0, float(max_duration))
    sock_lock = threading.Lock()
    active_sock: list[socket.socket | None] = [None]

    def _close_sock() -> None:
        with sock_lock:
            sock = active_sock[0] or conn.sock
        if sock is None:
            return
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass

    def _watch_cancel() -> None:
        while not done.is_set():
            if _is_cancelled() or time.monotonic() >= deadline:
                _close_sock()
                return
            if isinstance(cancel, threading.Event):
                cancel.wait(0.1)
            else:
                done.wait(0.1)

    watcher = threading.Thread(target=_watch_cancel, daemon=True)
    watcher.start()
    try:
        if _is_cancelled():
            raise RuntimeError("Install cancelled.")
        conn.connect()
        with sock_lock:
            active_sock[0] = conn.sock
        if peer_checker is not None:
            peer_checker(conn.sock, port)
        if _is_cancelled():
            raise RuntimeError("Install cancelled.")
        payload = json.dumps({"name": clean_id, "stream": True}).encode("utf-8")
        conn.request(
            "POST",
            "/api/pull",
            body=payload,
            headers={"Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        if resp.status != 200:
            err_body = _clean_text(resp.read(4096).decode("utf-8", "replace"), 200)
            raise RuntimeError(f"Ollama pull failed (HTTP {resp.status}): {err_body}")

        lines_seen = 0
        total_bytes = 0
        saw_success = False
        while True:
            if _is_cancelled():
                raise RuntimeError("Install cancelled.")
            if time.monotonic() >= deadline:
                raise RuntimeError("Ollama pull timed out.")
            if lines_seen >= _MAX_PULL_LINES or total_bytes >= _MAX_PULL_TOTAL_BYTES:
                raise RuntimeError("Ollama pull exceeded response limit.")
            raw_line = resp.readline(_MAX_PULL_LINE_BYTES + 1)
            if not raw_line:
                break
            lines_seen += 1
            total_bytes += len(raw_line)
            if len(raw_line) > _MAX_PULL_LINE_BYTES:
                raise RuntimeError("Ollama returned an unexpectedly large response line.")
            line = raw_line.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except ValueError:
                continue
            if not isinstance(parsed, dict):
                continue
            err = parsed.get("error")
            if isinstance(err, str) and err.strip():
                raise RuntimeError(_clean_text(err, 200))
            status = _clean_text(str(parsed.get("status") or ""), 120)
            if status.lower() == "success":
                saw_success = True
            completed = parsed.get("completed")
            total = parsed.get("total")
            frac: float | None = None
            if (
                isinstance(completed, (int, float))
                and isinstance(total, (int, float))
                and total > 0
            ):
                frac = max(0.0, min(1.0, float(completed) / float(total)))
            if status and on_progress is not None:
                on_progress(TranslationModelPullProgress(status=status, fraction=frac))

        if _is_cancelled():
            raise RuntimeError("Install cancelled.")
        if not saw_success:
            raise RuntimeError("Ollama pull ended before completion.")
        if on_progress is not None:
            on_progress(TranslationModelPullProgress(status="Installed", fraction=1.0))
    except OSError as exc:
        if _is_cancelled():
            raise RuntimeError("Install cancelled.") from exc
        if time.monotonic() >= deadline:
            raise RuntimeError("Ollama pull timed out.") from exc
        raise RuntimeError(
            f"Ollama is not running on 127.0.0.1:{port}. "
            "Start Ollama first to install local translation models."
        ) from exc
    finally:
        done.set()
        conn.close()
