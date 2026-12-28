"""Hermes registration for the logios backend."""
try:
    from .provider import LogiosProvider
except ImportError:  # Hermes path-load fallback
    from provider import LogiosProvider


def register(ctx) -> None:
    ctx.register_web_search_provider(LogiosProvider())
