"""Grocery planner: pick items from your price list (CSV), get a shopping list and total.

Upload a CSV from the dashboard (Groceries tab) whenever prices change.
Expected columns (names matched loosely, extra columns ignored):

    Item, Category, Amount, Price per unit (RON), Total (RON)

``Total`` is what you paid for ``Amount``. Each "+" adds one sensible step:

* "7 L", "24 bottles", "2 cartons", "1 can"  -> one litre / bottle / carton / can
* "2 kg"                                     -> one kilogram
* "1.6 kg (4 x 400 g)"                       -> one 400 g item of the multipack
* anything else ("95 g", "1.928 kg", "8 pcs") -> the same amount as last time

The step price is Total / number of steps, so discounts in the CSV carry over,
and "Repeat last shop" (every item at its usual amount) adds up to your CSV total.

The CSV on the Pi is the price list: renaming, deleting or adding items in the
dashboard, and scanning a receipt (offline, with Tesseract), save straight into
it, so "Download" always gives the current file. The last 30 versions are kept
in ``history/`` ("Undo last change").

Budget: enter what you have until the next salary. The list total is taken
off, and what's left is spread over the days until payday (salary on
``payday``, moved to the Friday before when it falls on a weekend).
"""

from __future__ import annotations

import asyncio
import calendar
import csv
import datetime as dt
import hashlib
import io
import json
import os
import re
import shutil
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from aiohttp import web

from ..core import ApiError, Module, Route
from ..core.web import read_json
from ._receipt import best_matches, fold, parse_receipt

MAX_CSV_BYTES = 1024 * 1024
MAX_QTY = 999
MAX_NAME = 120
MAX_ITEMS = 2000
MAX_IMAGE_BYTES = 12 * 1024 * 1024

NUM = r"(\d+(?:[.,]\d+)?)"
UNITS = {
    "bottle": "bottle", "bottles": "bottle", "sticla": "bottle", "sticle": "bottle",
    "l": "L", "liter": "L", "liters": "L", "litre": "L", "litres": "L", "litru": "L", "litri": "L",
    "ml": "ml", "g": "g", "gr": "g", "kg": "kg",
    "pcs": "pcs", "pc": "pcs", "piece": "pcs", "pieces": "pcs", "buc": "pcs",
    "carton": "carton", "cartons": "carton", "can": "can", "cans": "can", "jar": "jar", "jars": "jar",
    "bar": "bar", "bars": "bar", "bunch": "bunch", "bunches": "bunch",
    "roll": "roll", "rolls": "roll", "pack": "pack", "packs": "pack",
    "cap": "cap", "caps": "cap", "capsules": "cap", "tablet": "tablet", "tablets": "tablet",
    "tea bag": "tea bag", "tea bags": "tea bag", "bag": "bag", "bags": "bag",
}
#: units bought one at a time: "+" adds one of them
CONTAINERS = {"bottle", "L", "carton", "can", "jar", "bar", "bunch"}

HEADER_KEYS = {
    "name": ("item", "name", "produs", "product"),
    "category": ("category", "categorie", "group"),
    "amount": ("amount", "quantity", "qty", "cantitate"),
    "unit_price": ("price per unit", "unit price", "per unit", "pret unitar", "pret/"),
    "total": ("total", "price", "pret", "cost"),
}


def _num(text: str) -> float:
    t = re.sub(r"[^\d,.\-]", "", str(text))
    if "," in t and "." not in t:
        t = t.replace(",", ".")  # 72,50 -> 72.50
    elif "," in t:
        t = t.replace(",", "")  # 1,127.55 -> 1127.55
    return float(t)


def _fmt(value: float) -> str:
    return f"{value:g}"


def plan_step(amount: str) -> tuple[str, int]:
    """What one "+" means for this amount: (label, how many steps you bought)."""
    text = (amount or "").strip()
    if not text:
        return "1 ×", 1
    rest, paren = text, None
    m = re.search(r"\(([^)]*)\)\s*$", rest)
    if m:
        paren, rest = m.group(1).strip(), rest[: m.start()].strip()
    per = None
    parts = re.split(r"\s+x\s+", rest, maxsplit=1, flags=re.I)
    if len(parts) == 2:
        rest, per = parts[0].strip(), parts[1].strip()
    m = re.fullmatch(rf"{NUM}\s*([A-Za-z][A-Za-z ]*?)", rest)
    unit = UNITS.get(m.group(2).strip().lower()) if m else None
    if m is None or unit is None:
        return text, 1  # e.g. "1 kg raw + 1 pack roasted": treat as one package
    qty = _num(m.group(1))
    if paren:
        mp = re.fullmatch(rf"(\d+)\s*x\s*{NUM}\s*([A-Za-z]+)", paren, flags=re.I)
        if mp and int(mp.group(1)) > 1:
            return f"1 × {_fmt(_num(mp.group(2)))} {mp.group(3)}", int(mp.group(1))
    whole = qty >= 1 and abs(qty - round(qty)) < 1e-9
    if whole and (unit in CONTAINERS or unit == "kg"):
        label = f"1 {unit}" + (f" ({per})" if per else "")
        return label, int(round(qty))
    return text, 1


