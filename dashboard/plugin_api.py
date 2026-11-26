"""Claude subscription plan limits for the desktop status bar.

Mounted at ``/api/plugins/claude-quota/`` (declared as ``api`` in
``dashboard/manifest.json``). The desktop half reaches the single endpoint
through ``ctx.rest('/limits')``.

The data comes from the ``claude-subscription-directsdk-experimental`` provider
plugin: its ``directsdk_setup.fetch_usage()`` sends Claude Code's own
``get_usage`` control request (zero inference, no tokens spent) and returns the
``rate_limits`` body Claude Code itself renders under ``/usage``. That is the
same call the provider's ``fetch_account_usage`` hook makes for ``/usage`` in
chat, so the chip and ``/usage`` read one source. The OAuth token never leaves
Claude Code: neither this module nor the provider plugin reads it.

If the provider module does not expose ``fetch_usage`` (a renamed internal),
we fall back to the public ``fetch_account_usage`` hook, which yields the same
windows without the extra fields (severity, per-surface breakdown).

Every fetch spawns one short-lived ``claude`` process (~1 s), so the cache and
the single-flight lock below are what keep a refetch storm from becoming a
process storm.
"""

from __future__ import annotations

import sys
import threading
import time
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import APIRouter

router = APIRouter()

PROVIDER = "claude-subscription-directsdk-experimental"

#: The windows move a few percent per turn at most; one probe a minute is well
#: inside that, and several surfaces opening at once cost one ``claude`` spawn.
CACHE_TTL_S = 60.0

#: After a failed probe, wait this long before spawning another one.
BACKOFF_S = 30.0

#: Claude Code's own ``get_usage`` deadline. Core's ``/usage`` hook allows 10 s.
PROBE_TIMEOUT_S = 8

#: ``limits[].kind`` -> label. Model-scoped limits read "<model> week"; any
#: other kind keeps its raw name so a new limit still shows up.
KIND_LABELS = {"session": "Session (5h)", "weekly_all": "Week (all models)"}

#: The older top-level windows, for a body without ``limits`` (0..1 or 0..100).
LEGACY_WINDOWS = (
    ("five_hour", "session", "Session (5h)"),
    ("seven_day", "weekly_all", "Week (all models)"),
    ("seven_day_opus", "weekly_opus", "Opus week"),
    ("seven_day_sonnet", "weekly_sonnet", "Sonnet week"),
)

_cache_lock = threading.Lock()
_cache: dict[str, Any] = {"at": 0.0, "payload": None}

#: Held for the whole probe, so concurrent requests wait for one result
#: instead of each spawning ``claude``.
_fetch_lock = threading.Lock()

_backoff_lock = threading.Lock()
_backoff_until = 0.0


def _num(value: Any) -> Optional[float]:
    """A real finite number, or None. Rejects bools so callers can do arithmetic."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if value == value and abs(value) != float("inf") else None


def _pct(value: Any, *, fraction: bool = False) -> Optional[float]:
    """A 0-100 percent. ``fraction``: legacy ``utilization`` may arrive as 0..1."""
    n = _num(value)
    if n is None:
        return None
    if fraction and 0 < n <= 1.0 and not float(n).is_integer():
        n *= 100.0
    return max(0.0, min(100.0, n))


def _iso(value: Any) -> Optional[str]:
    """Normalise a timestamp to ISO-8601 UTC, or None when it does not parse."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        text = text[:-1] + "+00:00" if text.endswith("Z") else text
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _note_backoff(seconds: float) -> None:
    global _backoff_until
    with _backoff_lock:
        _backoff_until = max(_backoff_until, time.monotonic() + seconds)


def _backoff_remaining() -> float:
    with _backoff_lock:
        return max(0.0, _backoff_until - time.monotonic())


# ---------------------------------------------------------------------------
# Upstream: the provider plugin's zero-inference get_usage probe.
# ---------------------------------------------------------------------------


def _provider() -> tuple[Any, Any]:
    """(profile, its directsdk_setup module) — either may be None."""
    try:
        from providers import get_provider_profile

        profile = get_provider_profile(PROVIDER)
    except Exception:
        return None, None
    if profile is None:
        return None, None
    module = sys.modules.get(type(profile).__module__)
    setup = getattr(module, "_directsdk_setup", None) if module is not None else None
    return profile, setup if callable(getattr(setup, "fetch_usage", None)) else None


