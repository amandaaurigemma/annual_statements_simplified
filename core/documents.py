from __future__ import annotations

import math
import struct
import zlib
from collections.abc import Iterable
from dataclasses import dataclass, replace
from decimal import Decimal
from html import escape
from pathlib import Path
from typing import BinaryIO

import pypdfium2 as pdfium
from pypdf import PdfWriter
from reportlab.lib.colors import HexColor
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas
from reportlab.platypus import Paragraph, Table, TableStyle

from core.models import WORKPLACE_GIVING_WITHOUT_INDIVIDUAL, Donor, Gift, LayoutResult
from core.templates import TemplateManifest, cover_letter_blocks
from core.utils import (
    DeliveryMethod,
    LEADING_FACTOR,
    POINTS_PER_INCH,
    TemplateError,
    format_currency,
    format_mm_dd_yyyy,
)

# Page layout


_ALIGN_MAP = {"left": 0, "center": 1, "right": 2, "justify": 4}
_SIGNATURE_MAX_HEIGHT_IN = 0.5


def _safe_font_name(font_name: str) -> str:
    try:
        pdfmetrics.getFont(font_name)
        return font_name
    except KeyError:
        return "Helvetica"


def measure_paragraph_height(
    text: str, width_pt: float, font_name: str, font_size: float, align: str = "left"
) -> float:
    if not text.strip():
        return 0.0
    style = ParagraphStyle(
        "measure",
        fontName=_safe_font_name(font_name),
        fontSize=font_size,
        leading=font_size * LEADING_FACTOR,
        alignment=_ALIGN_MAP.get(align, 0),
    )
    xml_text = text.replace("\r\n", "\n").replace("\n", "<br/>")
    paragraph = Paragraph(xml_text, style)
    _, height = paragraph.wrap(width_pt, 1_000_000)
    return height


def measure_image_height(image_path: Path, max_height_in: float, content_width_pt: float) -> float:
    if not image_path.exists():
        return 0.0
    reader = ImageReader(str(image_path))
    img_w, img_h = reader.getSize()
    scaled_h = content_width_pt * (img_h / img_w)
    cap = max_height_in * POINTS_PER_INCH
    return min(scaled_h, cap)


def available_height(
    page_height_pt: float,
    margin_top_pt: float,
    margin_bottom_pt: float,
    header_img_h_pt: float,
    footer_img_h_pt: float,
    intro_h_pt: float,
    closing_h_pt: float,
    ira_footnote_h_pt: float,
    block_gap_pt: float,
    table_gap_pt: float,
) -> float:
    gaps = block_gap_pt * 2 + table_gap_pt
    return (
        page_height_pt
        - margin_top_pt
        - margin_bottom_pt
        - header_img_h_pt
        - footer_img_h_pt
        - intro_h_pt
        - closing_h_pt
        - ira_footnote_h_pt
        - gaps
    )


def _row_height(font_size: float, row_pad_pt: float) -> float:
    return font_size * LEADING_FACTOR + 2 * row_pad_pt


def single_table_height(
    n_rows: int, font_size: float, row_pad_pt: float, show_totals: bool
) -> float:
    row_h = _row_height(font_size, row_pad_pt)
    header_h = row_h
    total_h = row_h if show_totals else 0.0
    return header_h + n_rows * row_h + total_h


def split_table_height(
    n_rows: int, font_size: float, row_pad_pt: float, show_totals: bool
) -> tuple[float, int, int]:
    left_rows = math.ceil(n_rows / 2)
    right_rows = n_rows - left_rows
    left_h = single_table_height(left_rows, font_size, row_pad_pt, show_totals=False)
    right_h = single_table_height(right_rows, font_size, row_pad_pt, show_totals=show_totals)
    return max(left_h, right_h), left_rows, right_rows


@dataclass(frozen=True)
class FitParams:
    font_size: float
    min_font_size: float
    font_step: float
    row_pad_pt: float
    min_row_pad_pt: float
    show_totals: bool = True


def _font_rungs(params: FitParams) -> list[float]:
    rungs = []
    f = params.font_size
    while f >= params.min_font_size - 1e-9:
        rungs.append(round(f, 4))
        f -= params.font_step
    if not rungs or rungs[-1] > params.min_font_size:
        rungs.append(params.min_font_size)
    return rungs


def _pad_rungs(params: FitParams) -> list[float]:
    rungs = []
    p = params.row_pad_pt
    while p >= params.min_row_pad_pt - 1e-9:
        rungs.append(round(p, 4))
        p -= 0.5
    if not rungs or rungs[-1] > params.min_row_pad_pt:
        rungs.append(params.min_row_pad_pt)
    return rungs


