import json

import pytest
from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

from raspbpi.core.web import WebServer
from raspbpi.modules.groceries import GroceriesModule, parse_catalog, plan_step

CSV = """Item,Category,Amount,Price per unit (RON),Total (RON)
Water (after 18.96 discount),Drinks,24 bottles,3.00 /bottle,72.00
Milk 3.5%,Dairy,7 L,7.59 /L,53.13
Eggs,Dairy & eggs,2 cartons (10 pcs),18.99 /carton,37.98
Pumpkin,Vegetables,1.928 kg,1.99 /kg,3.84
Canned tomatoes,Canned,1.6 kg (4 x 400 g),19.97 /kg,31.96
Flour,Baking,2 kg,3.09 /kg,6.18
Cashews raw + roasted,Nuts,1 kg raw + 1 pack roasted,mixed,89.74
Cat food,Pet,170 g (2 x 85 g),15.88 /kg,2.70
Toilet paper,Non-food,8 rolls,2.44 /roll,19.49
Vitamin C,Supplements,4 bottles x 60 caps,28.27 /bottle (60 caps),113.08
TOTAL ALL,,,,430.10
"""


@pytest.mark.parametrize(
    "amount, step, usual",
    [
        ("24 bottles", "1 bottle", 24),
        ("7 L", "1 L", 7),
        ("1 L", "1 L", 1),
        ("2 cartons (10 pcs)", "1 carton", 2),
        ("2 kg", "1 kg", 2),
        ("1.928 kg", "1.928 kg", 1),
        ("95 g", "95 g", 1),
        ("1.6 kg (4 x 400 g)", "1 × 400 g", 4),
        ("170 g (2 x 85 g)", "1 × 85 g", 2),
        ("8 pcs", "8 pcs", 1),
        ("8 rolls", "8 rolls", 1),
        ("1 pcs (30 m)", "1 pcs (30 m)", 1),
        ("4 bottles x 60 caps", "1 bottle (60 caps)", 4),
        ("1 kg raw + 1 pack roasted", "1 kg raw + 1 pack roasted", 1),
        ("", "1 ×", 1),
    ],
)
def test_plan_step(amount, step, usual):
    assert plan_step(amount) == (step, usual)


def test_parse_catalog_basics():
    cat = parse_catalog(CSV)
    assert cat.currency == "RON" and not cat.warnings
    assert len(cat.items) == 10  # TOTAL row skipped
    by = {i.id: i for i in cat.items}
    assert by["water"].step_price == 3.0 and by["water"].usual == 24  # "(after … discount)" not in the id
    assert round(by["canned-tomatoes"].step_price, 2) == 7.99
    assert round(sum(i.step_price * i.usual for i in cat.items), 2) == 430.10


def test_parse_catalog_excel_style_and_errors():
    # Romanian Excel: semicolons, decimal commas, BOM, a broken row, duplicate names
    text = "﻿Produs;Categorie;Cantitate;Pret unitar;Total (EUR)\nLapte;Lactate;2 L;7,59 /L;15,18\nLapte;Lactate;1 L;8,00 /L;8,00\nPaine;Panificatie;1 buc;;n/a\n"
    cat = parse_catalog(text)
    assert cat.currency == "EUR"
    assert [(i.id, i.total, i.usual) for i in cat.items] == [("lapte", 15.18, 2), ("lapte-2", 8.0, 1)]
    assert "line 4" in cat.warnings[0]
    with pytest.raises(ValueError, match="missing column"):
        parse_catalog("Name,Category\nMilk,Dairy\n")
    with pytest.raises(ValueError, match="empty"):
        parse_catalog("  \n")


@pytest.fixture
async def client(make_manager):
    manager = make_manager({"groceries": {"enabled": True}})
    module = manager.add_module(GroceriesModule)
    await manager.start("groceries")
    c = TestClient(TestServer(WebServer(manager, {"token": "t"}).build_app()))
    await c.start_server()
    c.module, c.manager = module, manager
    yield c
    await c.close()
    await manager.shutdown()


AUTH = {"Authorization": "Bearer t"}


async def post(client, path, body):
    r = await client.post(f"/api/m/groceries/{path}", headers=AUTH, json=body)
    assert r.status == 200, await r.text()
    return await r.json()


