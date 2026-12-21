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


@pytest.fixture(autouse=True)
def alinas_own_files_in_a_temporary_folder(monkeypatch, tmp_path):
    """The concept cache and Alina's memory of earlier classes are written
    by ordinary class code (end_session): never to the real data folder."""
    monkeypatch.setattr(config, "CONCEPTS_DIR", tmp_path / "concepts")
    monkeypatch.setattr(config, "MEMORY_DIR", tmp_path / "memory")
