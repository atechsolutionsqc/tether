"""
csv_import.py — read an asset CSV. Used by the preview and by the import, so both always agree.

Rules:
  - An existing asset only gets the values that are filled in. A missing column or an
    empty cell changes nothing.
  - A row with a mistake is skipped as a whole and reported.
  - Numbers and dates that can be read in two ways are reported, never guessed.
"""
import csv
import io
import re
from datetime import date

from fastapi import HTTPException

from models.models import Asset

VALID_STATUSES = {"available", "deployed", "maintenance", "retired"}
TEXT_LIMITS = {"name": 200, "serial": 120, "model": 120, "manufacturer": 120, "notes": 2000}
KNOWN_COLS = {
    "asset_tag", "name", "serial", "model", "manufacturer", "status",
    "category", "location", "assigned_to", "purchase_date",
    "purchase_cost", "warranty_expiry", "notes",
}


def decode(raw: bytes) -> str:
    """UTF-8, UTF-16 (Excel "Unicode text") or Windows-1252 (Excel "CSV")."""
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        encodings = ("utf-16",)
    else:
        encodings = ("utf-8-sig", "cp1252")
    for enc in encodings:
        try:
            text = raw.decode(enc)
        except UnicodeDecodeError:
            continue
        if "\x00" not in text:
            return text
    raise HTTPException(400, "This file is not a readable CSV. Save it as 'CSV UTF-8' and try again.")


def parse_cost(value: str) -> float:
    """1200.50, 1,200.50, 1 200,50 and 1200,50 are clear. Raises ValueError for anything else."""
    v = re.sub(r"[\s\u00a0\u202f$€£]", "", value)
    if re.fullmatch(r"\d{1,3}(,\d{3})+(\.\d+)?", v):          # 1,200 or 1,200.50
        v = v.replace(",", "")
    elif re.fullmatch(r"\d{1,3}(\.\d{3})+,\d+", v):           # 1.200,50
        v = v.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"\d+,\d{1,2}", v):                     # 1200,50
        v = v.replace(",", ".")
    if re.fullmatch(r"[1-9]\d{0,2}(\.\d{3})+", v) or not re.fullmatch(r"\d+(\.\d*)?|\.\d+", v):
        raise ValueError(f"cost '{value}' is not a clear number")
    return float(v)


_SLASH = re.compile(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})")
_ISO = re.compile(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?:[ T].*)?")


def _day_first(values) -> bool | None:
    """Does this file write the day or the month first? None when nothing in the file tells."""
    found = set()
    for v in values:
        m = _SLASH.fullmatch(v)
        if m:
            a, b = int(m[1]), int(m[2])
            if a > 12 and b <= 12:
                found.add(True)
            elif b > 12 and a <= 12:
                found.add(False)
    return found.pop() if len(found) == 1 else None


def parse_date(value: str, day_first: bool | None) -> date:
    m = _ISO.fullmatch(value)
    try:
        if m:
            return date(int(m[1]), int(m[2]), int(m[3]))
        m = _SLASH.fullmatch(value)
        if m:
            a, b, y = int(m[1]), int(m[2]), int(m[3])
            if a > 12 or (day_first and b <= 12) or a == b:
                return date(y, b, a)
            if b > 12 or day_first is False:
                return date(y, a, b)
            raise ValueError(f"date '{value}' can be read in two ways, use YYYY-MM-DD")
    except ValueError as exc:
        if "two ways" in str(exc):
            raise
    raise ValueError(f"date '{value}' is not valid, use YYYY-MM-DD")


