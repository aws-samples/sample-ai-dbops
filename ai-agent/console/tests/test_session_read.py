import io
import json
import sys
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server


def test_console_uses_fixed_facade_when_export_is_available():
    backend = server.Backend.__new__(server.Backend)
    backend.session_read_fn = "owned-session-read"
    backend.lam = Mock()
    stream = io.BytesIO(b'{"status":"OK","thread_id":42,"is_blocking":false}')
    backend.lam.invoke.return_value = {"Payload": stream}
    backend.incident = Mock(side_effect=AssertionError("Facade must own the plan lookup"))
    result = backend.step_session("INC-1", "s1")
    assert result["status"] == "OK" and result["thread_id"] == 42
    args = backend.lam.invoke.call_args.kwargs
    assert args["FunctionName"] == "owned-session-read"
    assert json.loads(args["Payload"]) == {"incident_id": "INC-1", "step_id": "s1"}
    assert "ClientContext" not in args
    assert stream.closed


def test_facade_lambda_error_is_not_reported_as_a_missing_blocker():
    backend = server.Backend.__new__(server.Backend)
    backend.session_read_fn = "owned-session-read"
    backend.lam = Mock()
    backend.lam.invoke.return_value = {
        "Payload": io.BytesIO(b'{"errorMessage":"AccessDenied"}'),
        "FunctionError": "Unhandled",
    }
    assert backend.step_session("INC-1", "s1") == {"status": "ERROR", "error": "AccessDenied"}
