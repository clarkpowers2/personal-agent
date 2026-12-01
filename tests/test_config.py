import pytest

from src.config import ConfigError, load_config, mask_key


def _clean(monkeypatch, tmp_path):
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_MODEL", "MAX_STEPS", "WORKSPACE_DIR", "LOG_DIR"):
        monkeypatch.delenv(k, raising=False)
    return tmp_path / "empty.env"  # nonexistent env file: nothing gets loaded


def test_missing_key_raises_clear_error(monkeypatch, tmp_path):
    env = _clean(monkeypatch, tmp_path)
    with pytest.raises(ConfigError, match="ANTHROPIC_API_KEY"):
        load_config(env)


def test_defaults(monkeypatch, tmp_path):
    env = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-1234567890")
    cfg = load_config(env)
    assert cfg.model == "claude-sonnet-5-5"
    assert cfg.max_steps == 40


def test_key_never_in_repr(monkeypatch, tmp_path):
    env = _clean(monkeypatch, tmp_path)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-1234567890")
    cfg = load_config(env)
    assert "1234567890" not in repr(cfg)
    assert mask_key(cfg.api_key) == "sk-t****"
    assert "1234567890" not in cfg.redact("boom sk-test-1234567890 boom")
