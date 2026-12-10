import pytest


@pytest.mark.filterwarnings("ignore:.*found in sys.modules:RuntimeWarning")   # the module is already imported
def test_the_setup_command_runs_the_module_the_app_uses(monkeypatch):
    """python -m backend.model_setup must approve the download on the same module the embedding model reads;
    a second __main__ copy of the module would leave that approval unset."""
    import runpy
    from backend import model_setup
    ran = []
    monkeypatch.setattr(model_setup, "main", lambda: ran.append("app module"))
    runpy.run_module("backend.model_setup", run_name="__main__")
    assert ran == ["app module"]
