"""Local transparent OpenAI-compatible text-tool streaming proxy for buffered models."""
from .profiles import load_model_profiles, resolve_model_profile
from .protocol import (
    IncompleteToolCallError,
    StreamTranslator,
    build_protocol_system_prompt,
    transform_request_body,
)

__all__ = [
    "IncompleteToolCallError",
    "StreamTranslator",
    "build_protocol_system_prompt",
    "load_model_profiles",
    "resolve_model_profile",
    "transform_request_body",
]
