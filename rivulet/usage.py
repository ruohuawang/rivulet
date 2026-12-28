"""Normalize provider-reported token usage without inventing missing counters."""
from __future__ import annotations


def _count(*values):
    for value in values:
        if type(value) is int and value >= 0:
            return value
    return None


def normalize_usage(raw: dict | None) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    pd = raw.get("prompt_tokens_details") or raw.get("input_tokens_details") or {}
    cd = raw.get("completion_tokens_details") or raw.get("output_tokens_details") or {}
    pd = pd if isinstance(pd, dict) else {}
    cd = cd if isinstance(cd, dict) else {}
    inp = _count(raw.get("prompt_tokens"), raw.get("input_tokens"))
    out = _count(raw.get("completion_tokens"), raw.get("output_tokens"))
    hit = _count(raw.get("cache_hit_tokens"), raw.get("prompt_cache_hit_tokens"), pd.get("cached_tokens"))
    miss = _count(raw.get("cache_miss_tokens"), raw.get("prompt_cache_miss_tokens"))
    write = _count(raw.get("cache_write_tokens"), pd.get("cache_write_tokens"), raw.get("cache_creation_input_tokens"))
    if inp is None and hit is not None and miss is not None:
        inp = hit + miss
    if inp is not None and hit is not None and hit > inp:
        hit = None
    if inp is not None and miss is not None and miss > inp:
        miss = None
    # Cache writes are a separate input category when explicitly reported.
    if miss is None and inp is not None and hit is not None:
        if write is None:
            miss = inp - hit
        elif hit + write <= inp:
            miss = inp - hit - write
    total = _count(raw.get("total_tokens"))
    if total is None and inp is not None and out is not None:
        total = inp + out
    return {k: v for k, v in {
        "prompt_tokens": inp, "completion_tokens": out, "total_tokens": total,
        "cache_hit_tokens": hit, "cache_miss_tokens": miss,
        "cache_write_tokens": write, "reasoning_tokens": _count(raw.get("reasoning_tokens"), cd.get("reasoning_tokens")),
    }.items() if v is not None}


class UsageAccumulator:
    """Sum calls only when every call reports the corresponding counter."""
    def __init__(self):
        self.calls = []

    def add(self, raw):
        self.calls.append(normalize_usage(raw))

    def result(self):
        if not self.calls:
            return {}
        keys = set.intersection(*(set(call) for call in self.calls))
        return {key: sum(call[key] for call in self.calls) for key in keys}