def payday_in(year: int, month: int, day: int, weekend: str = "before") -> dt.date:
    """Salary date in a month: ``day`` (or the month's last day), moved off weekends.

    weekend="before": Saturday/Sunday -> the Friday before; "after": -> the Monday after.
    """
    date = dt.date(year, month, min(day, calendar.monthrange(year, month)[1]))
    if date.weekday() >= 5:
        if weekend == "before":
            date -= dt.timedelta(days=date.weekday() - 4)
        elif weekend == "after":
            date += dt.timedelta(days=7 - date.weekday())
    return date


def next_payday(today: dt.date, day: int, weekend: str = "before") -> dt.date:
    """First salary date strictly after ``today`` (the money has to last until then)."""
    year, month = today.year, today.month
    for _ in range(4):
        date = payday_in(year, month, day, weekend)
        if date > today:
            return date
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    raise AssertionError("unreachable")


def budget_numbers(budget: float | None, spent: float, days_left: int) -> dict[str, float | None]:
    """What's left after the list, and how much that is per day / week until payday."""
    if budget is None:
        return {"left": None, "per_day": None, "per_week": None}
    left = budget - spent
    usable = max(left, 0.0)
    per_day = usable / max(days_left, 1)
    return {"left": round(left, 2), "per_day": round(per_day, 2), "per_week": round(min(per_day * 7, usable), 2)}


def _slug(name: str) -> str:
    base = re.sub(r"\((?:[^)]*\d[^)]*|[^)]*discount[^)]*)\)", "", name, flags=re.I)  # "(after 18.96 discount)"
    slug = re.sub(r"[^a-z0-9]+", "-", base.lower()).strip("-")
    return slug or hashlib.sha1(name.encode()).hexdigest()[:8]


@dataclass
class Item:
    id: str
    name: str
    category: str
    amount: str
    unit_price: str
    total: float
    step: str
    step_price: float
    usual: int


@dataclass
class Catalog:
    items: list[Item]
    currency: str
    warnings: list[str]
    version: str


def _find_columns(header: list[str]) -> dict[str, int]:
    cols: dict[str, int] = {}
    lowered = [h.strip().lower() for h in header]
    # unit price first so "price per unit" isn't taken as the total
    for key in ("unit_price", "name", "category", "amount", "total"):
        for i, h in enumerate(lowered):
            if i in cols.values():
                continue
            if any(k in h for k in HEADER_KEYS[key]):
                cols[key] = i
                break
    missing = [k for k in ("name", "total") if k not in cols]
    if missing:
        raise ValueError(
            f"missing column(s): {', '.join(missing)}. "
            "Expected: Item, Category, Amount, Price per unit, Total"
        )
    return cols


def parse_catalog(text: str, default_currency: str = "RON") -> Catalog:
    text = text.lstrip("﻿")
    if not text.strip():
        raise ValueError("the file is empty")
    first = text.splitlines()[0]
    try:
        delimiter = csv.Sniffer().sniff(first, delimiters=",;\t").delimiter
    except csv.Error:
        delimiter = ","
    rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))
    header = rows[0]
    cols = _find_columns(header)
    m = re.search(r"\(([A-Za-z]{3})\)", header[cols["total"]])
    currency = m.group(1).upper() if m else default_currency

    def cell(row: list[str], key: str) -> str:
        i = cols.get(key)
        return row[i].strip() if i is not None and i < len(row) else ""

    items: list[Item] = []
    warnings: list[str] = []
    seen: dict[str, int] = {}
    for line_no, row in enumerate(rows[1:], start=2):
        name = cell(row, "name")
        if not name or not any(c.strip() for c in row):
            continue
        if name.upper().startswith("TOTAL"):
            continue
        raw_total = cell(row, "total")
        try:
            total = _num(raw_total)
        except ValueError:
            warnings.append(f"line {line_no}: skipped {name!r} (no price in Total: {raw_total!r})")
            continue
        amount = cell(row, "amount")
        step, usual = plan_step(amount)
        item_id = _slug(name)
        if item_id in seen:
            seen[item_id] += 1
            item_id = f"{item_id}-{seen[item_id]}"
        else:
            seen[item_id] = 1
        items.append(
            Item(
                id=item_id,
                name=name,
                category=cell(row, "category") or "Other",
                amount=amount,
                unit_price=cell(row, "unit_price"),
                total=round(total, 2),
                step=step,
                step_price=total / usual,
                usual=usual,
            )
        )
    if not items:
        raise ValueError("no items found (is the Total column filled in?)")
    version = hashlib.sha1(text.encode()).hexdigest()[:12]
    return Catalog(items, currency, warnings, version)