async def test_upload_pick_and_totals(client):
    r = await client.get("/api/m/groceries/catalog", headers=AUTH)
    assert (await r.json())["items"] == []

    r = await client.post("/api/m/groceries/catalog?name=groceries.csv", headers={**AUTH, "Content-Type": "text/csv"}, data=CSV.encode())
    up = await r.json()
    assert up["items"] == 10 and up["warnings"] == []

    cat = await (await client.get("/api/m/groceries/catalog", headers=AUTH)).json()
    assert cat["categories"][0] == "Drinks" and cat["csv_total"] == 430.10 and cat["source_name"] == "groceries.csv"

    await post(client, "list/add", {"id": "milk-3-5", "delta": 1})
    lst = await post(client, "list/add", {"id": "milk-3-5", "delta": 1})
    assert lst["items"]["milk-3-5"]["qty"] == 2 and lst["total"] == 15.18
    lst = await post(client, "list/set", {"id": "water", "qty": 6})
    assert lst["total"] == 33.18 and lst["count"] == 2
    lst = await post(client, "list/add", {"id": "water", "delta": -10})  # clamps at 0 and drops it
    assert "water" not in lst["items"] and lst["count"] == 1

    lst = await post(client, "list/check", {"id": "milk-3-5", "checked": True})
    assert lst["remaining"] == 0.0 and lst["total"] == 15.18
    text = await (await client.get("/api/m/groceries/list.txt", headers=AUTH)).text()
    assert "[x] Milk 3.5%: 2 × 1 L = 15.18" in text

    lst = await post(client, "list/usual", {})
    assert lst["count"] == 10 and lst["total"] == 430.10
    lst = await post(client, "list/clear", {"scope": "all"})
    assert lst["count"] == 0

    r = await client.post("/api/m/groceries/list/add", headers=AUTH, json={"id": "nope"})
    assert r.status == 404
    r = await client.post("/api/m/groceries/catalog", headers={**AUTH, "Content-Type": "text/csv"}, data=b"Name\nfoo\n")
    assert r.status == 400 and "missing column" in (await r.json())["error"]


async def test_list_survives_restart_and_reupload(client):
    await client.post("/api/m/groceries/catalog", headers={**AUTH, "Content-Type": "text/csv"}, data=CSV.encode())
    await post(client, "list/set", {"id": "flour", "qty": 3})
    await post(client, "list/set", {"id": "pumpkin", "qty": 1})
    await post(client, "list/check", {"id": "pumpkin", "checked": True})

    await client.manager.restart("groceries")
    lst = client.module.list_payload()
    assert lst["items"]["flour"]["qty"] == 3 and lst["items"]["pumpkin"]["checked"] is True

    # new price list: flour got cheaper, pumpkin is gone
    new_csv = "Item,Category,Amount,Price per unit (RON),Total (RON)\nFlour,Baking,2 kg,2.50 /kg,5.00\nRice,Grains,1 kg,8.00 /kg,8.00\n"
    form = FormData()
    form.add_field("file", new_csv.encode(), filename="prices-dec.csv", content_type="text/csv")
    r = await client.post("/api/m/groceries/catalog", headers=AUTH, data=form)
    assert (await r.json())["items"] == 2
    lst = client.module.list_payload()
    assert list(lst["items"]) == ["flour"] and lst["total"] == 7.5
    saved = json.loads((client.module.data_dir / "list.json").read_text())
    assert list(saved["items"]) == ["flour"]
    assert len(client.module.history()) == 1  # the old CSV, for "undo"

    r = await client.get("/api/m/groceries/catalog.csv", headers=AUTH)
    assert r.status == 200 and "Rice" in await r.text()
    assert "prices-dec.csv" in r.headers["Content-Disposition"]
    assert client.module.status()["list_total"] == "7.50 RON"


# ----------------------------------------------------------------- budget
import datetime as dt  # noqa: E402

from raspbpi.modules.groceries import budget_numbers, next_payday, payday_in  # noqa: E402


@pytest.mark.parametrize(
    "year, month, expected",
    [
        (2026, 11, dt.date(2026, 11, 6)),  # Friday: as is
        (2026, 6, dt.date(2026, 6, 5)),  # Saturday -> Friday 5th
        (2026, 9, dt.date(2026, 9, 4)),  # Sunday -> Friday 4th
        (2026, 12, dt.date(2026, 12, 4)),  # Sunday -> Friday 4th
        (2027, 2, dt.date(2027, 2, 5)),  # Saturday -> Friday 5th
    ],
)
def test_payday_moves_to_friday_before_weekend(year, month, expected):
    assert payday_in(year, month, 6) == expected


def test_next_payday_edges():
    assert next_payday(dt.date(2026, 11, 15), 6) == dt.date(2026, 12, 4)
    assert next_payday(dt.date(2026, 11, 6), 6) == dt.date(2026, 12, 4)  # payday itself: count to the next one
    assert next_payday(dt.date(2026, 11, 5), 6) == dt.date(2026, 11, 6)
    assert next_payday(dt.date(2026, 12, 20), 6) == dt.date(2027, 1, 6)  # across the new year
    assert payday_in(2027, 2, 31) == dt.date(2027, 2, 26)  # 31st -> Feb 28 (Sunday) -> Friday 26th
    assert payday_in(2026, 9, 6, weekend="after") == dt.date(2026, 9, 7)
    assert payday_in(2026, 9, 6, weekend="none") == dt.date(2026, 9, 6)


