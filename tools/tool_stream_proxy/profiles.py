"""Model capability profile loader shared with Runtime V2 policy.json."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

DEFAULT_POLICY_PATH = (
    Path(__file__).resolve().parents[2]
    / ".opencode"
    / "plugins"
    / "thinktank-runtime"
    / "policy.json"
)

DEFAULT_PROFILE: dict[str, Any] = {
    "execution_mode": "native",
    "tool_argument_streaming": "unknown",
    "long_content_transport": "native_tool_call",
    "dispatch_mode": "reference",
    "retry_buffered_timeout": True,
    "preserve_reasoning_content": True,
}


def load_model_profiles(policy_path: Path | str | None = None) -> dict[str, dict[str, Any]]:
    path = Path(policy_path) if policy_path is not None else DEFAULT_POLICY_PATH
    if not path.is_file():
        return {"default": dict(DEFAULT_PROFILE)}
    data = json.loads(path.read_text(encoding="utf-8"))
    raw = data.get("model_profiles")
    if not isinstance(raw, dict):
        return {"default": dict(DEFAULT_PROFILE)}
    profiles: dict[str, dict[str, Any]] = {}
    base = {**DEFAULT_PROFILE, **(raw.get("default") if isinstance(raw.get("default"), dict) else {})}
    profiles["default"] = base
    for key, val in raw.items():
        if key == "default" or not isinstance(val, dict):
            continue
        profiles[str(key)] = {**base, **val}
    return profiles


def resolve_model_profile(
    model: str | None,
    profiles: dict[str, dict[str, Any]],
    *,
    provider: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Resolve most specific profile: provider/model > model > default.

    If `model` itself already contains `provider/model`, both the full string and the
    bare model suffix are checked.
    """
    default_prof = dict(profiles.get("default", DEFAULT_PROFILE))
    if not model or not isinstance(model, str):
        return "default", default_prof
    m = model.strip()
    candidates: list[str] = []
    if provider and isinstance(provider, str) and provider.strip():
        p = provider.strip()
        bare = m.split("/", 1)[1] if "/" in m else m
        candidates.append(f"{p}/{bare}")
    candidates.append(m)
    if "/" in m:
        candidates.append(m.split("/", 1)[1])

    for key in candidates:
        if key in profiles and key != "default":
            return key, dict(profiles[key])
    return "default", default_prof


def should_translate_tools(profile: dict[str, Any]) -> bool:
    """True when the resolved profile opts into text-stream tool translation."""
    return (
        profile.get("tool_argument_streaming") == "buffered"
        and profile.get("long_content_transport") == "text_stream"
    )
