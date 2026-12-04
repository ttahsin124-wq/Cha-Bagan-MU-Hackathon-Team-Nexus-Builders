import pytest


@pytest.fixture(autouse=True)
def rules_only(monkeypatch):
    """Tests never call a real model, even when .env holds NVIDIA_API_KEY; a test that wants one passes a reasoner."""
    monkeypatch.setenv("REASONING_ADAPTER", "rules")
