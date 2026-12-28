"""Local repeat and snapshot inheritance checks."""
import pytest
import repeat_sampling as sampling
from test_local_inference import setup, queue, verify, reply_text


@pytest.mark.parametrize("protocol", ["ollama", "chat-completions"])
def test_repeat_local(mock_model, monkeypatch, tmp_path, protocol):
    args = setup(mock_model, protocol, "api-key")
    args["api_key_env"] = "FIXTURE_LOOP_TOKEN"
    monkeypatch.setenv(args["api_key_env"], args.pop("api_key"))
    queue(mock_model, protocol)
    result = sampling._call_text(args, "fixture", tmp_path/"reply.txt", telemetry={})
    assert result == reply_text()
    sent, = mock_model.requests
    verify(sent, protocol, "api-key", False)


@pytest.mark.parametrize("field", ["local_protocol", "endpoint", "api_auth", "api_key_env", "model"])
def test_local_origin(mock_model, monkeypatch, field):
    original = setup(mock_model, "chat-completions", "none")
    monkeypatch.setattr(sampling.runner, "attempt_settings", lambda _: original)
    sampling.runner.verify_api_origin(dict(original), "fixture")
    with pytest.raises(ValueError, match="快照"):
        sampling.runner.verify_api_origin(dict(original, **{field:"changed"}), "fixture")
    assert not mock_model.requests