def fit_gift_table(n_rows: int, avail_height_pt: float, params: FitParams) -> LayoutResult:
    if n_rows == 0:
        return LayoutResult(
            mode="single", font_size=params.font_size, row_pad_pt=params.row_pad_pt, page_count=1
        )

    for font_size in _font_rungs(params):
        for row_pad_pt in _pad_rungs(params):
            single_h = single_table_height(n_rows, font_size, row_pad_pt, params.show_totals)
            if single_h <= avail_height_pt:
                return LayoutResult(
                    mode="single",
                    font_size=font_size,
                    row_pad_pt=row_pad_pt,
                    page_count=1,
                    measured_heights={"table": single_h},
                )
            split_h, left_rows, right_rows = split_table_height(
                n_rows, font_size, row_pad_pt, params.show_totals
            )
            if split_h <= avail_height_pt:
                return LayoutResult(
                    mode="split",
                    font_size=font_size,
                    row_pad_pt=row_pad_pt,
                    page_count=1,
                    left_rows=left_rows,
                    right_rows=right_rows,
                    measured_heights={"table": split_h},
                )

    min_font = params.min_font_size
    min_pad = params.min_row_pad_pt
    row_h = _row_height(min_font, min_pad)
    header_h = row_h
    total_row_h = row_h if params.show_totals else 0.0

    fittable_body = max(avail_height_pt - header_h - total_row_h, 0.0)
    rows_per_column = max(int(fittable_body // row_h), 0)
    page1_rows = min(n_rows, rows_per_column * 2)
    left_rows = math.ceil(page1_rows / 2)
    right_rows = page1_rows - left_rows
    overflow_rows = n_rows - page1_rows
    if page1_rows == 0:

        overflow_rows = n_rows
        left_rows = right_rows = 0

    return LayoutResult(
        mode="overflow",
        font_size=min_font,
        row_pad_pt=min_pad,
        page_count=2,
        left_rows=left_rows,
        right_rows=right_rows,
        overflow_rows=overflow_rows,
        measured_heights={"page1_rows": page1_rows},
    )


# PDF rendering


_FONTS_REGISTERED = False


def register_fonts(fonts_dir: Path) -> str:
    global _FONTS_REGISTERED
    regular = fonts_dir / "Carlito-Regular.ttf"
    bold = fonts_dir / "Carlito-Bold.ttf"
    italic = fonts_dir / "Carlito-Italic.ttf"
    if regular.exists() and bold.exists() and italic.exists():
        if not _FONTS_REGISTERED:
            pdfmetrics.registerFont(TTFont("Carlito", str(regular)))
            pdfmetrics.registerFont(TTFont("Carlito-Bold", str(bold)))
            pdfmetrics.registerFont(TTFont("Carlito-Italic", str(italic)))
            pdfmetrics.registerFontFamily(
                "Carlito", normal="Carlito", bold="Carlito-Bold", italic="Carlito-Italic"
            )
            _FONTS_REGISTERED = True
        return "Carlito"
    return "Helvetica"


def _resolve_font(manifest: TemplateManifest, fonts_dir: Path) -> str:
    requested = manifest.raw.get("fonts", {}).get("family", "Helvetica")
    if requested == "Carlito":
        return register_fonts(fonts_dir)
    return "Helvetica"


def _in(v: float) -> float:
    return v * POINTS_PER_INCH


@dataclass(frozen=True)
class PageGeometry:
    width_pt: float
    height_pt: float
    margin_top_pt: float
    margin_bottom_pt: float
    margin_left_pt: float
    margin_right_pt: float

    @property
    def content_width_pt(self) -> float:
        return self.width_pt - self.margin_left_pt - self.margin_right_pt


def _page_geometry(manifest: TemplateManifest) -> PageGeometry:
    page = manifest.raw.get("page", {})
    margins = page.get("margin_in", {})
    return PageGeometry(
        width_pt=_in(8.5),
        height_pt=_in(11.0),
        margin_top_pt=_in(margins.get("top", 0.5)),
        margin_bottom_pt=_in(margins.get("bottom", 0.5)),
        margin_left_pt=_in(margins.get("left", 0.75)),
        margin_right_pt=_in(margins.get("right", 0.75)),
    )


def _draw_image_top(
    c: canvas.Canvas,
    image_path: Path,
    geo: PageGeometry,
    top_y: float,
    max_height_in: float,
    align: str = "center",
    *,
    x_offset_in: float = 0.0,
) -> float:
    if not image_path.exists():
        return 0.0
    reader = ImageReader(str(image_path))
    img_w, img_h = reader.getSize()
    h = measure_image_height(image_path, max_height_in, geo.content_width_pt)
    w = h * (img_w / img_h)
    if w > geo.content_width_pt:
        w = geo.content_width_pt
        h = w * (img_h / img_w)
    remaining_width = geo.content_width_pt - w
    offset = {"center": remaining_width / 2, "right": remaining_width}.get(align, 0)
    x = geo.margin_left_pt + offset + _in(x_offset_in)
    y = top_y - h
    c.drawImage(reader, x, y, width=w, height=h, preserveAspectRatio=True, mask="auto")
    return h


def _paragraph(
    text: str,
    font_name: str,
    size: float,
    color: str,
    align: str = "left",
    *,
    bullet: bool = False,
    leading: float | None = None,
) -> Paragraph:
    style = ParagraphStyle(
        "body",
        fontName=font_name,
        fontSize=size,
        leading=size * LEADING_FACTOR if leading is None else leading,
        textColor=HexColor(color),
        alignment=_ALIGN_MAP.get(align, 0),
        leftIndent=26 if bullet else 0,
        bulletIndent=12 if bullet else 0,
        bulletFontName=font_name,
        bulletFontSize=size,
    )
    xml_text = text.replace("\r\n", "\n").replace("\n", "<br/>")
    return Paragraph(xml_text, style, bulletText="•" if bullet else None)


def _build_gift_table_rows(gifts: tuple[Gift, ...], labels: dict) -> list[list[str]]:
    rows = [
        [
            labels.get("date", "Date"),
            labels.get("amount", "Gift Amount"),
            labels.get("receipt", "Receipt Amount"),
        ]
    ]
    for g in gifts:
        rows.append(
            [
                format_mm_dd_yyyy(g.date),
                format_currency(g.amount) + g.ira_marker,
                format_currency(g.receipt_amount),
            ]
        )
    return rows


def _ira_footnotes(gifts: tuple[Gift, ...], style: dict) -> str:
    owners = {gift.ira_marker: gift.ira_owner_name for gift in gifts if gift.is_ira}
    lines = []
    for marker, name in sorted(owners.items()):
        if name:
            wording = style.get(
                "ira_owner_footnote", "Gift made via {name}'s IRA Qualified Charitable Distribution."
            )
            lines.append(f"{marker} {wording.replace('{name}', escape(name))}")
        elif legacy_note := style.get("ira_footnote", ""):
            lines.append(legacy_note)
    return "\n".join(lines)


def _gift_table(
    rows: list[list[str]],
    width: float,
    font_size: float,
    row_pad_pt: float,
    style: dict,
    col_fracs: tuple[float, float, float],
    totals_row: list[str] | None,
    *,
    title: str = "",
) -> Table:
    col_widths = [width * fraction for fraction in col_fracs]
    header_index = int(bool(title))
    all_rows = rows + ([totals_row] if totals_row else [])
    if title:
        heading = _paragraph(escape(title), "Helvetica-Bold", font_size, "#1a1a1a")
        all_rows.insert(0, [heading, "", ""])
    table = Table(all_rows, colWidths=col_widths, repeatRows=header_index + 1)
    grid_color = HexColor(style.get("grid_color", "#c9c9c9"))
    commands = [
        ("FONTSIZE", (0, 0), (-1, -1), font_size),
        ("TOPPADDING", (0, 0), (-1, -1), row_pad_pt),
        ("BOTTOMPADDING", (0, 0), (-1, -1), row_pad_pt),
        ("GRID", (0, header_index), (-1, -1), 0.5, grid_color),
        ("ALIGN", (1, 0), (-1, -1), "RIGHT"),
    ]
    if title:
        commands.append(("SPAN", (0, 0), (-1, 0)))
    if rows:
        commands.extend(
            [
                (
                    "BACKGROUND",
                    (0, header_index),
                    (-1, header_index),
                    HexColor(style.get("header_bg", "#f0efe9")),
                ),
                ("FONTNAME", (0, header_index), (-1, header_index), "Helvetica-Bold"),
            ]
        )
    if totals_row:
        commands.extend(
            [
                ("BACKGROUND", (0, -1), (-1, -1), HexColor("#fff0c2")),
                ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
            ]
        )
        # Keep the total with the final gift when the table continues on another page.
        commands.append(("NOSPLIT", (0, -2), (-1, -1)))
    table.setStyle(TableStyle(commands))
    return table


def _draw_table(
    c: canvas.Canvas,
    rows: list[list[str]],
    x: float,
    top_y: float,
    width: float,
    font_size: float,
    row_pad_pt: float,
    style: dict,
    col_fracs: tuple[float, float, float],
    totals_row: list[str] | None,
) -> float:
    table = _gift_table(rows, width, font_size, row_pad_pt, style, col_fracs, totals_row)
    _, h = table.wrap(width, 1_000_000)
    table.drawOn(c, x, top_y - h)
    return h


def _workplace_gift_sections(
    donor: Donor,
) -> list[list[tuple[str, tuple[Gift, ...]]]]:
    gifts = donor.gifts
    workplace = tuple(gift for gift in gifts if gift.is_workplace_giving)
    if not workplace:
        return []

    directed = tuple(gift for gift in workplace if gift.is_individual)
    other = tuple(gift for gift in gifts if not gift.is_workplace_giving)
    if not directed:
        if other:
            return [[("All Other Giving", other)], [("Matching Gift from Company", workplace)]]
        raise ValueError(WORKPLACE_GIVING_WITHOUT_INDIVIDUAL)

    first_name = donor.merge_fields.get("First Name", "").strip()
    title = (
        f"Directed via {first_name}'s Workplace Giving"
        if first_name
        else "Directed via Workplace Giving"
    )
    workplace_sections = [(title, directed)]
    matching = tuple(gift for gift in workplace if not gift.is_individual)
    if matching:
        workplace_sections.append(("Matching Gift from Company", matching))

    sections = [workplace_sections]
    if other:
        sections.append([("All Other Giving", other)])
    return sections


@dataclass(frozen=True)
class _GiftTablePlacement:
    table: Table
    x: float
    top_offset: float
    height: float


def _grouped_gift_pages(
    sections: list[list[tuple[str, tuple[Gift, ...]]]],
    width: float,
    first_page_height: float,
    continuation_height: float,
    table_gap: float,
    params: FitParams,
    style: dict,
    col_fracs: tuple[float, float, float],
    *,
    single_page: bool = False,
) -> list[list[_GiftTablePlacement]]:
    gutter = style.get("split_divider", {}).get("gutter_pt", 14)
    labels = style.get("header_labels", {})
    for font_size in _font_rungs(params):
        for row_pad in _pad_rungs(params):
            bands = []
            for band in sections:
                column_width = (width - gutter) / 2 if len(band) == 2 else width
                columns = []
                for column, (title, gifts) in enumerate(band):
                    totals = None
                    if params.show_totals:
                        totals = [
                            style.get("totals_label", "Total"),
                            format_currency(sum((gift.amount for gift in gifts), Decimal("0"))),
                            format_currency(
                                sum((gift.receipt_amount for gift in gifts), Decimal("0"))
                            ),
                        ]
                    table = _gift_table(
                        _build_gift_table_rows(gifts, labels),
                        column_width,
                        font_size,
                        row_pad,
                        style,
                        col_fracs,
                        totals,
                        title=title,
                    )
                    columns.append((table, column * (column_width + gutter), column_width))
                bands.append(columns)

            page, remaining = _place_grouped_gift_tables(bands, first_page_height, table_gap)
            if not remaining:
                return [page]

    if single_page:
        raise TemplateError("The giving summary cannot fit on one page.")

    return _continue_gift_tables(page, remaining, continuation_height, table_gap)


def _continue_gift_tables(
    page: list[_GiftTablePlacement],
    remaining: list[list[tuple[Table, float, float]]],
    continuation_height: float,
    table_gap: float,
) -> list[list[_GiftTablePlacement]]:
    pages = [page]
    while remaining:
        page, remaining = _place_grouped_gift_tables(remaining, continuation_height, table_gap)
        if not page:
            raise TemplateError("The gift tables cannot fit in the statement page area.")
        pages.append(page)
    return pages


def _place_grouped_gift_tables(
    bands: list[list[tuple[Table, float, float]]], available: float, table_gap: float
) -> tuple[list[_GiftTablePlacement], list[list[tuple[Table, float, float]]]]:
    placements = []
    top_offset = 0.0
    for index, band in enumerate(bands):
        remaining = []
        band_height = 0.0
        for table, x, width in band:
            _, height = table.wrap(width, 1_000_000)
            if height > available - top_offset:
                parts = table.split(width, available - top_offset)
                if not parts:
                    remaining.append((table, x, width))
                    continue
                table, rest = parts
                remaining.append((rest, x, width))
                _, height = table.wrap(width, 1_000_000)
            placements.append(_GiftTablePlacement(table, x, top_offset, height))
            band_height = max(band_height, height)
        if remaining:
            return placements, [remaining, *bands[index + 1 :]]
        top_offset += band_height + table_gap
    return placements, []


def build_statement_pdf(
    donor: Donor,
    rendered_intro: str,
    rendered_closing: str,
    manifest: TemplateManifest,
    fonts_dir: Path,
    out_path: Path,
    *,
    statement_year: int,
    rendered_summary: str = "",
    single_page: bool = False,
) -> Path:
    workplace_sections = _workplace_gift_sections(donor)
    font_name = _resolve_font(manifest, fonts_dir)
    geo = _page_geometry(manifest)
    style = manifest.raw
    fonts_cfg = style.get("fonts", {})
    base_size = fonts_cfg.get("base_size", 10.5)
    color = fonts_cfg.get("color", "#1a1a1a")
    spacing = style.get("spacing", {})
    block_gap = spacing.get("block_gap_pt", 10)
    table_gap = spacing.get("table_gap_pt", 12)
    header_cfg = style.get("header_image", {})
    footer_cfg = style.get("footer_image", {})
    gift_cfg = style.get("gift_table", {})
    cols = gift_cfg.get("columns", {})
    col_fracs = (
        cols.get("date_frac", 0.26),
        cols.get("amount_frac", 0.37),
        cols.get("receipt_frac", 0.37),
    )

    header_path = manifest.asset_path(header_cfg["file"]) if header_cfg.get("file") else None
    footer_path = manifest.asset_path(footer_cfg["file"]) if footer_cfg.get("file") else None
    header_h = (
        measure_image_height(
            header_path, header_cfg.get("max_height_in", 1.1), geo.content_width_pt
        )
        if header_path
        else 0.0
    )
    footer_h = (
        measure_image_height(
            footer_path, footer_cfg.get("max_height_in", 0.8), geo.content_width_pt
        )
        if footer_path
        else 0.0
    )

    intro_h = measure_paragraph_height(
        rendered_intro,
        geo.content_width_pt,
        font_name,
        base_size,
        style.get("text_align", {}).get("intro", "left"),
    )
    signature_path = manifest.block_path("signature.txt").with_suffix(".png")
    signature_h = measure_image_height(
        signature_path, _SIGNATURE_MAX_HEIGHT_IN, geo.content_width_pt
    )
    signature = escape(manifest.read_block("signature.txt").strip())
    closing_align = style.get("text_align", {}).get("closing", "left")
    closing_h = measure_paragraph_height(
        signature,
        geo.content_width_pt,
        font_name,
        base_size,
        closing_align,
    )
    ira_footnote_text = _ira_footnotes(donor.gifts, style)
    ira_footnote = None
    ira_h = 0.0
    if ira_footnote_text:
        ira_footnote = _paragraph(ira_footnote_text, font_name, base_size - 1, color)
        _, ira_h = ira_footnote.wrap(geo.content_width_pt, 1_000_000)

    tax_paragraph = None
    tax_height = 0.0
    if rendered_closing.strip():
        tax_paragraph = _paragraph(
            rendered_closing.strip(), font_name, base_size - 2, color, "center"
        )
        _, tax_height = tax_paragraph.wrap(geo.content_width_pt, 1_000_000)
        closing_h += block_gap + tax_height
    if footer_h:
        closing_h += block_gap

    summary = None
    summary_height = 0.0
    if rendered_summary.strip():
        summary = _paragraph(rendered_summary, font_name, base_size, color)
        _, summary_height = summary.wrap(geo.content_width_pt, 1_000_000)
        closing_h += summary_height + block_gap
    after_table = [(ira_footnote, ira_h), (summary, summary_height)]

    avail = available_height(
        geo.height_pt,
        geo.margin_top_pt,
        geo.margin_bottom_pt,
        header_h,
        footer_h,
        intro_h,
        closing_h + signature_h,
        ira_h,
        block_gap,
        table_gap,
    )
    if header_path and ira_footnote is not None and rendered_intro.strip():
        avail -= block_gap

    params = FitParams(
        font_size=gift_cfg.get("font_size", 9.5),
        min_font_size=gift_cfg.get("min_font_size", 8.0),
        font_step=gift_cfg.get("font_step", 0.5),
        row_pad_pt=gift_cfg.get("row_pad_pt", 3.0),
        min_row_pad_pt=gift_cfg.get("min_row_pad_pt", 1.5),
        show_totals=gift_cfg.get("show_totals", True),
    )
    layout: LayoutResult = fit_gift_table(len(donor.gifts), avail, params)
    empty_text = gift_cfg.get("empty_text", "No gifts recorded.").replace(
        "{{Statement Year}}", str(statement_year)
    )
    continuation_heading = _paragraph(
        f"Statement continued — {escape(donor.addressee)}", font_name, base_size, color
    )
    _, continuation_h = continuation_heading.wrap(geo.content_width_pt, 1_000_000)
    page_height = geo.height_pt - geo.margin_top_pt - geo.margin_bottom_pt
    ending_height = footer_h + closing_h + signature_h + table_gap
    if ira_footnote is not None:
        ending_height += ira_h + block_gap
    first_page_height = page_height - ending_height
    if header_path:
        first_page_height -= header_h + block_gap
    if rendered_intro.strip():
        first_page_height -= intro_h + block_gap
    continuation_height = page_height - ending_height - continuation_h - block_gap
    table_pages = []
    if workplace_sections:
        table_pages = _grouped_gift_pages(
            workplace_sections,
            geo.content_width_pt,
            first_page_height,
            continuation_height,
            table_gap,
            params,
            gift_cfg,
            col_fracs,
            single_page=single_page,
        )
    elif single_page:
        if layout.mode == "overflow" or (
            not donor.gifts
            and measure_paragraph_height(empty_text, geo.content_width_pt, font_name, base_size)
            > avail
        ):
            raise TemplateError("The giving summary cannot fit on one page.")

    labels = gift_cfg.get("header_labels", {})
    all_rows = _build_gift_table_rows(donor.gifts, labels)
    totals_row = None
    if gift_cfg.get("show_totals", True):
        totals_row = [
            gift_cfg.get("totals_label", "Total"),
            format_currency(donor.total_amount),
            format_currency(donor.total_receipt),
        ]

    if not workplace_sections and layout.mode == "overflow":
        width = geo.content_width_pt
        table = _gift_table(
            all_rows, width, layout.font_size, layout.row_pad_pt, gift_cfg, col_fracs, totals_row
        )
        page, remaining = _place_grouped_gift_tables(
            [[(table, 0, width)]], first_page_height, table_gap
        )
        table_pages = _continue_gift_tables(page, remaining, continuation_height, table_gap)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    c = canvas.Canvas(str(out_path), pagesize=(geo.width_pt, geo.height_pt))

    def _draw_page(
        rows_slice: list[list[str]],
        is_first: bool,
        is_last: bool,
        sub_totals_row: list[str] | None,
        grouped_tables: list[_GiftTablePlacement] | None = None,
    ):
        cursor_y = geo.height_pt - geo.margin_top_pt
        if is_first and header_path:
            drawn = _draw_image_top(
                c, header_path, geo, cursor_y, header_cfg.get("max_height_in", 1.1)
            )
            cursor_y -= drawn + block_gap
        elif not is_first:
            _, h = continuation_heading.wrap(geo.content_width_pt, 1_000_000)
            continuation_heading.drawOn(c, geo.margin_left_pt, cursor_y - h)
            cursor_y -= h + block_gap

        if is_first and rendered_intro.strip():
            p = _paragraph(
                rendered_intro,
                font_name,
                base_size,
                color,
                style.get("text_align", {}).get("intro", "left"),
            )
            w, h = p.wrap(geo.content_width_pt, 1_000_000)
            p.drawOn(c, geo.margin_left_pt, cursor_y - h)
            cursor_y -= h + block_gap

        if grouped_tables is not None:
            for placement in grouped_tables:
                placement.table.drawOn(
                    c,
                    geo.margin_left_pt + placement.x,
                    cursor_y - placement.top_offset - placement.height,
                )
            if grouped_tables:
                cursor_y -= max(p.top_offset + p.height for p in grouped_tables) + table_gap
        elif not rows_slice or len(rows_slice) <= 1:
            p = _paragraph(empty_text, font_name, base_size, color)
            w, h = p.wrap(geo.content_width_pt, 1_000_000)
            p.drawOn(c, geo.margin_left_pt, cursor_y - h)
            cursor_y -= h + table_gap
        elif layout.mode == "split" and is_last:
            gutter = gift_cfg.get("split_divider", {}).get("gutter_pt", 14)
            half_w = (geo.content_width_pt - gutter) / 2
            left_rows = [rows_slice[0]] + rows_slice[1 : 1 + layout.left_rows]
            right_start = 1 + layout.left_rows
            right_rows = [rows_slice[0]] + rows_slice[right_start : right_start + layout.right_rows]
            h_left = _draw_table(
                c,
                left_rows,
                geo.margin_left_pt,
                cursor_y,
                half_w,
                layout.font_size,
                layout.row_pad_pt,
                gift_cfg,
                col_fracs,
                None,
            )
            h_right = _draw_table(
                c,
                right_rows,
                geo.margin_left_pt + half_w + gutter,
                cursor_y,
                half_w,
                layout.font_size,
                layout.row_pad_pt,
                gift_cfg,
                col_fracs,
                sub_totals_row,
            )
            cursor_y -= max(h_left, h_right) + table_gap
        else:
            h = _draw_table(
                c,
                rows_slice,
                geo.margin_left_pt,
                cursor_y,
                geo.content_width_pt,
                layout.font_size,
                layout.row_pad_pt,
                gift_cfg,
                col_fracs,
                sub_totals_row if is_last else None,
            )
            cursor_y -= h + table_gap

        if is_last:
            for paragraph, height in after_table:
                if paragraph is not None:
                    paragraph.drawOn(c, geo.margin_left_pt, cursor_y - height)
                    cursor_y -= height + block_gap

        if is_last and signature_h:
            cursor_y -= _draw_image_top(
                c, signature_path, geo, cursor_y, _SIGNATURE_MAX_HEIGHT_IN, closing_align
            )

        if is_last and signature:
            p = _paragraph(signature, font_name, base_size, color, closing_align)
            w, h = p.wrap(geo.content_width_pt, 1_000_000)
            p.drawOn(c, geo.margin_left_pt, cursor_y - h)
            cursor_y -= h

        if is_last and tax_paragraph is not None:
            tax_paragraph.drawOn(c, geo.margin_left_pt, cursor_y - block_gap - tax_height)

        if is_last and footer_path:
            _draw_image_top(
                c,
                footer_path,
                geo,
                geo.margin_bottom_pt + footer_h,
                footer_cfg.get("max_height_in", 0.8),
                footer_cfg.get("align", "center"),
                x_offset_in=footer_cfg.get("x_offset_in", 0.0),
            )

    if table_pages:
        for index, tables in enumerate(table_pages):
            if index:
                c.showPage()
            _draw_page([], index == 0, index == len(table_pages) - 1, None, tables)
    else:
        _draw_page(all_rows, is_first=True, is_last=True, sub_totals_row=totals_row)

    c.showPage()
    c.save()
    return out_path


def build_cover_letter_pdf(
    donor: Donor,
    rendered_cover_body: str,
    manifest: TemplateManifest,
    fonts_dir: Path,
    today_long: str,
    out_path: Path,
    *,
    rendered_postscript: str = "",
) -> Path:
    font_name = _resolve_font(manifest, fonts_dir)
    geo = _page_geometry(manifest)
    style = manifest.raw
    fonts_cfg = style.get("fonts", {})
    base_size = fonts_cfg.get("base_size", 10.5)
    color = fonts_cfg.get("color", "#1a1a1a")
    cover_cfg = style.get("cover_letter", {})
    header_cfg = style.get("header_image", {})
    cover_header = manifest.asset_path("assets/cover_header.png")
    if cover_cfg.get("header_image"):
        cover_header = manifest.asset_path(cover_cfg["header_image"])
    header_path = (
        cover_header
        if cover_header.exists()
        else (manifest.asset_path(header_cfg["file"]) if header_cfg.get("file") else None)
    )
    footer_cfg = style.get("footer_image", {})
    footer_path = manifest.asset_path(footer_cfg["file"]) if footer_cfg.get("file") else None
    footer_max_height = footer_cfg.get("max_height_in", 0.8)
    footer_height = (
        measure_image_height(footer_path, footer_max_height, geo.content_width_pt)
        if footer_path
        else 0.0
    )
    footer_gap = 8
    footer_top = geo.margin_bottom_pt + footer_height
    # Let the footer use the lower page margin when a donor's address wraps.
    min_footer_top = min(geo.margin_bottom_pt, _in(0.25)) + footer_height
    content_bottom = min_footer_top + footer_gap if footer_height else geo.margin_bottom_pt
    masthead_gap = 12
    artwork_offset = min(_in(0.125), geo.margin_left_pt)
    artwork_geo = replace(
        geo,
        margin_left_pt=geo.margin_left_pt - artwork_offset,
        margin_right_pt=geo.margin_right_pt + artwork_offset,
    )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    c = canvas.Canvas(str(out_path), pagesize=(geo.width_pt, geo.height_pt))
    cursor_y = geo.height_pt - geo.margin_top_pt
    if header_path and header_path.exists():
        drawn = _draw_image_top(
            c, header_path, artwork_geo, cursor_y, header_cfg.get("max_height_in", 1.1)
        )
        cursor_y -= drawn + masthead_gap

    if cover_cfg.get("date_line", True):
        p = _paragraph(today_long, font_name, base_size, color)
        w, h = p.wrap(geo.content_width_pt, 1_000_000)
        p.drawOn(c, geo.margin_left_pt, cursor_y - h)
        cursor_y -= h + masthead_gap

    addr_lines = [donor.addressee, *donor.address_lines, f"{donor.city}, {donor.state} {donor.zip}"]
    addr_text = "<br/>".join(escape(line) for line in addr_lines)
    p = Paragraph(
        addr_text,
        ParagraphStyle(
            "addr",
            fontName=font_name,
            fontSize=base_size,
            leading=base_size * LEADING_FACTOR,
            textColor=HexColor(color),
        ),
    )
    w, h = p.wrap(geo.content_width_pt, 1_000_000)
    p.drawOn(c, geo.margin_left_pt, cursor_y - h)
    text_bottom = cursor_y - h
    cursor_y -= h + masthead_gap

    paragraph_gap = style.get("spacing", {}).get("paragraph_gap_pt", 6) + 2

    def draw_cover_text(text: str, size: float, *, bullet: bool = False) -> None:
        nonlocal cursor_y, text_bottom
        paragraph = _paragraph(
            text, font_name, size, color, bullet=bullet, leading=base_size * LEADING_FACTOR
        )
        _, height = paragraph.wrap(geo.content_width_pt, 1_000_000)
        cursor_y -= height
        if cursor_y < content_bottom:
            raise TemplateError(f"Template {manifest.id}: cover letter exceeds one page")
        paragraph.drawOn(c, geo.margin_left_pt, cursor_y)
        text_bottom = cursor_y

    def draw_cover_blocks(text: str, size: float) -> None:
        nonlocal cursor_y
        for is_list, lines in cover_letter_blocks(text):
            if is_list:
                for line in lines:
                    draw_cover_text(line, size, bullet=True)
            else:
                draw_cover_text("\n".join(lines), size)
            cursor_y -= paragraph_gap

    draw_cover_blocks(rendered_cover_body, base_size)

    signature_path = manifest.block_path("signature.txt").with_suffix(".png")
    signature_height = _draw_image_top(
        c, signature_path, geo, cursor_y, _SIGNATURE_MAX_HEIGHT_IN, "left"
    )
    if signature_height:
        cursor_y -= signature_height
        if cursor_y < content_bottom:
            raise TemplateError(f"Template {manifest.id}: cover letter exceeds one page")
        text_bottom = cursor_y
        cursor_y -= paragraph_gap

    signature = escape(manifest.cover_signature())
    if signature:
        draw_cover_text(signature, base_size)
        cursor_y -= paragraph_gap

    draw_cover_blocks(rendered_postscript, base_size - 1)

    if footer_path and footer_height:
        if text_bottom < content_bottom:
            raise TemplateError(f"Template {manifest.id}: cover letter exceeds one page")
        footer_top = min(footer_top, text_bottom - footer_gap)
        _draw_image_top(
            c,
            footer_path,
            artwork_geo,
            footer_top,
            footer_max_height,
            footer_cfg.get("align", "center"),
            x_offset_in=footer_cfg.get("x_offset_in", 0.0),
        )

    c.showPage()
    c.save()
    return out_path


def build_record_pdf(
    donor: Donor,
    rendered_intro: str,
    rendered_closing: str,
    rendered_cover_body: str,
    manifest: TemplateManifest,
    fonts_dir: Path,
    today_long: str,
    out_dir: Path,
    *,
    statement_year: int,
    rendered_postscript: str = "",
    rendered_summary: str = "",
    delivery: DeliveryMethod = DeliveryMethod.MAIL,
) -> Path:
    is_email = delivery == DeliveryMethod.EMAIL
    statement_path = build_statement_pdf(
        donor,
        f"{escape(today_long)}\n\n{rendered_intro}".strip(),
        rendered_closing,
        manifest,
        fonts_dir,
        out_dir / "statement.pdf",
        statement_year=statement_year,
        rendered_summary=rendered_summary,
        single_page=True,
    )
    if is_email or not manifest.raw.get("cover_letter", {}).get("enabled", True):
        return statement_path

    cover_path = build_cover_letter_pdf(
        donor,
        rendered_cover_body,
        manifest,
        fonts_dir,
        today_long,
        out_dir / "cover.pdf",
        rendered_postscript=rendered_postscript,
    )
    merged_path = out_dir / "record.pdf"
    with merged_path.open("wb") as output:
        merge_pdfs((cover_path, statement_path), output)
    return merged_path


def merge_pdfs(paths: Iterable[Path], output: BinaryIO) -> None:
    writer = PdfWriter()
    for path in paths:
        writer.append(str(path))
    writer.write(output)


def build_envelope_page(
    c: canvas.Canvas, donor: Donor, manifest: TemplateManifest, font_name: str
) -> None:
    envelope_cfg = manifest.raw.get("envelope", {})
    size = envelope_cfg.get("size_in", {"w": 9.5, "h": 4.125})
    w_pt, h_pt = _in(size["w"]), _in(size["h"])
    c.setPageSize((w_pt, h_pt))
    font_size = envelope_cfg.get("font_size", 10.5)

    top_in = envelope_cfg.get("recipient_pos_in", {}).get("y", 1.9)
    lines = (donor.addressee, *donor.address_lines, f"{donor.city}, {donor.state} {donor.zip}")
    text = "\n".join(escape(line) for line in lines)
    p = _paragraph(text, font_name, font_size, "#000000", "center")
    width = min(_in(4.5), w_pt)
    _, height = p.wrap(width, 1_000_000)
    p.drawOn(c, (w_pt - width) / 2, h_pt - _in(top_in) - height)
    c.showPage()


def build_mail_outputs(
    record_pdf_paths: list[tuple[int, Path]],
    donors_by_row: dict[int, Donor],
    manifest: TemplateManifest,
    fonts_dir: Path,
    out_dir: Path,
) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    font_name = _resolve_font(manifest, fonts_dir)

    ordered = sorted(record_pdf_paths, key=lambda t: t[0])

    mail_path = out_dir / "statements_mail.pdf"
    with mail_path.open("wb") as output:
        merge_pdfs((path for _, path in ordered), output)

    envelopes_path = out_dir / "envelopes.pdf"
    c = canvas.Canvas(str(envelopes_path))
    for row_index, _ in ordered:
        build_envelope_page(c, donors_by_row[row_index], manifest, font_name)
    c.save()

    return mail_path, envelopes_path


# Previews


def _write_rgb_png(path: Path, rgb_array) -> None:
    height, width, _ = rgb_array.shape
    raw = bytearray()
    for row in range(height):
        raw.append(0)
        raw.extend(rgb_array[row].tobytes())
    compressed = zlib.compress(bytes(raw), level=6)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    sig = b"\x89PNG\r\n\x1a\n"
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    path.write_bytes(sig + chunk(b"IHDR", ihdr) + chunk(b"IDAT", compressed) + chunk(b"IEND", b""))


def render_previews(pdf_path: Path, dpi: int = 110, max_pages: int = 3) -> list[Path]:
    pdf_path = Path(pdf_path)
    marker_path = pdf_path.parent / ".preview_dpi"
    cached_dpi = None
    if marker_path.exists():
        try:
            cached_dpi = int(marker_path.read_text().strip())
        except ValueError:
            cached_dpi = None

    doc = pdfium.PdfDocument(str(pdf_path))
    page_count = min(len(doc), max_pages)
    outputs: list[Path] = []
    scale = dpi / 72.0

    for i in range(page_count):
        out_path = pdf_path.parent / f"preview_p{i + 1}.png"
        needs_render = (
            cached_dpi != dpi
            or not out_path.exists()
            or out_path.stat().st_mtime < pdf_path.stat().st_mtime
        )
        if needs_render:
            page = doc[i]
            bitmap = page.render(scale=scale)
            arr = bitmap.to_numpy()[:, :, ::-1]
            _write_rgb_png(out_path, arr)
        outputs.append(out_path)

    marker_path.write_text(str(dpi))
    return outputs