def _windows_from_snapshot(snapshot: Any) -> list[dict]:
    """Public-hook fallback: ``AccountUsageSnapshot.windows`` -> our window rows."""
    rows = []
    for window in getattr(snapshot, "windows", ()) or ():
        label = str(getattr(window, "label", "") or "")
        kind = {"Current session": "session", "Current week": "weekly_all"}.get(label, label)
        rows.append({
            "kind": kind,
            "label": KIND_LABELS.get(kind, label or "unknown"),
            "used_pct": _pct(getattr(window, "used_percent", None)),
            "resets_at": _iso(getattr(window, "reset_at", None)),
            "severity": None,
            "active": None,
        })
    return rows


def _fetch() -> tuple[Optional[dict], Optional[list], Optional[str], str]:
    """One probe. Returns (rate_limits body, fallback windows, error, source)."""
    profile, setup = _provider()
    if profile is None:
        return None, None, f"provider plugin '{PROVIDER}' is not loaded", "none"
    if setup is not None:
        try:
            limits, reason = setup.fetch_usage(timeout=PROBE_TIMEOUT_S)
        except Exception as exc:
            return None, None, f"get_usage raised {type(exc).__name__}", "claude_code_get_usage"
        if isinstance(limits, dict):
            return limits, None, None, "claude_code_get_usage"
        return None, None, reason or "Claude Code returned no plan limits", "claude_code_get_usage"
    try:
        snapshot = profile.fetch_account_usage()
    except Exception as exc:
        return None, None, f"provider hook raised {type(exc).__name__}", "fetch_account_usage"
    if snapshot is None:
        return None, None, "provider hook returned nothing", "fetch_account_usage"
    reason = getattr(snapshot, "unavailable_reason", None)
    windows = _windows_from_snapshot(snapshot)
    if not windows:
        return None, None, reason or "provider hook returned no windows", "fetch_account_usage"
    return None, windows, None, "fetch_account_usage"


# ---------------------------------------------------------------------------
# Normalisation: rate_limits body -> the flat payload the chip renders.
# ---------------------------------------------------------------------------


def _windows(body: dict) -> list[dict]:
    limits = body.get("limits")
    limits = [e for e in limits if isinstance(e, dict)] if isinstance(limits, list) else []
    rows: list[dict] = []
    for entry in limits:
        kind = entry.get("kind") if isinstance(entry.get("kind"), str) else ""
        scope = entry.get("scope") if isinstance(entry.get("scope"), dict) else {}
        model = scope.get("model") if isinstance(scope.get("model"), dict) else {}
        name = model.get("display_name") if isinstance(model.get("display_name"), str) else ""
        label = KIND_LABELS.get(kind) or (f"{name} week" if name else kind or "unknown")
        rows.append({
            "kind": kind or label,
            "label": label,
            "used_pct": _pct(entry.get("percent")),
            "resets_at": _iso(entry.get("resets_at")),
            "severity": entry.get("severity") if isinstance(entry.get("severity"), str) else None,
            "active": entry.get("is_active") if isinstance(entry.get("is_active"), bool) else None,
        })
    if not rows:
        for key, kind, label in LEGACY_WINDOWS:
            window = body.get(key)
            if not isinstance(window, dict):
                continue
            used = _pct(window.get("utilization"), fraction=True)
            if used is None:
                continue
            rows.append({"kind": kind, "label": label, "used_pct": used,
                         "resets_at": _iso(window.get("resets_at")), "severity": None, "active": None})
    # Model-scoped weekly limits that only appear under `model_scoped`.
    shown = {r["label"] for r in rows}
    for entry in body.get("model_scoped") if isinstance(body.get("model_scoped"), list) else ():
        if not isinstance(entry, dict):
            continue
        name = entry.get("display_name")
        if isinstance(name, str) and name and f"{name} week" not in shown:
            rows.append({"kind": f"weekly_{name.lower()}", "label": f"{name} week",
                         "used_pct": _pct(entry.get("utilization")),
                         "resets_at": _iso(entry.get("resets_at")), "severity": None, "active": None})
    return rows


