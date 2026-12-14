"""
CSV downloads that are safe to open in a spreadsheet.
"""
import csv
import io
from datetime import datetime


def safe_cell(value) -> str:
    """CSV cell text; text starting with = + - @ (or tab / CR) gets a leading quote so spreadsheets don't run it."""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def to_csv(header: list, rows: list) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(header)
    for row in rows:
        writer.writerow([safe_cell(v) for v in row])
    return buf.getvalue()
