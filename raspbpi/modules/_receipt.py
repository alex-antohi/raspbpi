"""Turn the text of a photographed shop receipt (bon fiscal) into items.

The text comes from Tesseract (offline OCR, on the Pi). Romanian receipts come in
two common layouts, both handled:

    2.000 BUC x 3.49                     <- quantity line first (most fiscal printers)
    LAPTE ZUZU 1L               6.98 B

    Banane                      6,98 B   <- item first, quantity below (Lidl style)
    0,998 kg x 6,99

Discount lines ("Reducere -1,00") are taken off the item above. Reading stops at
TOTAL. OCR is never perfect, so the dashboard shows the result for review.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Iterable

PRICE = r"(-?\d{1,5}[.,]\s?\d{2})"
LETTERS = re.compile(r"[A-Za-zĂÂÎȘŞȚŢăâîșşțţ]")
# "2.000 BUC x 3.49", "0,856 KG X 12,99 LEI/KG", "2 x 3,49 = 6,98 B"
QTY_RE = re.compile(
    rf"^\s*(\d{{1,4}}(?:[.,]\d{{1,3}})?)\s*(BUC|BUCATI|BUC\.|KG|G|L|LITRI|PCS|BC)?\.?\s*[xX×*]\s*{PRICE}"
    rf"(?:\s*(?:LEI|RON)?\s*/?\s*(?:KG|BUC|L|G)?)?(?:\s*=?\s*{PRICE})?\s*[A-Z]?\s*$",
    re.IGNORECASE,
)
# "LAPTE ZUZU 1L      6.98 B" (a VAT letter, or an OCR'd stray character, may follow)
PRICED_RE = re.compile(rf"^(.*?)\s+{PRICE}\s*(?:[A-Z*]|\s[A-Z0-9])?\s*$")
TOTAL_RE = re.compile(rf"^\s*TOTAL(?!\s*TVA)(?:\s+(?:DE\s+)?PLATA)?\b[^0-9-]*{PRICE}", re.IGNORECASE)
STOP_RE = re.compile(r"^\s*(SUB\s*TOTAL|TOTAL|TOTAL\s+TVA|PLATA)\b", re.IGNORECASE)
DISCOUNT_RE = re.compile(r"\b(REDUCERE|DISCOUNT|DISC\.?|PROMO\w*|CUPON|VOUCHER|STORNO|ANULARE)\b", re.IGNORECASE)
NOISE_RE = re.compile(
    r"\b(C\.?\s?I\.?\s?F|COD\s+FISCAL|NR\.?\s*REG|J\d{2}/|STR\.|STRADA|JUD\.|JUDET|MUN\.|ORAS|TEL\.?|"
    r"BON\s+FISCAL|CASIER|CASA\b|DATA\b|ORA\b|TVA\b|CARD|NUMERAR|REST\b|S\.?R\.?L|S\.?A\.?\b|"
    r"VA\s+MULTUMIM|MULTUMIM|WWW\.|HTTP|ID\s+UNIC|ID\s+BF|Z:|BF:|ART\.?\s*\d|SUMA|ACHITAT)",
    re.IGNORECASE,
)
UNIT_NAMES = {"BUC": "buc", "BUCATI": "buc", "BUC.": "buc", "PCS": "buc", "BC": "buc", "KG": "kg", "G": "g", "L": "L", "LITRI": "L"}


@dataclass
class ReceiptLine:
    name: str  # as printed on the receipt
    total: float  # what this line cost
    qty: float = 1.0
    unit: str = "buc"
    unit_price: float | None = None

    @property
    def amount(self) -> str:
        return f"{self.qty:g} {self.unit}"

    @property
    def pretty_name(self) -> str:
        """'LAPTE ZUZU 1.5% 1L' -> 'Lapte zuzu 1.5% 1L' (receipts shout)."""
        name = self.name
        letters = [c for c in name if c.isalpha()]
        if letters and sum(c.isupper() for c in letters) / len(letters) > 0.8:
            name = re.sub(r"(\d)l\b", r"\1L", name.lower())
            name = name[:1].upper() + name[1:]
        return name


@dataclass
class Receipt:
    lines: list[ReceiptLine] = field(default_factory=list)
    total: float | None = None  # the receipt's own TOTAL, to compare with

    @property
    def sum(self) -> float:
        return round(sum(line.total for line in self.lines), 2)


def _price(text: str) -> float:
    return float(text.replace(" ", "").replace(",", "."))


def _clean_name(text: str) -> str:
    text = re.sub(r"^\s*\d{5,}\s+", "", text)  # leading article code
    text = re.sub(r"[|_~`\"“”]+", " ", text)
    text = re.sub(r"\b(\d*0)6\b", r"\1G", text)  # OCR reads "500G" as "5006"
    text = re.sub(r"\s{2,}", " ", text).strip(" .,:;-*")
    return text


def _usable_name(text: str) -> bool:
    return len(LETTERS.findall(text)) >= 2 and not NOISE_RE.search(text)


def parse_receipt(text: str) -> Receipt:
    receipt = Receipt()
    pending_qty: tuple[float, str, float, float | None] | None = None  # qty, unit, unit price, line total
    pending_name: str | None = None
    last: ReceiptLine | None = None
    last_had_qty = False

    items_done = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        m = TOTAL_RE.match(line)
        if m:
            receipt.total = _price(m.group(1))
            break
        if items_done or STOP_RE.match(line):
            items_done = True  # SUBTOTAL etc.: no more items, but keep looking for TOTAL
            continue

        m = QTY_RE.match(line)
        if m:
            qty = float(m.group(1).replace(",", "."))
            if m.group(2):
                unit = UNIT_NAMES.get(m.group(2).upper().rstrip("."), "buc")
            else:
                unit = "kg" if qty % 1 else "buc"  # "0,856 x 12,99" is weighed
            unit_price = _price(m.group(3))
            line_total = _price(m.group(4)) if m.group(4) else None
            if qty <= 0:
                continue
            expected = round(qty * unit_price, 2)
            if last is not None and not last_had_qty and abs(last.total - expected) <= max(0.06, expected * 0.02):
                # Lidl style: the quantity explains the item just above
                last.qty, last.unit, last.unit_price = qty, unit, unit_price
                last_had_qty = True
            elif pending_name and line_total is not None:
                last = ReceiptLine(pending_name, line_total, qty, unit, unit_price)
                receipt.lines.append(last)
                last_had_qty, pending_name = True, None
            else:
                pending_qty = (qty, unit, unit_price, line_total)
            continue

        m = PRICED_RE.match(line)
        if m and LETTERS.search(m.group(1)):
            name, total = _clean_name(m.group(1)), _price(m.group(2))
            if DISCOUNT_RE.search(name):
                if last is not None:
                    last.total = round(last.total - abs(total), 2)
                continue
            if not _usable_name(name) or total == 0:
                pending_qty = None
                continue
            if total < 0:  # an unlabelled negative line is a discount too
                if last is not None:
                    last.total = round(last.total + total, 2)
                continue
            last = ReceiptLine(name, total)
            if pending_qty is not None:
                last.qty, last.unit, last.unit_price = pending_qty[0], pending_qty[1], pending_qty[2]
                last_had_qty = True
            else:
                last_had_qty = False
            receipt.lines.append(last)
            pending_qty, pending_name = None, None
            continue

        name = _clean_name(line)
        if pending_qty is not None and _usable_name(name):
            # quantity line above but the price is unreadable ("11.12" OCR'd as "1114"): qty x unit price
            qty, unit, unit_price, line_total = pending_qty
            name = re.sub(r"\s+[\d.,]{3,7}\s*[A-Z]?$", "", name)
            last = ReceiptLine(name, line_total if line_total is not None else round(qty * unit_price, 2), qty, unit, unit_price)
            receipt.lines.append(last)
            last_had_qty, pending_qty, pending_name = True, None, None
            continue
        pending_name = name if _usable_name(name) else None

    receipt.lines = [line for line in receipt.lines if line.total > 0]
    return receipt


# ------------------------------------------------------------------ matching
def fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.lower())
    return "".join(c for c in text if not unicodedata.combining(c))


def tokens(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]+", fold(text)) if len(w) >= 3}


def _token_hit(word: str, others: set[str]) -> bool:
    # receipts abbreviate ("LAPT", "CIOC"): a 4+ letter prefix counts
    return word in others or (len(word) >= 4 and any(o.startswith(word) or word.startswith(o) for o in others if len(o) >= 4))


def match_score(receipt_name: str, item_name: str) -> float:
    a, b = tokens(receipt_name), tokens(item_name)
    if not a or not b:
        return 0.0
    hits = sum(1 for w in a if _token_hit(w, b))
    return hits / len(a)


def best_matches(receipt_name: str, names: Iterable[tuple[str, str]], limit: int = 3) -> list[tuple[str, float]]:
    """[(item id, score)] best first, for (id, name) pairs."""
    scored = [(item_id, match_score(receipt_name, name)) for item_id, name in names]
    scored = [s for s in scored if s[1] > 0]
    scored.sort(key=lambda s: -s[1])
    return scored[:limit]
