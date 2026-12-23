"""Model metadata lookups (pricing, capabilities, provider discounts).

Model data now lives on ``bots.foundation.models.Model``. ``MODEL_REGISTRY``
and ``get_model_info`` are kept for existing callers and are derived from that
enum, so there is a single place to add or change a model.
"""

from typing import Any, Dict, Optional

from bots.foundation.models import Model

# Derived view: {model_id: info_dict}. "Latest" shortcuts are excluded because
# they have no fixed pricing until resolved to a concrete model.
MODEL_REGISTRY: Dict[str, Dict[str, Any]] = {m.value: m.get_info() for m in Model if not m.is_latest_shortcut}

# Provider-specific discount configurations
PROVIDER_DISCOUNTS = {
    "anthropic": {
        "cache_discount": 0.90,  # 90% savings on cached tokens
        # Newer models charge less for cache reads: 0.05x input for Opus and Sonnet 5.5 and 5.6,
        # 0.025x for Fable and Mythos 5.1 and 5.2:
        # platform.claude.com/docs/en/about-claude/pricing, Dec 2026.
        "cache_discount_by_prefix": {
            "claude-opus-5-5": 0.95,
            "claude-opus-5-6": 0.95,
            "claude-sonnet-5-5": 0.95,
            "claude-sonnet-5-6": 0.95,
            "claude-fable-5-1": 0.975,
            "claude-fable-5-2": 0.975,
            "claude-mythos-5-1": 0.975,
            "claude-mythos-5-2": 0.975,
        },
        "batch_discount": 0.50,  # 50% on both input and output
        "cache_creation_premium": 1.25,  # 25% premium for cache creation (5-minute cache)
        "cache_creation_1h_premium": 2.0,  # 1-hour cache writes cost twice the input price
    },
    "openai": {
        "cache_discount": 0.50,  # 50% savings on cached input tokens
        "batch_discount": 0.50,  # 50% on both input and output
    },
    "google": {
        # Gemini 2.5 and later: cached tokens cost 10% of the input price (e.g.
        # gemini-2.5-flash-lite $0.01 vs $0.10, gemini-3-flash-preview $0.05 vs $0.50):
        # ai.google.dev/gemini-api/docs/pricing, Dec 2026.
        "cache_discount": 0.90,
        # Gemini 2.0 and 1.5 were priced at 25% of input for cache reads (e.g. gemini-2.0-flash
        # $0.025 vs $0.10). The current page no longer lists them, so this keeps their rate.
        "cache_discount_by_prefix": {"gemini-1.": 0.75, "gemini-2.0": 0.75},
        "batch_discount": 0.50,  # 50% on both input and output
    },
}


def get_cache_discount(provider: str, model: str) -> float:
    """Fraction saved on cache reads for a model (0.90 = cache reads cost 10% of input).

    Uses the provider's ``cache_discount`` unless a ``cache_discount_by_prefix`` entry
    matches the model ID; the longest matching prefix wins.

    Args:
        provider: Provider name (anthropic, openai, google)
        model: Model ID

    Returns:
        float: The discount; 0.9 if the provider is unknown.
    """
    discounts = PROVIDER_DISCOUNTS.get(provider, {})
    by_prefix = discounts.get("cache_discount_by_prefix", {})
    matches = [prefix for prefix in by_prefix if model.startswith(prefix)]
    if matches:
        return by_prefix[max(matches, key=len)]
    return discounts.get("cache_discount", 0.9)


def get_model_info(model: str) -> Optional[Dict[str, Any]]:
    """Get complete information for a model by name.

    Args:
        model: Model ID string or Model member

    Returns:
        Dictionary with model information, or None if not found
    """
    if isinstance(model, Model):
        model = model.value
    return MODEL_REGISTRY.get(model)


def get_provider_discounts(provider: str) -> Dict[str, float]:
    """Get discount configuration for a provider.

    Args:
        provider: Provider name (anthropic, openai, google)

    Returns:
        Dictionary with discount configurations
    """
    return PROVIDER_DISCOUNTS.get(provider, {})
