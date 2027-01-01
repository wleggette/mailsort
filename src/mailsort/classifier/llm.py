"""LLM classifier: Anthropic API call with structured prompt and error handling."""

from __future__ import annotations

import json
import logging
import math
from typing import Optional

import anthropic

from mailsort import metrics
from mailsort.classifier.features import ContactInfo, redact_preview
from mailsort.config import ClassificationConfig
from mailsort.jmap.models import Classification, EmailFeatures

logger = logging.getLogger(__name__)

# The reasoning of a classification made from an answer with no content or the wrong types.
UNUSABLE_ANSWER = "unusable_answer"

CLASSIFICATION_PROMPT = """You are an email classifier. Given an email's metadata,
classify it into exactly one of the following folders. Respond with JSON only.

## Folder Hierarchy

{folder_descriptions}

## Email to Classify

From: {from_line}
Subject: {subject}
List-Id: {list_id}
Date: {received_at}
Preview: {preview}

## Response Format

Respond with ONLY a JSON object, no markdown, no explanation:
{{
  "folder": "<exact folder path from the list above>",
  "confidence": 0.92,
  "reasoning": "Chase bank transaction alert"
}}

Rules:
- "folder" must be an exact path from the list above
- "confidence" is 0.0 to 1.0 (1.0 = certain)
- If you're unsure, set confidence below 0.7
- If the email doesn't fit any folder well, use "INBOX" with low confidence
"""


def normalise_folder_path(path: str, valid_paths: set[str]) -> str | None:
    """Return the form of *path* that is in *valid_paths*, adding or dropping
    an ``INBOX/`` prefix if needed; None if neither form is valid."""
    if path in valid_paths:
        return path
    if path.startswith("INBOX/") and path[len("INBOX/"):] in valid_paths:
        return path[len("INBOX/"):]
    if f"INBOX/{path}" in valid_paths:
        return f"INBOX/{path}"
    return None


class LLMClassifier:
    """Classifies emails via Anthropic's API."""

    def __init__(
        self,
        api_key: str,
        config: ClassificationConfig,
        valid_folder_paths: set[str],
    ):
        self._client = anthropic.Anthropic(api_key=api_key)
        self._config = config
        self._valid_folder_paths = valid_folder_paths | {"INBOX"}

    def should_call(
        self,
        features: EmailFeatures,
        contacts: dict[str, ContactInfo],
    ) -> tuple[bool, Optional[str]]:
        """Check privacy gates before invoking the LLM."""
        skip_senders = getattr(self._config, "llm_skip_senders", None) or []
        if features.from_address in skip_senders:
            return False, "llm_skip_sender"

        skip_domains = getattr(self._config, "llm_skip_domains", None) or []
        if features.from_domain in skip_domains:
            return False, "llm_skip_domain"

        allow_contacts = getattr(self._config, "llm_allow_known_contacts", True)
        if features.from_address in contacts and not allow_contacts:
            return False, "llm_skip_known_contact"

        return True, None

    def classify(
        self,
        features: EmailFeatures,
        folder_descriptions: str,
        contact: Optional[ContactInfo] = None,
    ) -> Classification:
        """Call the LLM to classify an email. Returns a Classification (never raises)."""
        from_line = features.from_address
        if contact:
            from_line = f"{features.from_address} [known contact: \"{contact.label()}\"]"

        preview = features.preview[: self._config.llm_max_preview_chars]
        redact_patterns = getattr(self._config, "llm_redact_patterns", None) or []
        if redact_patterns:
            preview = redact_preview(preview, redact_patterns)

        use_preview = getattr(self._config, "llm_use_preview", True)
        if not use_preview:
            preview = "(preview disabled)"

        prompt = CLASSIFICATION_PROMPT.format(
            folder_descriptions=folder_descriptions,
            from_line=from_line,
            subject=features.subject,
            list_id=features.list_id or "(none)",
            received_at=str(features.received_at),
            preview=preview,
        )

        try:
            response = self._client.messages.create(
                model=self._config.llm_model,
                max_tokens=256,
                messages=[{"role": "user", "content": prompt}],
            )
        except Exception:
            logger.exception("Anthropic API call failed")
            metrics.PROCESS.ai_answered("failed")
            return Classification(
                folder_path="INBOX",
                confidence=0.0,
                source="llm",
                reasoning="api_error",
            )

        raw_text = getattr(response.content[0], "text", None) if response.content else None
        if raw_text is None:
            return self._unusable("it has no text")

        return self._parse_response(raw_text)

    @staticmethod
    def _unusable(reason: str) -> Classification:
        logger.warning("LLM answer cannot be used: %s", reason)
        metrics.PROCESS.ai_answered("unreadable")
        return Classification(
            folder_path="INBOX",
            confidence=0.0,
            source="llm",
            reasoning=UNUSABLE_ANSWER,
        )

    def _parse_response(self, raw_text: str) -> Classification:
        """Parse LLM JSON response with error handling and folder validation.

        Counts the answer as accepted, rejected or unreadable.
        """
        # Strip markdown code fences if present (LLM sometimes wraps in ```json...```)
        text = raw_text.strip()
        if text.startswith("```"):
            text = text.split("\n", 1)[-1]  # remove first line (```json)
            if text.endswith("```"):
                text = text[:-3]
            text = text.strip()

        try:
            result = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            logger.warning("LLM returned unparseable response: %.200s", raw_text)
            metrics.PROCESS.ai_answered("unreadable")
            return Classification(
                folder_path="INBOX",
                confidence=0.0,
                source="llm",
                reasoning="parse_error",
            )

        if not isinstance(result, dict):
            return self._unusable("it is not a JSON object")
        folder = result.get("folder", "INBOX")
        confidence = result.get("confidence", 0.0)
        if not isinstance(folder, str):
            return self._unusable("its folder is not text")
        try:
            confidence = float(confidence)  # the model may send a number as text
        except (TypeError, ValueError, OverflowError):
            return self._unusable("its confidence is not a number")
        if not math.isfinite(confidence):
            return self._unusable("its confidence is not a finite number")

        complete = "folder" in result and "confidence" in result
        folder = normalise_folder_path(folder, self._valid_folder_paths) or folder
        if folder not in self._valid_folder_paths:
            logger.warning("LLM returned unknown folder '%s', falling back to INBOX", folder)
            folder = "INBOX"
            confidence = 0.0
            outcome = "rejected"
        else:
            outcome = "accepted"
        metrics.PROCESS.ai_answered(outcome if complete else "unreadable")

        return Classification(
            folder_path=folder,
            confidence=confidence,
            source="llm",
            reasoning=result.get("reasoning", ""),
        )
