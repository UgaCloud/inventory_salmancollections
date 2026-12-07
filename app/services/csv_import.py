"""Helpers shared by the CSV bulk uploads."""
import csv
import io


def header_key(header):
    """'Price Level' / 'price-level' / ' PRICE_LEVEL ' -> 'price_level'."""
    return (header or '').strip().lower().replace(' ', '_').replace('-', '_')


def decode(data):
    """Bytes from an upload -> text; handles Excel's UTF-8 BOM and Latin-1 files."""
    if isinstance(data, str):
        return data.lstrip('﻿')
    try:
        return data.decode('utf-8-sig')
    except UnicodeDecodeError:
        return data.decode('latin-1')


def read_rows(data, columns):
    """
    Parse CSV `data` and map its headers onto `columns` ({name: [aliases]}).
    Returns (rows, found) where rows yields (line number, {name: stripped
    value}) for non-blank lines and found is {name: bool}.
    """
    reader = csv.DictReader(io.StringIO(decode(data)))
    headers = {header_key(h): h for h in (reader.fieldnames or [])}
    mapped = {name: next((headers[a] for a in aliases if a in headers), None) for name, aliases in columns.items()}

    def rows():
        for line, row in enumerate(reader, start=2):
            values = {name: (row.get(col) or '').strip() if col else '' for name, col in mapped.items()}
            if any(v.strip() for v in row.values() if isinstance(v, str)):
                yield line, values
    return rows(), {name: col is not None for name, col in mapped.items()}