def _locked(body: dict) -> Optional[str]:
    """A window's ``locked_reason`` — set once a limit has actually been hit."""
    for key in ("five_hour", "seven_day", "seven_day_opus", "seven_day_sonnet"):
        window = body.get(key)
        reason = window.get("locked_reason") if isinstance(window, dict) else None
        if isinstance(reason, str) and reason:
            return reason
    return None


def _extra_usage(body: dict) -> Optional[dict]:
    extra = body.get("extra_usage")
    if not isinstance(extra, dict):
        return None
    return {
        "enabled": bool(extra.get("is_enabled")),
        "used": _num(extra.get("used_credits")),
        "limit": _num(extra.get("monthly_limit")),
        "currency": extra.get("currency") or "USD",
        "disabled_reason": extra.get("disabled_reason") if isinstance(extra.get("disabled_reason"), str) else None,
        "spend_limit_reached": bool(extra.get("spend_limit_reached")),
    }


def _breakdown(body: dict) -> list[dict]:
    """This week's share by surface (Claude Code / Chats / Cowork / Other)."""
    block = body.get("seven_day_breakdown") if isinstance(body.get("seven_day_breakdown"), dict) else {}
    rows = block.get("rows") if isinstance(block.get("rows"), list) else []
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        share = _pct(row.get("percent"))
        if share is None:
            continue
        out.append({"name": row.get("display_name") or row.get("key") or "?", "share_pct": share,
                    "pct_of_limit": _pct(row.get("percent_of_limit"))})
    return out


def _pick(windows: list[dict], kind: str) -> Optional[dict]:
    return next((w for w in windows if w["kind"] == kind), None)


def _normalize(body: Optional[dict], fallback_windows: Optional[list], source: str) -> dict:
    windows = _windows(body) if body is not None else list(fallback_windows or [])
    session, week = _pick(windows, "session"), _pick(windows, "weekly_all")
    used = [w["used_pct"] for w in windows if w["used_pct"] is not None]
    return {
        "available": bool(windows),
        "source": source,
        "windows": windows,
        "session": session,
        "week": week,
        "max_used_pct": max(used) if used else None,
        "locked_reason": _locked(body) if body is not None else None,
        "extra_usage": _extra_usage(body) if body is not None else None,
        "breakdown": _breakdown(body) if body is not None else [],
        "error": None if windows else "no limit windows in the response",
    }


def _limits_payload(force: bool) -> dict:
    """Current plan limits; the last good snapshot (``stale: true``) on failure."""
    with _cache_lock:
        cached = _cache["payload"]
        fresh = cached is not None and (time.monotonic() - _cache["at"]) < CACHE_TTL_S
    if fresh and not force:
        return cached | {"stale": False, "cached": True}

    with _fetch_lock:
        # Another request may have refreshed the cache while we waited.
        with _cache_lock:
            cached = _cache["payload"]
            fresh = cached is not None and (time.monotonic() - _cache["at"]) < CACHE_TTL_S
        if fresh:
            return cached | {"stale": False, "cached": True}

        cooling = _backoff_remaining()
        if cooling > 0 and not force:
            error = f"last probe failed — retrying in {int(cooling) + 1}s"
        else:
            body, fallback, error, source = _fetch()
            if body is not None or fallback:
                payload = _normalize(body, fallback, source) | {"fetched_at": _now_iso()}
                if payload["available"]:
                    with _cache_lock:
                        _cache.update({"at": time.monotonic(), "payload": payload})
                    return payload | {"stale": False, "cached": False}
                error = payload["error"]
            _note_backoff(BACKOFF_S)

    if cached is not None:
        return cached | {"stale": True, "cached": True, "error": error}
    return {"available": False, "stale": False, "cached": False,
            "error": error or "no plan limits", "fetched_at": _now_iso()}


@router.get("/limits")
def get_limits(force: bool = False) -> dict:
    """Claude plan-limit windows (session, weekly, model-scoped) plus extra usage."""
    return _limits_payload(force)
