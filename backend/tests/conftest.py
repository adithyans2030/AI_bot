"""Shared test setup.

The app defaults to CONTROLLER_MODE="agent", which consults an LLM. Tests
must never depend on a live model, so every test runs in "rules" mode
unless it opts in to agent mode itself (test_controller.py does, with the
LLM call replaced by a stub).
"""
import pytest

from app import config


@pytest.fixture(autouse=True)
def rules_mode_by_default(monkeypatch):
    monkeypatch.setattr(config, "CONTROLLER_MODE", "rules")


class _NoLiveModel:
    """Stands in for the model client: every call fails as if the model
    were unreachable. Tests that need replies install their own fake."""

    def __getattr__(self, name):
        raise ConnectionError("Tests never call a live model.")


@pytest.fixture(autouse=True)
def no_live_model(monkeypatch):
    from app import question_gen, slide_vision

    monkeypatch.setattr(question_gen, "get_client", lambda: _NoLiveModel())
    monkeypatch.setattr(slide_vision, "get_client", lambda: _NoLiveModel())
