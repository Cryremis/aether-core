from __future__ import annotations

import hashlib
import re
import unicodedata


def display_name(value: str) -> str:
    name = value.strip()
    if not name or len(name) > 64 or any(unicodedata.category(char) in {"Cc", "Cs"} for char in name):
        raise ValueError("名称须为 1–64 个可显示字符")
    return name


def skill_key(value: str) -> str:
    name = unicodedata.normalize("NFKC", value).strip()
    if re.fullmatch(r"[A-Za-z0-9_-]+", name):
        return name.lower()
    return name.casefold()


def legacy_skill_key(value: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]+", "-", value.strip()).strip("-").lower() or "custom-skill"


def skill_directory_name(value: str) -> str:
    reserved = re.fullmatch(r"con|prn|aux|nul|com[1-9]|lpt[1-9]", value, flags=re.IGNORECASE)
    if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value) and not reserved:
        return value
    digest = hashlib.sha256(skill_key(value).encode()).hexdigest()[:24]
    return f"skill-{digest}"