HISTORY_KEEP = 30


def _entry(item: Item | None = None, **fields: Any) -> dict[str, Any]:
    """A CSV row to write: an existing item (``old_id`` keeps its place on the list) with changes."""
    base = {"old_id": None, "name": "", "category": "Other", "amount": "", "unit_price": "", "total": 0.0}
    if item is not None:
        base.update(old_id=item.id, name=item.name, category=item.category, amount=item.amount,
                    unit_price=item.unit_price, total=item.total)
    changed = any(k in fields and fields[k] != base[k] for k in ("amount", "total"))
    base.update(fields)
    if changed or not base["unit_price"]:
        step, usual = plan_step(base["amount"])
        base["unit_price"] = f"{base['total'] / usual:.2f} / {step}"
    return base


def catalog_csv(entries: list[dict[str, Any]], currency: str) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow(["Item", "Category", "Amount", f"Price per unit ({currency})", f"Total ({currency})"])
    for e in entries:
        writer.writerow([e["name"], e["category"], e["amount"], e["unit_price"], f"{float(e['total']):.2f}"])
    writer.writerow(["TOTAL ALL", "", "", "", f"{sum(float(e['total']) for e in entries):.2f}"])
    return "﻿" + out.getvalue()  # BOM: Excel then opens diacritics (ă, ș, ț) correctly


