from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from app.core.url_safety import (
    UnsafeStreamURLError,
    resolve_camera_stream_target,
    validate_camera_stream_url,
)
from app.tasks.vision import fetch_camera_frame


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "/app/.env",
        "C:\\Windows\\win.ini",
        "./secret.txt",
        "file:///etc/passwd",
        "ftp://example.com/cam.jpg",
        "gopher://127.0.0.1:6379/_INFO",
        "http://user:pass@example.com/cam.jpg",
        "http://example.com/cam.jpg\r\nX-Injected: 1",
        "http://example.com/bad path.jpg",
        "http://example.com\\@127.0.0.1/frame.jpg",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::ffff:169.254.169.254]/latest/meta-data/",
        "http://[::1]:8080/frame.jpg",
        "http://10.0.0.1/frame.jpg",
        "http://172.16.0.5/frame.jpg",
        "http://192.168.1.10/frame.jpg",
        "http://0.0.0.0/frame.jpg",
        "http://100.64.0.1/frame.jpg",
        "http://198.18.0.1/frame.jpg",
        "http://192.0.0.1/frame.jpg",
        "http://[2002:a9fe:a9fe::1]/frame.jpg",
        "http://2130706433/frame.jpg",
        "http://2852039166/latest/meta-data/",
        "http://127.1/frame.jpg",
        "http://0x7f000001/frame.jpg",
        "http://0177.0.0.1/frame.jpg",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://service.local/frame.jpg",
    ],
)
def test_validate_camera_stream_url_rejects_unsafe_urls(bad_url: str):
    with pytest.raises(UnsafeStreamURLError):
        validate_camera_stream_url(bad_url, allowed_internal_hosts=["mock_camera"])


def test_validate_camera_stream_url_blocks_loopback_and_enforces_host_port_allowlist():
    with pytest.raises(UnsafeStreamURLError):
        validate_camera_stream_url(
            "http://127.0.0.1:8081/frame.jpg", allowed_internal_hosts=[]
        )
    with pytest.raises(UnsafeStreamURLError):
        validate_camera_stream_url(
            "http://localhost:8081/frame.jpg", allowed_internal_hosts=[]
        )
    # host:port entry allows ONLY port 8081 and blocks port 8000
    assert (
        validate_camera_stream_url(
            "http://127.0.0.1:8081/frame.jpg",
            allowed_internal_hosts=["127.0.0.1:8081"],
        )
        == "http://127.0.0.1:8081/frame.jpg"
    )
    with pytest.raises(UnsafeStreamURLError):
        validate_camera_stream_url(
            "http://127.0.0.1:8000/api/v1/projects",
            allowed_internal_hosts=["127.0.0.1:8081"],
        )


def test_validate_camera_stream_url_allows_allowlisted_and_public_urls():
    assert (
        validate_camera_stream_url(
            "http://mock_camera:8081/api/camera/1/frame",
            allowed_internal_hosts=["mock_camera"],
        )
        == "http://mock_camera:8081/api/camera/1/frame"
    )
    assert (
        validate_camera_stream_url(
            "https://8.8.8.8/frame.jpg", allowed_internal_hosts=[]
        )
        == "https://8.8.8.8/frame.jpg"
    )
    assert (
        validate_camera_stream_url(
            "https://cameras.example.com/site-1/frame.jpg",
            allowed_internal_hosts=[],
            resolve_dns=False,
        )
        == "https://cameras.example.com/site-1/frame.jpg"
    )


@pytest.mark.parametrize(
    "resolved_ip",
    ["127.0.0.1", "169.254.169.254", "10.0.0.42", "100.64.0.5", "::1", "2002:a9fe:a9fe::1"],
)
def test_validate_camera_stream_url_blocks_dns_resolving_to_private_ip(resolved_ip: str):
    fake_addrinfo = [(0, 0, 0, "", (resolved_ip, 80))]
    with patch("app.core.url_safety.socket.getaddrinfo", return_value=fake_addrinfo):
        with pytest.raises(UnsafeStreamURLError):
            validate_camera_stream_url(
                "http://rebind.attacker.example/frame.jpg",
                allowed_internal_hosts=[],
                resolve_dns=True,
            )


