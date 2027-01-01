"""The Jellyfin item id is spliced into a URL that carries the API key, so path tricks must be refused."""
import pytest
from fastapi.testclient import TestClient

import server.main as main_mod


@pytest.fixture()
def client():
    with TestClient(main_mod.create_app(preload_stt=False)) as c:
        yield c


@pytest.mark.parametrize("bad", ["..%2FUsers%2Fme", "a%2Fb", "x.mp3", "id%3Fapi_key%3D1", "a%20b"])
@pytest.mark.parametrize("route", ["/api/music/art/", "/api/music/cache/"])
def test_dangerous_ids_are_rejected(client: TestClient, route: str, bad: str) -> None:
    assert client.get(route + bad).status_code in (400, 404, 422)
    assert client.get(route + bad).status_code != 200


def test_normal_ids_pass_validation(client: TestClient) -> None:
    # Real ids are 32 hex digits; whatever happens next (no Jellyfin here), it is not a 400.
    assert client.get("/api/music/art/0123456789abcdef0123456789abcdef").status_code != 400