class GroceriesModule(Module):
    name = "groceries"
    description = "Grocery planner: tap +/- on your price list, get a shopping list and total"
    default_config = {
        "enabled": True,  # on by default: no network, no ports
        "currency": "RON",
        "payday": 6,  # day of the month the salary arrives (can be changed in the app)
        "payday_weekend": "before",  # weekend payday moves to: "before" (Friday), "after" (Monday), "none"
        "tesseract": "tesseract",  # offline receipt scanning (sudo apt install tesseract-ocr tesseract-ocr-ron)
        "ocr_languages": "ron+eng",
    }

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.catalog: Catalog | None = None
        self.catalog_error: str | None = None
        self.uploaded_at: float | None = None
        self.saved_at: float | None = None
        self.source_name: str | None = None
        self._mtime: float | None = None
        self.selection: dict[str, dict[str, Any]] = {}
        self.list_updated_at: float | None = None
        self.budget: dict[str, Any] = {}
        self.aliases: dict[str, str] = {}  # receipt name (folded) -> item name
        self._ocr_lock = asyncio.Lock()

    @property
    def csv_path(self) -> Path:
        return self.data_dir / "catalog.csv"

    @property
    def meta_path(self) -> Path:
        return self.data_dir / "catalog.meta.json"

    @property
    def list_path(self) -> Path:
        return self.data_dir / "list.json"

    @property
    def budget_path(self) -> Path:
        return self.data_dir / "budget.json"

    @property
    def history_dir(self) -> Path:
        return self.data_dir / "history"

    @property
    def aliases_path(self) -> Path:
        return self.data_dir / "receipt_names.json"

    async def on_start(self) -> None:
        self._load_catalog()
        try:
            data = json.loads(self.list_path.read_text())
            self.selection = {k: {"qty": int(v.get("qty", 0)), "checked": bool(v.get("checked"))} for k, v in data.get("items", {}).items()}
            self.list_updated_at = data.get("updated_at")
        except (OSError, ValueError, AttributeError):
            self.selection = {}
        try:
            self.budget = json.loads(self.budget_path.read_text())
        except (OSError, ValueError):
            self.budget = {}
        try:
            self.aliases = {str(k): str(v) for k, v in json.loads(self.aliases_path.read_text()).items()}
        except (OSError, ValueError, AttributeError):
            self.aliases = {}
        self._migrate_edits()

    def _migrate_edits(self) -> None:
        """Older versions kept renames/deletions/own items in edits.json: write them into the CSV."""
        path = self.data_dir / "edits.json"
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            return
        names, deleted = dict(data.get("names") or {}), set(data.get("deleted") or [])
        entries = [_entry(i, name=names.get(i.id, i.name)) for i in (self.catalog.items if self.catalog else []) if i.id not in deleted]
        for c in data.get("custom") or []:
            if isinstance(c, dict) and c.get("id") and c.get("name"):
                entries.append(_entry(None, old_id=c["id"], name=str(c["name"]), category=str(c.get("category") or "Other"),
                                      amount=str(c.get("amount") or ""), total=float(c.get("price") or 0)))
        if entries:
            self._write_entries(entries)
        os.replace(path, self.data_dir / "edits.json.done")
        self.log.info("Moved your item edits into the CSV")

    # ------------------------------------------------------------ catalog
    def _load_catalog(self) -> None:
        """(Re)load catalog.csv if it changed on disk (upload, edit, or copied there by hand)."""
        try:
            mtime = self.csv_path.stat().st_mtime
        except OSError:
            self.catalog, self._mtime = None, None
            return
        if mtime == self._mtime:
            return
        self._mtime = mtime
        try:
            meta = json.loads(self.meta_path.read_text())
        except (OSError, ValueError):
            meta = {}
        self.uploaded_at = meta.get("uploaded_at", mtime)
        self.saved_at = meta.get("saved_at", self.uploaded_at)
        self.source_name = meta.get("source_name", "catalog.csv")
        try:
            self.catalog = parse_catalog(self.csv_path.read_text(encoding="utf-8", errors="replace"), str(self.config["currency"]))
            self.catalog_error = None
        except ValueError as exc:
            self.catalog, self.catalog_error = None, str(exc)
            self.log.warning("Price list unusable: %s", exc)

    def _backup(self) -> None:
        """Keep the last versions of the CSV so a change can be undone."""
        if not self.csv_path.exists():
            return
        self.history_dir.mkdir(exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        n = 0
        while (dest := self.history_dir / f"catalog-{stamp}-{n}.csv").exists():
            n += 1
        dest.write_bytes(self.csv_path.read_bytes())
        for old in self.history()[HISTORY_KEEP:]:
            old.unlink(missing_ok=True)

    def history(self) -> list[Path]:
        """Saved versions, newest first."""
        return sorted(self.history_dir.glob("catalog-*.csv"), reverse=True) if self.history_dir.exists() else []

    def _install_csv(self, text: str, meta: dict[str, Any]) -> None:
        self._backup()
        tmp = self.csv_path.with_suffix(".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, self.csv_path)
        try:
            old = json.loads(self.meta_path.read_text())
        except (OSError, ValueError):
            old = {}
        self.meta_path.write_text(json.dumps({**old, "saved_at": time.time(), **meta}))
        self._mtime = None
        self._load_catalog()

    def _drop_missing_from_list(self) -> None:
        ids = set(self._items_by_id())
        dropped = [k for k in self.selection if k not in ids]
        for k in dropped:
            del self.selection[k]
        if dropped:
            self._save_list()

    def replace_catalog(self, text: str, source_name: str) -> Catalog:
        catalog = parse_catalog(text, str(self.config["currency"]))  # validate before replacing
        self._install_csv(text, {"uploaded_at": time.time(), "source_name": source_name})
        self._drop_missing_from_list()
        self.log.info("Price list updated from %s: %d items", source_name, len(catalog.items))
        return catalog

    def _write_entries(self, entries: list[dict[str, Any]]) -> list[Item]:
        """Save the price list (CSV) with these rows; items keep their place on the shopping list."""
        currency = self.catalog.currency if self.catalog else str(self.config["currency"])
        text = catalog_csv(entries, currency)
        catalog = parse_catalog(text, currency)
        if len(catalog.items) != len(entries):  # every row we write must read back
            raise ApiError(400, "that would make an unreadable price list (a name can't start with TOTAL)")
        meta = {} if self.csv_path.exists() else {"uploaded_at": time.time(), "source_name": "groceries.csv"}
        self._install_csv(text, meta)
        new_ids = [i.id for i in catalog.items]
        moved = {e["old_id"]: new for e, new in zip(entries, new_ids) if e["old_id"] and e["old_id"] != new}
        if moved:
            self.selection = {moved.get(k, k): v for k, v in self.selection.items()}
        self._drop_missing_from_list()
        return catalog.items

    def undo(self) -> None:
        versions = self.history()
        if not versions:
            raise ApiError(409, "nothing to undo")
        latest = versions[0]
        tmp = self.csv_path.with_suffix(".tmp")
        tmp.write_bytes(latest.read_bytes())
        os.replace(tmp, self.csv_path)
        latest.unlink()
        self._mtime = None
        self._load_catalog()
        self._drop_missing_from_list()

    @property
    def version(self) -> str | None:
        """Changes whenever the price list does."""
        return self.catalog.version if self.catalog else None

    def items(self) -> list[Item]:
        self._load_catalog()
        return list(self.catalog.items) if self.catalog else []

    def _entries(self) -> list[dict[str, Any]]:
        return [_entry(i) for i in self.items()]

    @staticmethod
    def _clean_text(value: Any, what: str, limit: int = MAX_NAME, required: bool = False) -> str:
        text = " ".join(str(value or "").split())[:limit]
        if required and not text:
            raise ApiError(400, f"the {what} can't be empty")
        return text

    @staticmethod
    def _clean_price(value: Any) -> float:
        try:
            price = _num(str(value)) if str(value).strip() else 0.0
        except ValueError:
            raise ApiError(400, "the price must be a number") from None
        if not 0 <= price < 1_000_000:
            raise ApiError(400, "the price must be between 0 and 1,000,000")
        return round(price, 2)

    def _fields(self, body: dict[str, Any], required: bool) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if required or "name" in body:
            out["name"] = self._clean_text(body.get("name"), "name", required=True)
        if required or "category" in body:
            out["category"] = self._clean_text(body.get("category"), "category") or "Other"
        if required or "amount" in body:
            out["amount"] = self._clean_text(body.get("amount"), "amount", 40)
        if required or "total" in body or "price" in body:
            out["total"] = self._clean_price(body.get("total", body.get("price", 0)))
        return out

    def add_item(self, body: dict[str, Any]) -> Item:
        entries = self._entries()
        if len(entries) >= MAX_ITEMS:
            raise ApiError(409, f"the price list can have at most {MAX_ITEMS} items")
        entries.append(_entry(None, **self._fields(body, required=True)))
        return self._write_entries(entries)[-1]

    def edit_item(self, item_id: str, body: dict[str, Any]) -> Item:
        items = self.items()
        index = next((n for n, i in enumerate(items) if i.id == item_id), None)
        if index is None:
            raise ApiError(404, f"unknown item {item_id!r}")
        entries = self._entries()
        entries[index] = _entry(items[index], **self._fields(body, required=False))
        return self._write_entries(entries)[index]

    def delete_item(self, item_id: str) -> None:
        entries = self._entries()
        kept = [e for e in entries if e["old_id"] != item_id]
        if len(kept) == len(entries):
            raise ApiError(404, f"unknown item {item_id!r}")
        self.selection.pop(item_id, None)
        self._write_entries(kept)

    # ------------------------------------------------------------ receipts
    def _tesseract(self) -> str:
        exe = shutil.which(str(self.config["tesseract"]))
        if not exe:
            raise ApiError(501, "receipt scanning needs Tesseract on the Pi: sudo apt install tesseract-ocr tesseract-ocr-ron (install.sh does it)")
        return exe

    async def _ocr(self, image: bytes, psm: int) -> str:
        exe = self._tesseract()
        langs = str(self.config["ocr_languages"])
        cmd = [exe, "stdin", "stdout", "-l", langs, "--psm", str(psm)]
        if shutil.which("nice"):
            cmd = ["nice", "-n", "10", *cmd]  # the music bot's audio comes first
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env={**os.environ, "OMP_THREAD_LIMIT": "2"},
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(image), timeout=240)
        except asyncio.TimeoutError:
            proc.kill()
            raise ApiError(504, "reading the receipt took too long; try a closer, sharper photo") from None
        if proc.returncode != 0:
            msg = err.decode("utf-8", "replace").strip().splitlines()
            if any("Failed loading language" in m for m in msg) and langs != "eng":
                self.log.warning("Tesseract language %s missing (sudo apt install tesseract-ocr-ron); using English", langs)
                self.config["ocr_languages"] = "eng"
                return await self._ocr(image, psm)
            raise ApiError(422, f"couldn't read the photo: {msg[-1] if msg else proc.returncode}")
        return out.decode("utf-8", "replace")

    async def read_receipt(self, image: bytes) -> dict[str, Any]:
        self._tesseract()
        started = time.monotonic()
        best: tuple[str, Any] | None = None
        async with self._ocr_lock:  # one at a time on a Pi
            # psm 6 (one block of text) keeps prices on their item's line; psm 4 as a second try
            for psm in (6, 4):
                text = await self._ocr(image, psm)
                receipt = parse_receipt(text)
                if best is None or len(receipt.lines) > len(best[1].lines):
                    best = (text, receipt)
                if receipt.lines and receipt.total is not None and abs(receipt.sum - receipt.total) < 0.05:
                    best = (text, receipt)
                    break
        assert best is not None
        text, receipt = best
        self.log.info("Receipt read in %.1fs: %d items, %.2f", time.monotonic() - started, len(receipt.lines), receipt.sum)
        names = [(i.id, i.name) for i in self.items()]
        by_name = {i.name: i.id for i in self.items()}
        rows = []
        for line in receipt.lines:
            alias = by_name.get(self.aliases.get(fold(line.name), ""))
            matches = best_matches(line.name, names)
            match = alias or (matches[0][0] if matches and matches[0][1] >= 0.67 else None)
            rows.append({
                "receipt_name": line.name, "name": line.pretty_name, "amount": line.amount, "total": line.total,
                "match": match, "remembered": bool(alias), "suggestions": [m[0] for m in matches],
            })
        return {"items": rows, "sum": receipt.sum, "receipt_total": receipt.total, "text": text}

    def apply_receipt(self, rows: list[dict[str, Any]], category: Any) -> dict[str, int]:
        category = self._clean_text(category, "category") or "Other"
        items = self.items()
        index = {i.id: n for n, i in enumerate(items)}
        entries = self._entries()
        added = updated = 0
        remember: dict[str, str] = {}
        for row in rows[:200]:
            target = row.get("match")
            if not target and not str(row.get("name") or "").strip():
                continue  # nothing to add
            fields = self._fields({k: row.get(k) for k in ("name", "amount", "total") if str(row.get(k) or "").strip()}, required=False)
            if target:
                if target not in index:
                    raise ApiError(404, f"unknown item {target!r} (was the price list changed?)")
                n = index[target]
                fields.pop("name", None)  # updating keeps your name for it
                entries[n] = _entry(items[n], **{**entries[n], **fields, "old_id": items[n].id})
                remember[fold(str(row.get("receipt_name") or ""))] = items[n].name
                updated += 1
            else:
                entries.append(_entry(None, category=self._clean_text(row.get("category"), "category") or category, **fields))
                remember[fold(str(row.get("receipt_name") or ""))] = fields["name"]
                added += 1
        if len(entries) > MAX_ITEMS:
            raise ApiError(409, f"the price list can have at most {MAX_ITEMS} items")
        if added or updated:
            self._write_entries(entries)
            self.aliases.update({k: v for k, v in remember.items() if k})
            tmp = self.aliases_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.aliases, ensure_ascii=False, indent=1))
            os.replace(tmp, self.aliases_path)
        return {"added": added, "updated": updated}

    # --------------------------------------------------------------- list
    def _items_by_id(self) -> dict[str, Item]:
        return {i.id: i for i in self.items()}

    def _save_list(self) -> None:
        self.list_updated_at = time.time()
        data = {"items": {k: v for k, v in self.selection.items() if v["qty"] > 0}, "updated_at": self.list_updated_at}
        tmp = self.list_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1))
        os.replace(tmp, self.list_path)

    def set_qty(self, item_id: str, qty: int) -> None:
        if item_id not in self._items_by_id():
            raise ApiError(404, f"unknown item {item_id!r} (was the price list replaced?)")
        qty = max(0, min(MAX_QTY, int(qty)))
        entry = self.selection.setdefault(item_id, {"qty": 0, "checked": False})
        entry["qty"] = qty
        if qty == 0:
            self.selection.pop(item_id, None)
        self._save_list()

    # ------------------------------------------------------------- budget
    def budget_summary(self, spent: float, today: dt.date | None = None) -> dict[str, Any]:
        today = today or dt.date.today()
        payday = int(self.budget.get("payday") or self.config["payday"])
        weekend = str(self.config["payday_weekend"])
        date = next_payday(today, payday, weekend)
        days_left = (date - today).days
        budget = self.budget.get("budget")
        return {
            "budget": budget,
            "payday": payday,
            "payday_weekend": weekend,
            "next_payday": date.isoformat(),
            "days_left": days_left,
            "spent": round(spent, 2),
            **budget_numbers(budget, spent, days_left),
        }

    def set_budget(self, budget: Any = ..., payday: Any = ...) -> None:
        if budget is not ...:
            if budget in (None, ""):
                self.budget.pop("budget", None)
            else:
                value = float(str(budget).replace(",", "."))
                if not 0 <= value < 10_000_000:
                    raise ApiError(400, "budget must be between 0 and 10,000,000")
                self.budget["budget"] = round(value, 2)
        if payday is not ...:
            day = int(payday)
            if not 1 <= day <= 31:
                raise ApiError(400, "payday must be a day of the month (1-31)")
            self.budget["payday"] = day
        tmp = self.budget_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.budget))
        os.replace(tmp, self.budget_path)

    def list_payload(self) -> dict[str, Any]:
        items = self._items_by_id()
        total = remaining = 0.0
        count = 0
        out = {}
        for item_id, entry in self.selection.items():
            item = items.get(item_id)
            if item is None or entry["qty"] <= 0:
                continue
            line = entry["qty"] * item.step_price
            total += line
            count += 1
            if not entry["checked"]:
                remaining += line
            out[item_id] = {"qty": entry["qty"], "checked": entry["checked"], "line_total": round(line, 2)}
        return {
            "items": out,
            "count": count,
            "total": round(total, 2),
            "remaining": round(remaining, 2),
            "currency": self.catalog.currency if self.catalog else self.config["currency"],
            "catalog_version": self.version,
            "updated_at": self.list_updated_at,
            "budget": self.budget_summary(total),
        }

    def list_text(self) -> str:
        items = self._items_by_id()
        payload = self.list_payload()
        cur = payload["currency"]
        lines = [f"Shopping list: {payload['count']} items, {payload['total']:.2f} {cur}"]
        by_cat: dict[str, list[str]] = {}
        for item in items.values():
            entry = payload["items"].get(item.id)
            if entry:
                mark = "[x]" if entry["checked"] else "[ ]"
                by_cat.setdefault(item.category, []).append(
                    f"{mark} {item.name}: {entry['qty']} × {item.step} = {entry['line_total']:.2f}"
                )
        for cat, rows in by_cat.items():
            lines += ["", cat, *rows]
        return "\n".join(lines)

    # ------------------------------------------------------------- status
    def status(self) -> dict[str, Any]:
        lst = self.list_payload()
        return {
            "price_list": f"{len(self.items())} items" if self.catalog else (self.catalog_error or "not uploaded yet"),
            "on_list": lst["count"],
            "list_total": f"{lst['total']:.2f} {lst['currency']}",
            "list_updated_at": self.list_updated_at,
        }

    # ---------------------------------------------------------------- API
    def api_routes(self) -> list[Route]:
        return [
            Route("GET", "catalog", self._api_catalog, "Items from the price list"),
            Route("POST", "catalog", self._api_upload, "Replace the price list (CSV body or multipart 'file')"),
            Route("GET", "catalog.csv", self._api_download, "Download the current CSV"),
            Route("GET", "list", self._api_list, "Current shopping list with totals"),
            Route("GET", "list.txt", self._api_list_text, "Shopping list as text"),
            Route("POST", "list/add", self._api_add, '{"id": ..., "delta": 1}'),
            Route("POST", "list/set", self._api_set, '{"id": ..., "qty": 3}'),
            Route("POST", "list/check", self._api_check, '{"id": ..., "checked": true}'),
            Route("POST", "list/usual", self._api_usual, "Fill the list with last shop's amounts"),
            Route("POST", "list/clear", self._api_clear, '{"scope": "all" | "checked"}'),
            Route("POST", "items/add", self._api_item_add, '{"name": ..., "category": ..., "amount": "1 kg", "total": 12.5} -> saved in the CSV'),
            Route("POST", "items/edit", self._api_item_edit, '{"id": ..., "name"/"category"/"amount"/"total": ...}'),
            Route("POST", "items/delete", self._api_item_delete, '{"id": ...}'),
            Route("POST", "items/undo", self._api_item_undo, "Undo the last change to the price list"),
            Route("POST", "receipt", self._api_receipt, "Photo of a receipt (image body) -> items read from it (offline OCR)"),
            Route("POST", "receipt/apply", self._api_receipt_apply, '{"category": ..., "rows": [{"name", "amount", "total", "match": id|null}]}'),
            Route("GET", "budget", self._api_budget, "Budget, next payday, money left per day/week"),
            Route("POST", "budget", self._api_set_budget, '{"budget": 1500, "payday": 6} (budget null = clear)'),
        ]

    async def _api_catalog(self, request: web.Request) -> dict[str, Any]:
        items = self.items()
        categories: list[str] = []
        for item in items:
            if item.category not in categories:
                categories.append(item.category)
        cat = self.catalog
        return {
            "items": [asdict(i) for i in items],
            "categories": categories,
            "currency": cat.currency if cat else self.config["currency"],
            "version": self.version,
            "has_csv": cat is not None,
            "error": self.catalog_error,
            "warnings": cat.warnings if cat else [],
            "uploaded_at": self.uploaded_at if cat else None,
            "saved_at": self.saved_at if cat else None,
            "source_name": self.source_name if cat else None,
            "csv_items": len(items),
            "undo": len(self.history()),
            "csv_total": round(sum(i.total for i in items), 2),
            "scan": shutil.which(str(self.config["tesseract"])) is not None,
        }

    async def _api_item_add(self, request: web.Request) -> dict[str, Any]:
        body = await read_json(request)
        item = self.add_item(body)
        if body.get("qty"):
            self.set_qty(item.id, int(body["qty"]))
        return {"ok": True, "item": asdict(item), "version": self.version}

    async def _api_item_edit(self, request: web.Request) -> dict[str, Any]:
        body = await read_json(request)
        item = self.edit_item(str(body.get("id", "")), body)
        return {"ok": True, "item": asdict(item), "version": self.version}

    async def _api_item_delete(self, request: web.Request) -> dict[str, Any]:
        body = await read_json(request)
        self.delete_item(str(body.get("id", "")))
        return {"ok": True, "version": self.version}

    async def _api_item_undo(self, request: web.Request) -> dict[str, Any]:
        self.undo()
        return {"ok": True, "version": self.version, "undo": len(self.history())}

    async def _api_receipt(self, request: web.Request) -> dict[str, Any]:
        self._tesseract()
        if (request.content_length or 0) > MAX_IMAGE_BYTES:
            raise ApiError(413, "photo too large (max 12 MB)")
        image = await request.read()
        if not image:
            raise ApiError(400, "send the photo as the request body")
        if len(image) > MAX_IMAGE_BYTES:
            raise ApiError(413, "photo too large (max 12 MB)")
        return await self.read_receipt(image)

    async def _api_receipt_apply(self, request: web.Request) -> dict[str, Any]:
        body = await read_json(request)
        rows = body.get("rows")
        if not isinstance(rows, list):
            raise ApiError(400, "rows must be a list")
        result = self.apply_receipt([r for r in rows if isinstance(r, dict)], body.get("category"))
        return {"ok": True, **result, "version": self.version}

    async def _api_upload(self, request: web.Request) -> dict[str, Any]:
        if (request.content_length or 0) > MAX_CSV_BYTES:
            raise ApiError(413, "file too large (max 1 MB)")
        name = request.query.get("name") or "upload.csv"
        if request.content_type.startswith("multipart/"):
            reader = await request.multipart()
            part = await reader.next()
            while part is not None and getattr(part, "name", None) != "file":
                part = await reader.next()
            if part is None:
                raise ApiError(400, "multipart upload needs a 'file' field")
            name = getattr(part, "filename", None) or name
            raw = await part.read(decode=False)  # type: ignore[union-attr]
        else:
            raw = await request.read()
        if len(raw) > MAX_CSV_BYTES:
            raise ApiError(413, "file too large (max 1 MB)")
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("cp1250", errors="replace")  # older Excel exports (Romanian)
        try:
            catalog = self.replace_catalog(text, os.path.basename(name)[:100])
        except ValueError as exc:
            raise ApiError(400, f"couldn't read that CSV: {exc}") from None
        return {
            "ok": True,
            "items": len(catalog.items),
            "categories": len({i.category for i in catalog.items}),
            "warnings": catalog.warnings,
            "version": catalog.version,
        }

    async def _api_download(self, request: web.Request) -> web.StreamResponse:
        if not self.csv_path.exists():
            raise ApiError(404, "no price list uploaded yet")
        return web.FileResponse(
            self.csv_path,
            headers={"Content-Disposition": f'attachment; filename="{self.source_name or "groceries.csv"}"'},
        )

    async def _api_list(self, request: web.Request) -> dict[str, Any]:
        return self.list_payload()

    async def _api_list_text(self, request: web.Request) -> web.Response:
        return web.Response(text=self.list_text(), content_type="text/plain")

    async def _api_add(self, request: web.Request) -> dict[str, Any]:
        body = await read_json(request)
        item_id = str(body.get("id", ""))
        current = self.selection.get(item_id, {}).get("qty", 0)
        self.set_qty(item_id, current + int(body.get("delta", 1)))
        return self.list_payload()

    async def _api_set(self, request: web.Request) -> dict[str, Any]:
        body = await read_json(request)
        self.set_qty(str(body.get("id", "")), int(body.get("qty", 0)))
        return self.list_payload()

    async def _api_check(self, request: web.Request) -> dict[str, Any]:
        body = await read_json(request)
        entry = self.selection.get(str(body.get("id", "")))
        if entry is None:
            raise ApiError(404, "that item isn't on the list")
        entry["checked"] = bool(body.get("checked", True))
        self._save_list()
        return self.list_payload()

    async def _api_usual(self, request: web.Request) -> dict[str, Any]:
        items = self.items()
        if not items:
            raise ApiError(409, "upload a price list first")
        self.selection = {i.id: {"qty": i.usual, "checked": False} for i in items}
        self._save_list()
        return self.list_payload()

    async def _api_budget(self, request: web.Request) -> dict[str, Any]:
        return self.list_payload()["budget"]

    async def _api_set_budget(self, request: web.Request) -> dict[str, Any]:
        body = await read_json(request)
        try:
            self.set_budget(body.get("budget", ...), body.get("payday", ...))
        except (TypeError, ValueError):
            raise ApiError(400, "budget must be a number and payday a day of the month") from None
        return self.list_payload()

    async def _api_clear(self, request: web.Request) -> dict[str, Any]:
        body = await read_json(request)
        if body.get("scope") == "checked":
            self.selection = {k: v for k, v in self.selection.items() if not v["checked"]}
        else:
            self.selection = {}
        self._save_list()
        return self.list_payload()
