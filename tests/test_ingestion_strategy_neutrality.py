"""Isolated ingestion digests stay neutral, the combined selection rules change strategy."""
import importlib

import pytest

config = importlib.import_module("core.config")

BASELINE_DIGEST = "537f00bc6320bfc0f0ec720c04608896cf643d9669c0b3229b15f34e24f95e15"
CANDIDATE_DIGEST = "791acb752f4a8bb3bfe0fd7e606043024c26e118355f69d96926de319158d0ee"
BASELINE_FINGERPRINT = "23367c0cabf5"


def test_combined_selection_rules_use_their_own_strategy():
    digest = config._strategy_code_digest()
    assert digest not in {BASELINE_DIGEST, CANDIDATE_DIGEST}
    assert config._strategy_code_fingerprint() == digest[:12] != BASELINE_FINGERPRINT


@pytest.mark.parametrize("digest", [
    BASELINE_DIGEST,
    CANDIDATE_DIGEST,
])
def test_exact_audited_digest_maps_and_near_digest_does_not(monkeypatch, digest):
    monkeypatch.setattr(config, "_strategy_code_digest", lambda: digest)
    assert config._strategy_code_fingerprint() == BASELINE_FINGERPRINT
    near = digest[:-1] + ("0" if digest[-1] != "0" else "1")
    monkeypatch.setattr(config, "_strategy_code_digest", lambda: near)
    assert config._strategy_code_fingerprint() == near[:12]


def test_candidate_mapping_does_not_hide_prompt_threshold_routing_or_model_changes(
    tmp_path, monkeypatch,
):
    config_file = tmp_path / "config.yml"
    monkeypatch.setattr(config, "CONFIG_PATH", str(config_file))
    base = (
        "prompts:\n  default: Example\n"
        "threshold:\n  pass: 7.0\n"
        "llm:\n  model: first-model\n"
        "llm_routing:\n  stage1: [first]\n  stage2: [first]\n"
    )
    config_file.write_text(base, encoding="utf-8")
    original = config.load_config()["scoring_strategy_version"]
    for changed in (
        base.replace("Example", "Changed prompt"),
        base.replace("pass: 7.0", "pass: 8.5"),
        base.replace("first-model", "second-model"),
        base.replace("stage2: [first]", "stage2: [second]"),
    ):
        config_file.write_text(changed, encoding="utf-8")
        assert config.load_config()["scoring_strategy_version"] != original
