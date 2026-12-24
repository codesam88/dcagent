import pytest

from dcagent import bot


@pytest.fixture(autouse=True)
def _clear_chat_list_cache():
    bot._CHAT_LIST_CACHE.clear()
    yield
    bot._CHAT_LIST_CACHE.clear()
