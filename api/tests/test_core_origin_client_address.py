"""The one client address of both apps (`core/origin.py`, #1266 item 17)."""

from starlette.requests import Request

from api.core.origin import client_address


def _request(forwarded: bytes | None, client: tuple[str, int] | None) -> Request:
    headers = [(b"x-forwarded-for", forwarded)] if forwarded is not None else []
    return Request({"type": "http", "headers": headers, "client": client})


def test_a_trusted_proxy_names_the_last_forwarded_client():
    request = _request(b"6.6.6.6, 10.0.0.1 , 203.0.113.7", ("10.9.0.2", 1))
    assert client_address(request, trust_proxy=True) == "203.0.113.7"


def test_an_untrusted_proxy_header_is_ignored():
    """In dev and test anyone can send the header: the socket's peer counts."""
    request = _request(b"203.0.113.7", ("10.9.0.2", 1))
    assert client_address(request, trust_proxy=False) == "10.9.0.2"


def test_no_header_and_no_peer_give_an_empty_address():
    assert client_address(_request(None, None), trust_proxy=True) == ""
    assert client_address(_request(b"", ("10.9.0.2", 1)), trust_proxy=True) == (
        "10.9.0.2"
    )
