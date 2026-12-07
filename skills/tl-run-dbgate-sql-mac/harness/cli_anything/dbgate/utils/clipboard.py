"""macOS clipboard helpers and conservative datagrid TSV parsing."""

from __future__ import annotations

import subprocess

__all__ = ["copy", "parse_datagrid_columns", "parse_datagrid_tsv", "paste"]


def copy(text: str) -> None:
    """Put ``text`` on the system clipboard via ``pbcopy``."""
    subprocess.run(
        ["pbcopy"],
        input=text,
        text=True,
        encoding="utf-8",
        check=True,
    )


def paste() -> str:
    """Return the current clipboard contents via ``pbpaste``."""
    completed = subprocess.run(
        ["pbpaste"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return completed.stdout


def _split_datagrid(text: str) -> tuple[list[str], list[str]]:
    """Split grid TSV into ``(headers, data_lines)``.

    Lines split on ``\\n``, ``\\r`` stripped, a trailing empty line
    dropped, cells split on the **literal tab** only. Empty input, no
    header, or a blank header row yields ``([], [])``.
    """
    if text == "":
        return [], []
    lines = [item.replace("\r", "") for item in text.split("\n")]
    if lines and lines[-1] == "":
        lines.pop()
    if not lines:
        return [], []
    headers = lines[0].split("\t")
    if headers == [""]:
        return [], []
    return headers, lines[1:]


def parse_datagrid_columns(text: str) -> list[str]:
    """Return the header cells of grid TSV text.

    Same line and tab rules as :func:`parse_datagrid_tsv`. Empty input
    or no header yields ``[]``. A header-only grid returns the headers.
    """
    headers, _data_lines = _split_datagrid(text)
    return headers


def parse_datagrid_tsv(text: str) -> list[dict[str, str]]:
    """Parse tab-separated datagrid clipboard text into row dicts.

    Conservative: split lines on ``\\n``, strip ``\\r``, drop a trailing
    empty line, split each line on the **literal tab** only. First row is
    headers. Extra cells without a header are dropped; missing cells
    become ``""``; duplicate headers keep the last value.

    Quoting / embedded newline-or-tab reconstruction is unverified and is
    **not** implemented. Empty input or no header yields ``[]``.
    """
    headers, data_lines = _split_datagrid(text)
    if not headers:
        return []
    rows: list[dict[str, str]] = []
    for raw in data_lines:
        cells = raw.split("\t")
        row: dict[str, str] = {}
        for index, header in enumerate(headers):
            row[header] = cells[index] if index < len(cells) else ""
        rows.append(row)
    return rows
