"""Textual-free agent profile options shared by the TUI, gateway, and ACP."""
from __future__ import annotations

from typing import Any, Mapping


ProfileOption = dict[str, str]


def _normalize_profile_options(raw_options: object) -> list[ProfileOption]:
    if not isinstance(raw_options, list):
        return []

    options: list[ProfileOption] = []
    seen: set[str] = set()
    for raw_option in raw_options:
        if not isinstance(raw_option, Mapping):
            continue
        key = str(raw_option.get("key") or raw_option.get("value") or "").strip()
        if not key or key == "default" or key in seen:
            continue
        label = str(raw_option.get("label") or key).strip() or key
        options.append({"key": key, "label": label})
        seen.add(key)
    return options


def profile_menu_state_from_settings(
    payload: Mapping[str, Any] | None,
    *,
    current_profile: str | None = None,
) -> tuple[str, list[ProfileOption]]:
    if not isinstance(payload, Mapping):
        return "", []

    settings = payload.get("settings", payload)
    additional = payload.get("additional")

    selected_profile = str(current_profile or "").strip()
    if not selected_profile and isinstance(settings, Mapping):
        selected_profile = str(settings.get("agent_profile") or "").strip()

    raw_options = additional.get("agent_subdirs") if isinstance(additional, Mapping) else None
    options = _normalize_profile_options(raw_options)
    if selected_profile and selected_profile != "default" and selected_profile not in {
        option["key"] for option in options
    }:
        options.insert(0, {"key": selected_profile, "label": selected_profile})
    return selected_profile, options
