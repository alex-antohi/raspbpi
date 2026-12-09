import json

import aiohttp
import pytest

from raspbpi.core import ModuleState
from raspbpi.modules.tidynook import TidyNookModule

INDEX = """<!doctype html><html><head><title>Tidy Nook</title><link rel="stylesheet" href="style.css" /></head>
<body><div id="links"></div>
  <script src="app.js"></script>
</body></html>"""


@pytest.fixture
async def nook(make_manager, tmp_path):
    app = tmp_path / "tidy-nook"
    (app / "public").mkdir(parents=True)
    (app / "public" / "index.html").write_text(INDEX)
    (app / "public" / "app.js").write_text("console.log('app');")
    (app / "public" / "style.css").write_text("body{}")
    (tmp_path / "secret.txt").write_text("nope")
    manager = make_manager({"tidynook": {"app_dir": str(app), "port": 0, "host": "127.0.0.1"}})
    module = manager.add_module(TidyNookModule)
    await manager.start("tidynook")
    (module.music / "chill").mkdir()
    (module.music / "chill" / "song one.mp3").write_bytes(b"ID3" + bytes(range(256)) * 40)
    (module.music / "notes.txt").write_text("not audio")
    base = f"http://127.0.0.1:{module.port}"
    async with aiohttp.ClientSession() as session:
        yield module, session, base
    await manager.shutdown()


async def test_page_gets_person_picker_and_manifest(nook):
    module, s, base = nook
    async with s.get(base + "/") as r:
        html = await r.text()
    assert '<script src="/_nook/user.js"></script>' in html and 'src="app.js"' not in html
    assert 'rel="manifest"' in html
    async with s.get(base + "/_nook/user.js") as r:
        js = await r.text()
    assert '["Alice", "Bob"]' in js and 'app.src = "app.js"' in js
    async with s.get(base + "/_nook/manifest.webmanifest") as r:
        manifest = await r.json(content_type=None)
    assert manifest["name"] == "Tidy Nook" and manifest["display"] == "standalone"
    for icon in manifest["icons"]:
        async with s.get(base + icon["src"]) as r:
            assert r.status == 200, icon["src"]
    async with s.get(base + "/app.js") as r:
        assert "console.log" in await r.text()
    async with s.get(base + "/%2e%2e/secret.txt") as r:
        assert r.status in (403, 404)
    assert module.status()["users"] == "Alice, Bob"


async def test_each_person_has_their_own_data(nook):
    module, s, base = nook
    async with s.get(base + "/api/data") as r:
        assert r.status == 400  # nobody picked yet
    alice, bob = {"nook_user": "alice"}, {"nook_user": "bob"}
    async with s.get(base + "/api/data", cookies=alice) as r:
        assert await r.json() is None  # fresh start
    async with s.put(base + "/api/data", data=json.dumps({"links": [{"name": "GitHub"}]}), cookies=alice) as r:
        assert r.status == 200
    async with s.put(base + "/api/data", data=json.dumps({"links": [{"name": "GitHub"}, {"name": "Mail"}]}), cookies=alice) as r:
        assert r.status == 200
    async with s.get(base + "/api/data", cookies=alice) as r:
        assert len((await r.json())["links"]) == 2
    async with s.get(base + "/api/data", cookies=bob) as r:
        assert await r.json() is None  # Bob doesn't see Alice's nook
    assert (module.data_dir / "users" / "alice.json.bak").exists()
    async with s.put(base + "/api/data", data="{not json", cookies=bob) as r:
        assert r.status == 400
    async with s.get(base + "/api/data", cookies={"nook_user": "mallory"}) as r:
        assert r.status == 400


async def test_music_folder(nook):
    module, s, base = nook
    async with s.get(base + "/api/music") as r:
        assert await r.json() == ["chill/song one.mp3"]
    async with s.get(base + "/music/chill/song%20one.mp3", headers={"Range": "bytes=0-9"}) as r:
        assert r.status == 206 and len(await r.read()) == 10
    async with s.get(base + "/music/notes.txt") as r:
        assert r.status == 404
    async with s.get(base + "/music/..%2f..%2fsecret.txt") as r:
        assert r.status in (403, 404)
    async with s.get(base + "/api/oembed?url=https://evil.example/x") as r:
        assert r.status == 400


async def test_waits_for_setup_without_the_app(make_manager, tmp_path):
    manager = make_manager({"tidynook": {"app_dir": str(tmp_path / "missing"), "port": 0}})
    module = manager.add_module(TidyNookModule)
    await manager.start_enabled()
    assert module.state is ModuleState.FAILED and "install.sh" in module.error
    assert list(manager.alerts.history) == []  # not a real failure: no phone alert
