"""The shared Redis client must not hang a request when Redis stops answering."""

from app.core import redis_client as rc


def test_shared_client_has_connect_and_socket_timeouts() -> None:
    kwargs = rc.redis_client.connection_pool.connection_kwargs
    assert kwargs["socket_connect_timeout"] == rc.REDIS_CONNECT_TIMEOUT
    assert kwargs["socket_timeout"] == rc.REDIS_SOCKET_TIMEOUT
    assert 0 < rc.REDIS_CONNECT_TIMEOUT <= rc.REDIS_SOCKET_TIMEOUT <= 10
