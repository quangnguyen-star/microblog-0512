"""The one Gemini client of the feed and creator features: the platform card
fills in the bodies."""
from dataclasses import dataclass
from typing import Optional


class GeminiUnavailable(Exception):
    """No Gemini key is configured."""


class GeminiError(Exception):
    """A Gemini call failed. `outcome` is timeout, http_error, bad_body or
    bad_schema."""

    def __init__(self, outcome):
        super().__init__(outcome)
        self.outcome = outcome


@dataclass
class GeminiResult:
    text: str
    http_status: int
    prompt_tokens: Optional[int]
    output_tokens: Optional[int]


def gemini_enabled():
    """True when a Gemini key is configured."""
    raise NotImplementedError


def call(prompt, *, feature, user_id=None, json_mode=False, timeout=60,
         prompt_version=None):
    """Send `prompt` and return a GeminiResult. Raises GeminiUnavailable
    without a key and GeminiError otherwise."""
    raise NotImplementedError


def generate_json(prompt, validate, *, feature, user_id=None, timeout=60,
                  prompt_version=None, repair=True):
    """Call in JSON mode and return what `validate` makes of the answer;
    `validate` raises ValueError for a bad shape. One repair call is allowed
    before GeminiError('bad_schema')."""
    raise NotImplementedError
