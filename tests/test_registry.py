from steerdeck.adapters import get_adapter, list_adapters
from steerdeck.adapters.base import SessionAdapter


def test_claude_adapter_registered() -> None:
    assert "claude-code" in list_adapters()
    adapter = get_adapter("claude-code")
    assert isinstance(adapter, SessionAdapter)
    assert adapter.name == "claude-code"


def test_cursor_and_generic_adapters_registered() -> None:
    assert "cursor" in list_adapters()
    assert "generic" in list_adapters()
    assert get_adapter("cursor").name == "cursor"