def test_resolve_camera_stream_target_pins_public_dns_ip_to_prevent_rebinding():
    fake_addrinfo = [(0, 0, 0, "", ("93.184.216.34", 443))]
    with patch("app.core.url_safety.socket.getaddrinfo", return_value=fake_addrinfo):
        target = resolve_camera_stream_target(
            "https://cam.public-site.example:8443/live.jpg?token=1",
            allowed_internal_hosts=[],
        )

    assert target.request_url == "https://93.184.216.34:8443/live.jpg?token=1"
    assert target.host_header == "cam.public-site.example:8443"
    assert target.sni_hostname == "cam.public-site.example"


async def test_fetch_camera_frame_blocks_local_file_lfi(tmp_path: Path):
    secret_file = tmp_path / "secret.env"
    secret_file.write_text("JWT_SECRET_KEY=top-secret", encoding="utf-8")
    target_path = tmp_path / "stolen.jpg"

    async with httpx.AsyncClient() as client:
        ok = await fetch_camera_frame(client, str(secret_file), str(target_path))

    assert ok is False
    assert not target_path.exists()


async def test_fetch_camera_frame_blocks_http_redirects(tmp_path: Path):
    target_path = tmp_path / "redirect.jpg"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "mock_camera":
            return httpx.Response(
                302,
                headers={"Location": "http://169.254.169.254/latest/meta-data/"},
            )
        raise AssertionError("Redirect target must never be requested!")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        ok = await fetch_camera_frame(
            client, "http://mock_camera:8081/cam1", str(target_path)
        )

    assert ok is False
    assert not target_path.exists()


async def test_fetch_camera_frame_aborts_stream_early_on_oversized_response(tmp_path: Path):
    target_path = tmp_path / "huge.jpg"
    chunks_yielded = 0

    class InfiniteLikeStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            nonlocal chunks_yielded
            chunk = b"x" * (1024 * 1024)  # 1 MiB
            for _ in range(100):  # 100 MiB total if not aborted early
                chunks_yielded += 1
                yield chunk

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=InfiniteLikeStream())

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        ok = await fetch_camera_frame(
            client, "http://mock_camera:8081/cam1", str(target_path)
        )

    assert ok is False
    assert not target_path.exists()
    # Must stop right at the 16th MiB chunk, well before reading all 100 MiB
    assert chunks_yielded <= 17


async def test_fetch_camera_frame_pins_dns_and_sends_host_header(tmp_path: Path):
    target_path = tmp_path / "pinned.jpg"
    jpeg_bytes = b"\xff\xd8\xff\xe0pinned-jpeg"
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["host"] = request.headers.get("host")
        seen["sni"] = request.extensions.get("sni_hostname")
        return httpx.Response(200, content=jpeg_bytes)

    fake_addrinfo = [(0, 0, 0, "", ("93.184.216.34", 443))]
    transport = httpx.MockTransport(handler)
    with patch("app.core.url_safety.socket.getaddrinfo", return_value=fake_addrinfo):
        async with httpx.AsyncClient(transport=transport) as client:
            ok = await fetch_camera_frame(
                client, "https://cam.public.example/frame.jpg", str(target_path)
            )

    assert ok is True
    assert seen["url"] == "https://93.184.216.34/frame.jpg"
    assert seen["host"] == "cam.public.example"
    assert seen["sni"] == "cam.public.example"
    assert target_path.read_bytes() == jpeg_bytes


async def test_fetch_camera_frame_saves_valid_allowlisted_frame(tmp_path: Path):
    target_path = tmp_path / "ok.jpg"
    jpeg_bytes = b"\xff\xd8\xff\xe0fake-jpeg-data"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=jpeg_bytes)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        ok = await fetch_camera_frame(
            client, "http://mock_camera:8081/cam1", str(target_path)
        )

    assert ok is True
    assert target_path.read_bytes() == jpeg_bytes
