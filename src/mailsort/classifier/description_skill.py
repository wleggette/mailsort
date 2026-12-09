"""Folder-description generation with the folder-descriptions skill.

The skill text (``mailsort/skills/folder-descriptions/SKILL.md``) is the system
prompt; the evidence bundle from ``description_evidence`` and the task (which
folders to write, which descriptions are fixed) are the user message. The
reply is JSON constrained by a schema.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from importlib import resources

logger = logging.getLogger(__name__)

DEFAULT_DESCRIPTION_MODEL = "claude-opus-5-5"
SKILL_RESOURCE = ("skills", "folder-descriptions", "SKILL.md")

OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "descriptions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "folder_path": {"type": "string"},
                    "description": {"type": "string"},
                },
                "required": ["folder_path", "description"],
                "additionalProperties": False,
            },
        },
        "notes": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["descriptions", "notes"],
    "additionalProperties": False,
}


class DescriptionGenerationError(RuntimeError):
    pass


@dataclass
class GeneratedDescriptions:
    descriptions: dict[str, str]
    notes: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)


def load_skill_text() -> str:
    """Return the skill body with its YAML front matter removed."""
    path = resources.files("mailsort").joinpath(*SKILL_RESOURCE)
    text = path.read_text(encoding="utf-8")
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            text = text[end + 5:]
    return text.strip()


def build_task(target_paths: list[str], fixed: dict[str, str] | None) -> str:
    lines = ["Write a description for each of these folders:"]
    lines += [f"- {p}" for p in sorted(target_paths)]
    if fixed:
        lines += [
            "",
            "These folders keep their current descriptions. Do not return them; make the "
            "exclusions you write agree with them:",
        ]
        lines += [f"- {p}: {d}" for p, d in sorted(fixed.items())]
    return "\n".join(lines)


def generate_descriptions(
    *,
    evidence: str,
    target_paths: list[str],
    fixed: dict[str, str] | None = None,
    api_key: str = "",
    model: str = DEFAULT_DESCRIPTION_MODEL,
    client=None,
    skill_text: str | None = None,
) -> GeneratedDescriptions:
    """Ask the model for descriptions of *target_paths*, with all folders in view.

    *fixed* maps folders whose descriptions stay as they are to their text.
    Raises DescriptionGenerationError when the model refuses, is cut off, or
    returns nothing usable.
    """
    if client is None:
        import anthropic

        client = anthropic.Anthropic(api_key=api_key)
    system = skill_text if skill_text is not None else load_skill_text()
    user = (
        "<task>\n" + build_task(target_paths, fixed) + "\n</task>\n\n"
        "<evidence>\n" + evidence + "\n</evidence>"
    )

    with client.beta.messages.stream(
        model=model,
        max_tokens=64000,
        system=system,
        messages=[{"role": "user", "content": user}],
        thinking={"type": "adaptive"},
        output_config={
            "effort": "high",
            "format": {"type": "json_schema", "schema": OUTPUT_SCHEMA},
        },
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
    ) as stream:
        message = stream.get_final_message()

    if message.stop_reason == "refusal":
        raise DescriptionGenerationError("the model declined the request")
    if message.stop_reason == "max_tokens":
        raise DescriptionGenerationError("the reply was cut off at max_tokens")
    text = next((b.text for b in message.content if b.type == "text"), "")
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError) as e:
        raise DescriptionGenerationError(f"unparseable reply: {e}") from e

    wanted = set(target_paths)
    out: dict[str, str] = {}
    for item in data.get("descriptions", []):
        path = item.get("folder_path", "")
        desc = " ".join((item.get("description") or "").split())
        if path in wanted and desc:
            out[path] = desc
        elif path not in wanted:
            logger.info("Ignoring description for folder not requested: %s", path)
    if not out:
        raise DescriptionGenerationError("the reply contained no requested folder")
    return GeneratedDescriptions(
        descriptions=out,
        notes=[n for n in data.get("notes", []) if isinstance(n, str)],
        missing=sorted(wanted - set(out)),
    )