def test_budget_numbers():
    assert budget_numbers(1500, 1106.17, 19) == {"left": 393.83, "per_day": 20.73, "per_week": 145.1}
    assert budget_numbers(100, 130, 10) == {"left": -30.0, "per_day": 0.0, "per_week": 0.0}  # over budget
    assert budget_numbers(100, 40, 3)["per_week"] == 60.0  # less than a week left: everything that's left
    assert budget_numbers(None, 40, 3) == {"left": None, "per_day": None, "per_week": None}


async def test_budget_api(client):
    await client.post("/api/m/groceries/catalog", headers={**AUTH, "Content-Type": "text/csv"}, data=CSV.encode())
    lst = await post(client, "list/set", {"id": "water", "qty": 10})  # 30.00
    assert lst["budget"]["budget"] is None and lst["budget"]["payday"] == 6

    lst = await post(client, "budget", {"budget": "500,50", "payday": 10})
    b = lst["budget"]
    assert b["budget"] == 500.5 and b["payday"] == 10 and b["left"] == 470.5 and b["spent"] == 30.0
    assert b["days_left"] >= 1 and b["per_day"] == round(470.5 / b["days_left"], 2)
    assert dt.date.fromisoformat(b["next_payday"]) > dt.date.today()

    r = await client.post("/api/m/groceries/budget", headers=AUTH, json={"payday": 40})
    assert r.status == 400
    r = await client.post("/api/m/groceries/budget", headers=AUTH, json={"budget": "lots"})
    assert r.status == 400

    await client.manager.restart("groceries")  # remembered
    b = await (await client.get("/api/m/groceries/budget", headers=AUTH)).json()
    assert b["budget"] == 500.5 and b["payday"] == 10

    b = (await post(client, "budget", {"budget": None}))["budget"]
    assert b["budget"] is None and b["left"] is None and b["payday"] == 10


async def test_edits_are_saved_in_the_csv(client):
    await client.post("/api/m/groceries/catalog", headers={**AUTH, "Content-Type": "text/csv"}, data=CSV.encode())
    await post(client, "list/set", {"id": "milk-3-5", "qty": 2})
    await post(client, "list/set", {"id": "flour", "qty": 1})

    # rename: the CSV changes, the item stays on the shopping list
    r = await post(client, "items/edit", {"id": "milk-3-5", "name": "Lapte Zuzu"})
    new_id = r["item"]["id"]
    lst = client.module.list_payload()
    assert lst["items"][new_id]["qty"] == 2 and "milk-3-5" not in lst["items"]
    csv_text = await (await client.get("/api/m/groceries/catalog.csv", headers=AUTH)).text()
    assert "Lapte Zuzu,Dairy,7 L" in csv_text and "Milk 3.5%" not in csv_text

    # price change recomputes the per-unit column
    await post(client, "items/edit", {"id": "flour", "total": "8,00"})
    flour = client.module._items_by_id()["flour"]
    assert flour.total == 8.0 and flour.step_price == 4.0 and flour.unit_price.startswith("4.00")

    # delete + add your own
    await post(client, "items/delete", {"id": "flour"})
    assert "flour" not in client.module.list_payload()["items"]
    added = await post(client, "items/add", {"name": " Pâine  de casă ", "category": "Brutărie", "amount": "1 buc", "total": "7,50", "qty": 2})
    own = added["item"]
    assert own["name"] == "Pâine de casă" and own["step_price"] == 7.5
    assert client.module.list_payload()["items"][own["id"]]["line_total"] == 15.0
    r = await client.post("/api/m/groceries/items/add", headers=AUTH, json={"name": "  "})
    assert r.status == 400

    # it's all in the file: survives a restart, and reads back in Excel (BOM, diacritics)
    await client.manager.restart("groceries")
    raw = (client.module.data_dir / "catalog.csv").read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf") and "Pâine de casă,Brutărie,1 buc".encode() in raw
    cat = await (await client.get("/api/m/groceries/catalog", headers=AUTH)).json()
    assert "Brutărie" in cat["categories"] and cat["undo"] >= 4

    # undo steps back one change at a time
    await post(client, "items/undo", {})
    names = {i.name for i in client.module.items()}
    assert "Pâine de casă" not in names and "Flour" not in names
    await post(client, "items/undo", {})
    assert "Flour" in {i.name for i in client.module.items()}