def read(raw: bytes, tenant_id: int, db) -> tuple[list, list, list]:
    """
    Returns (rows, errors, extra_columns). Nothing is written.
      row   = {"row", "asset_tag", "existing": Asset|None, "values": {...}, "custom": {label: text}}
      error = {"row", "asset_tag", "error"}
    """
    content = decode(raw)
    first = content.split("\n", 1)[0]
    delimiter = max(",;\t", key=first.count) if first else ","
    reader = csv.DictReader(io.StringIO(content), delimiter=delimiter)
    try:
        reader.fieldnames = [(c or "").strip() for c in (reader.fieldnames or [])]
        reader.fieldnames = [c.lower() if c.lower() in KNOWN_COLS else c for c in reader.fieldnames]
        lines = [(reader.line_num, r) for r in reader]
    except csv.Error as exc:
        raise HTTPException(400, f"This file is not a readable CSV: {exc}")
    if "asset_tag" not in reader.fieldnames:
        raise HTTPException(400, "The file needs a column named asset_tag")
    twice = {c for c in reader.fieldnames if c and reader.fieldnames.count(c) > 1}
    if twice:
        raise HTTPException(400, f"Column used twice: {', '.join(sorted(twice))}")
    extra = [c for c in reader.fieldnames if c and c not in KNOWN_COLS]
    too_long = [c for c in extra if len(c) > 80]
    if too_long:
        raise HTTPException(400, f"Column name is too long: {too_long[0][:80]}…")

    def cell(row, col):
        value = row.get(col)
        return value.strip() if isinstance(value, str) else ""

    day_first = _day_first(cell(r, c) for _, r in lines for c in ("purchase_date", "warranty_expiry"))
    existing = {a.asset_tag: a for a in db.query(Asset).filter(Asset.tenant_id == tenant_id)}

    rows, errors, seen = [], [], {}
    for number, row in lines:
        tag = cell(row, "asset_tag")

        def fail(message):
            errors.append({"row": number, "asset_tag": tag, "error": message})

        if not tag:
            fail("missing asset_tag")
            continue
        if len(tag) > 100:
            fail("asset_tag is longer than 100 characters")
            continue
        if tag in seen:
            fail(f"asset_tag is already used in row {seen[tag]}")
            continue
        seen[tag] = number

        values, problems = {}, []
        for col, limit in TEXT_LIMITS.items():
            v = cell(row, col)
            if len(v) > limit:
                problems.append(f"{col} is longer than {limit} characters")
            elif v:
                values[col] = v
        for col in ("category", "location", "assigned_to"):
            v = cell(row, col)
            if len(v) > 120:
                problems.append(f"{col} is longer than 120 characters")
            elif v:
                values[col] = v
        status = cell(row, "status").lower()
        if status and status not in VALID_STATUSES:
            problems.append(f"invalid status '{status}'")
        elif status:
            values["status"] = status
        for col in ("purchase_date", "warranty_expiry"):
            v = cell(row, col)
            if v:
                try:
                    values[col] = parse_date(v, day_first)
                except ValueError as exc:
                    problems.append(str(exc))
        v = cell(row, "purchase_cost")
        if v:
            try:
                values["purchase_cost"] = parse_cost(v)
            except ValueError as exc:
                problems.append(str(exc))
        if problems:
            fail("; ".join(problems))
            continue
        rows.append({"row": number, "asset_tag": tag, "existing": existing.get(tag), "values": values,
                     "custom": {c: cell(row, c) for c in extra if cell(row, c)}})
    return rows, errors, extra


def changes(row: dict, custom_now: dict) -> list:
    """What this row would change on an existing asset, for the preview."""
    a = row["existing"]
    now = {
        "name": a.name, "serial": a.serial, "model": a.model, "manufacturer": a.manufacturer,
        "status": a.status, "notes": a.notes, "purchase_date": a.purchase_date,
        "purchase_cost": a.purchase_cost, "warranty_expiry": a.warranty_expiry,
        "category": a.category.name if a.category else "",
        "location": a.location.name if a.location else "",
        "assigned_to": a.assigned_to.name if a.assigned_to else "",
    }
    out = [{"field": k, "from": str(now[k] if now[k] is not None else ""), "to": str(v)}
           for k, v in row["values"].items() if v != (now[k] if now[k] is not None else "")]
    out += [{"field": k, "from": custom_now.get(k, ""), "to": v}
            for k, v in row["custom"].items() if v != custom_now.get(k, "")]
    return out
