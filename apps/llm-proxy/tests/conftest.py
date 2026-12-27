import pytest

from llm_proxy import telemetry


@pytest.fixture(autouse=True)
def _telemetry_only_in_tmp(monkeypatch, tmp_path_factory):
    """Tests never write to a real telemetry database: any DB outside pytest's tmp dir fails."""
    base = str(tmp_path_factory.getbasetemp())
    original = telemetry.Telemetry.__post_init__

    def guarded(self):
        assert str(self.db).startswith(base), f"test tried to use a real telemetry DB: {self.db}"
        original(self)

    monkeypatch.setattr(telemetry.Telemetry, "__post_init__", guarded)
