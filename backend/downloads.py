"""downloads.py — Content-Disposition header for file names that can hold any character."""
import re
from urllib.parse import quote


def attachment(filename: str, inline: bool = False) -> dict:
    plain = re.sub(r"[^A-Za-z0-9._-]+", "_", filename) or "download"
    kind = "inline" if inline else "attachment"
    return {"Content-Disposition": f"{kind}; filename={plain}; filename*=UTF-8''{quote(filename, safe='')}"}
