import json
import sys

import pytest

from app.services.agents.acp_adapter import _parse_agy_quota, create_agy_adapter


async def test_usage_groups_reset_and_cache(monkeypatch):
    adapter = create_agy_adapter(binary_getter=lambda: sys.executable)
    calls = []

    async def usage(args, **kwargs):
        calls.append(args)
        return 0, json.dumps({
            "status": "SUCCESS", "usage": {"total_tokens": 0},
            "command": {"name": "usage", "data": {"groups": [
                {"name": group, "buckets": [
                    {"window": "weekly", "remaining_fraction": 0.71, "reset_time": "2026-01-01T00:00:00Z"},
                    {"window": "5h", "remaining_fraction": n},
                ]} for group, n in (("Gemini Models", 0), ("Claude and GPT models", 1))
            ]}},
        })

    monkeypatch.setattr(adapter, "_run_cli", usage)
    quota = await adapter.get_quota()
    assert [w.used_percent for w in quota.windows] == [29, 100, 29, 0]
    assert quota.primary.resets_at == 1767225600
    assert quota.secondary.resets_at is None
    assert quota.windows[-1].group == "Claude and GPT models"
    assert quota.windows[1].label == "5 小时"
    assert (await adapter.get_quota()) == quota
    assert calls == [["usage", "--json"]]
    await adapter.get_quota(force_refresh=True)
    assert len(calls) == 2


def test_legacy_quota_supports_explicit_zero_and_milliseconds():
    result = _parse_agy_quota({"quotas": [
        {"label": "hour", "usedPercent": 0, "resetsAt": 1767225600000},
        {"remainingPercent": 10}, {"percentUsed": "42"},
    ]})
    assert [w.used_percent for w in result.windows] == [0, 90, 42]
    assert result.primary.resets_at == 1767225600


@pytest.mark.parametrize("bucket", [{}, {"remaining_fraction": -1}, {"remaining_fraction": 1.1},
                                    {"usedPercent": "NaN"}, {"window": "weekly"}])
def test_missing_or_invalid_data_is_not_success(bucket):
    quota = _parse_agy_quota({"buckets": [bucket]})
    assert quota.error and not quota.summary and not quota.windows and not quota.primary