async def test_old_edits_json_is_moved_into_the_csv(client):
    await client.post("/api/m/groceries/catalog", headers={**AUTH, "Content-Type": "text/csv"}, data=CSV.encode())
    d = client.module.data_dir
    (d / "edits.json").write_text(json.dumps({
        "names": {"eggs": "Ouă"}, "deleted": ["flour"],
        "custom": [{"id": "custom-ab12", "name": "Pâine", "category": "Brutărie", "price": 6.5, "amount": ""}],
    }))
    (d / "list.json").write_text(json.dumps({"items": {"custom-ab12": {"qty": 3}, "eggs": {"qty": 1}}}))
    await client.manager.restart("groceries")
    names = {i.name: i.id for i in client.module.items()}
    assert "Ouă" in names and "Flour" not in names and "Pâine" in names
    lst = client.module.list_payload()
    assert lst["items"][names["Pâine"]]["qty"] == 3 and lst["items"][names["Ouă"]]["qty"] == 1
    assert not (d / "edits.json").exists()


RECEIPT_TEXT = """MEGA IMAGE SRL
C.1.F. R06719278
BON FISCAL
2.000 BUC x 3.49
LAPTE ZUZU 1.5% 1L 6.98 B
PAINE FELIATA 5006 5.49
0.856 KG x 12.99
ROSII CHERRY 1114
REDUCERE -1.00
FAINA ALBA 000 2KG 7.49 B
SUBTOTAL 30.08
TOTAL 30.08
CARD 30.08
"""


def test_parse_receipt_layouts():
    from raspbpi.modules._receipt import parse_receipt

    r = parse_receipt(RECEIPT_TEXT)
    got = [(l.pretty_name, l.amount, l.total) for l in r.lines]
    assert got == [
        ("Lapte zuzu 1.5% 1L", "2 buc", 6.98),
        ("Paine feliata 500g", "1 buc", 5.49),
        ("Rosii cherry", "0.856 kg", 10.12),  # price unreadable: qty x unit price, minus the discount
        ("Faina alba 000 2kg", "1 buc", 7.49),
    ]
    assert r.sum == r.total == 30.08

    lidl = parse_receipt("Banane 6,98 B\n0,998 kg x 6,99\nIaurt grecesc 8,49 B\nPret redus -1,50 A\nTOTAL 13,97\n")
    assert [(l.name, l.amount, l.total) for l in lidl.lines] == [("Banane", "0.998 kg", 6.98), ("Iaurt grecesc", "1 buc", 6.99)]
    assert lidl.total == 13.97


async def test_receipt_apply_adds_and_updates(client):
    await client.post("/api/m/groceries/catalog", headers={**AUTH, "Content-Type": "text/csv"}, data=CSV.encode())
    rows = [
        {"receipt_name": "FAINA ALBA 2KG", "name": "Faina alba 2kg", "amount": "2 kg", "total": 7.49, "match": "flour"},
        {"receipt_name": "PAINE FELIATA", "name": "Pâine feliată", "amount": "1 buc", "total": 5.49, "match": None},
        {"receipt_name": "", "name": "", "amount": "", "total": 1, "match": None},  # empty row: skipped
    ]
    r = await post(client, "receipt/apply", {"category": "Din bon", "rows": rows})
    assert r["added"] == 1 and r["updated"] == 1
    items = {i.name: i for i in client.module.items()}
    assert items["Flour"].total == 7.49 and items["Flour"].category == "Baking"  # your name and category kept
    assert items["Pâine feliată"].category == "Din bon"
    assert client.module.aliases["faina alba 2kg"] == "Flour"


async def test_receipt_scan_with_tesseract(client, tmp_path):
    import shutil

    if not shutil.which("tesseract"):
        r = await client.post("/api/m/groceries/receipt", headers=AUTH, data=b"x")
        assert r.status == 501
        pytest.skip("tesseract not installed")
    PIL = pytest.importorskip("PIL.Image")
    from PIL import ImageDraw, ImageFont

    await client.post("/api/m/groceries/catalog", headers={**AUTH, "Content-Type": "text/csv"}, data=CSV.encode())
    lines = ["BON FISCAL", "1.000 BUC x 6.18", "FAINA 2KG 6.18 B", "TOAILET PAPER 8 ROLE 19.49 B", "TOTAL 25.67"]
    try:
        font = ImageFont.truetype("DejaVuSansMono.ttf", 28)
    except OSError:
        font = ImageFont.load_default(28)
    img = PIL.new("L", (700, 60 + 44 * len(lines)), 240)
    draw = ImageDraw.Draw(img)
    for n, line in enumerate(lines):
        draw.text((24, 24 + 44 * n), line, font=font, fill=20)
    path = tmp_path / "r.png"
    img.save(path)
    r = await client.post("/api/m/groceries/receipt", headers={**AUTH, "Content-Type": "image/png"}, data=path.read_bytes())
    data = await r.json()
    assert r.status == 200, data
    assert data["receipt_total"] == 25.67 and data["sum"] == 25.67
    assert data["items"][0]["total"] == 6.18
