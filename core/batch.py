from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import shutil
from collections import Counter
from contextlib import ExitStack
from dataclasses import asdict, dataclass, field
from html import escape
from pathlib import Path
from typing import Callable
from uuid import uuid4

from core.config import AppConfig
from core.delivery import list_queue, stage_records
from core.documents import build_mail_outputs, build_record_pdf, merge_pdfs
from core.intake import IngestResult, ValidationReport, ingest_csv, split_by_delivery, validate
from core.models import Batch, Donor, Overrides, Record
from core.persistence import (
    Database,
    insert_batches,
    lookup_duplicates,
    record_generated,
    update_batch_status,
    update_history_status,
)
from core.templates import TemplateManifest, get_template, render
from core.utils import (
    DeliveryMethod,
    DeliveryState,
    RecordStatus,
    format_currency,
    format_long,
    now_local,
    utc_iso,
)

ProgressCallback = Callable[[int, int, str], None]


def _sanitize_attachment_name(text: str) -> str:
    name = re.sub(r'[\x00-\x1f\x7f\\/:*?"<>|]', "-", " ".join(text.split()))
    extension = name[-4:] if name.lower().endswith(".pdf") else ""
    stem = name[:-4] if extension else name
    max_stem_bytes = 120 - len(extension)
    stem = stem.encode("utf-8")[:max_stem_bytes].decode("utf-8", errors="ignore")
    return stem.rstrip(" .") + extension


def _build_field_map(donor: Donor, statement_year: int, timezone: str) -> dict[str, str]:
    fields = dict(donor.merge_fields)
    fields["Salutation"] = donor.salutation.strip()
    fields["Statement Year"] = str(statement_year)
    fields["Total Amount"] = format_currency(donor.total_amount)
    fields["Total Receipt Amount"] = format_currency(donor.total_receipt)
    fields["Gift Count"] = str(len(donor.gifts))
    fields["Today"] = format_long(now_local(timezone).date())
    fields["City State Zip"] = f"{donor.city}, {donor.state} {donor.zip}"
    return fields


@dataclass
class BatchContext:
    batch: Batch
    ingest: IngestResult
    validation: ValidationReport
    template_manifest: TemplateManifest
    config: AppConfig
    batch_dir: Path
    records: dict[int, Record] = field(default_factory=dict)
    field_maps: dict[int, dict[str, str]] = field(default_factory=dict)
    rendered_blocks: dict[int, dict[str, str]] = field(default_factory=dict)
    delivery_error: str = ""

    @property
    def manifest_path(self) -> Path:
        return self.batch_dir / "manifest.json"

    @property
    def records_dir(self) -> Path:
        return self.batch_dir / "records"

    @property
    def output_dir(self) -> Path:
        return self.batch_dir / "output"

    @property
    def logs_dir(self) -> Path:
        return self.batch_dir / "logs"

    def donors_by_row(self) -> dict[int, Donor]:
        return {d.row_index: d for d in self.ingest.donors}


# Batch creation


def create_batches(
    csv_bytes: bytes,
    filename: str,
    template_id: str,
    statement_year: int,
    config: AppConfig,
    db: Database | None = None,
) -> list[BatchContext]:
    ingest = ingest_csv(csv_bytes, config)
    groups = split_by_delivery(ingest, config.csv_schema)
    template_manifest = get_template(config.templates_dir, template_id)
    upload_counts = Counter(donor.constituent_id for donor in ingest.donors)
    history_lookup = (lambda cids: lookup_duplicates(db, cids)) if db is not None else None
    sha256 = hashlib.sha256(csv_bytes).hexdigest()
    timestamp = now_local(config.timezone).strftime("%Y%m%d_%H%M%S")
    upload_id = f"{timestamp}_{template_id}_{uuid4().hex[:12]}"
    created_at = utc_iso()
    contexts = []

    with ExitStack() as cleanup:
        for delivery, group in groups.items():
            validation = validate(
                group, delivery, history_lookup=history_lookup, upload_counts=upload_counts
            )
            batch_id = f"{upload_id}_{delivery.value}"
            batch_dir = config.batches_dir / batch_id
            batch_dir.mkdir(parents=True)
            cleanup.callback(shutil.rmtree, batch_dir, ignore_errors=True)
            for sub in ("source", "records", "output", "logs"):
                (batch_dir / sub).mkdir()
            (batch_dir / "source" / "original.csv").write_bytes(csv_bytes)

            ctx = BatchContext(
                batch=Batch(
                    batch_id=batch_id,
                    csv_filename=filename,
                    csv_sha256=sha256,
                    template_id=template_id,
                    delivery=delivery,
                    statement_year=statement_year,
                    created_at_utc=created_at,
                    row_count=len(group.donors),
                ),
                ingest=group,
                validation=validation,
                template_manifest=template_manifest,
                config=config,
                batch_dir=batch_dir,
            )
            for donor in group.donors:
                row_index = donor.row_index
                status = (
                    RecordStatus.SKIPPED
                    if row_index in validation.auto_skip_rows
                    else RecordStatus.INCLUDED
                )
                error_message = ""
                if row_index in validation.exception_rows:
                    status = RecordStatus.ERROR
                    error_message = "Correct the IRA gift details in the CSV and reupload this row."
                ctx.records[row_index] = Record(
                    donor=donor, status=status, error_message=error_message
                )
                ctx.field_maps[row_index] = _build_field_map(
                    donor, statement_year, config.timezone
                )
            write_manifest(ctx)
            contexts.append(ctx)

        if db is not None:
            insert_batches(db, [ctx.batch for ctx in contexts])
        cleanup.pop_all()
    return contexts


# Generation and review


def _render_blocks_for(ctx: BatchContext, donor: Donor) -> dict[str, str]:
    manifest = ctx.template_manifest
    fields = {
        **ctx.field_maps[donor.row_index],
        "Workplace Giving": "yes" if any(gift.is_workplace_giving for gift in donor.gifts) else "",
    }
    statement = {
        "intro": render(manifest.read_block("statement_intro.txt"), fields).output.strip(),
        "closing": render(manifest.read_block("statement_closing.txt"), fields).output,
        "summary": render(manifest.read_block("statement_summary.txt"), fields).output.strip(),
    }
    if ctx.batch.delivery == DeliveryMethod.MAIL:
        return {
            **statement,
            "cover_body": render(manifest.read_block("cover_letter.txt"), fields).output,
            "cover_postscript": render(manifest.read_block("cover_letter_ps.txt"), fields).output,
        }

    email_subject = (
        render(manifest.read_block("email_subject.txt"), fields).output.replace("\n", " ").strip()
    )
    signature_html = "<br>".join(escape(line) for line in manifest.cover_signature().splitlines())
    return {
        **statement,
        "email_subject": email_subject,
        "email_body_html": render(
            manifest.read_block("email_body.html"),
            {**fields, "Signature": signature_html},
            html_context=True,
            trusted_html_fields=frozenset({"Signature"}),
        ).output,
    }


def _apply_overrides(rendered: dict[str, str], overrides: Overrides) -> dict[str, str]:
    result = dict(rendered)
    if overrides.intro_text is not None:
        result["intro"] = overrides.intro_text
    if overrides.closing_text is not None:
        result["closing"] = overrides.closing_text
    if overrides.cover_body is not None:
        result["cover_body"] = overrides.cover_body
    if overrides.email_subject is not None:
        result["email_subject"] = overrides.email_subject
    if overrides.email_body_html is not None:
        result["email_body_html"] = overrides.email_body_html
    return result


def _record_dir(ctx: BatchContext, donor: Donor) -> Path:
    return ctx.records_dir / f"{donor.row_index:05d}_{donor.constituent_id}"


def _generate_one(ctx: BatchContext, record: Record, db: Database | None) -> None:
    if record.row_index in ctx.validation.exception_rows:
        return
    donor = record.donor
    fonts_dir = ctx.config.repo_root / "assets" / "fonts"
    excluded = record.status in (RecordStatus.SKIPPED, RecordStatus.REMOVED)

    try:
        rendered = _apply_overrides(_render_blocks_for(ctx, donor), record.overrides)
        ctx.rendered_blocks[donor.row_index] = rendered
        out_dir = _record_dir(ctx, donor)
        pdf_path = build_record_pdf(
            donor,
            rendered["intro"],
            rendered["closing"],
            rendered.get("cover_body", ""),
            ctx.template_manifest,
            fonts_dir,
            format_long(now_local(ctx.config.timezone).date()),
            out_dir,
            statement_year=ctx.batch.statement_year,
            rendered_postscript=rendered.get("cover_postscript", ""),
            rendered_summary=rendered["summary"],
            delivery=ctx.batch.delivery,
        )
        record.pdf_path = pdf_path
        if not excluded:
            record.status = RecordStatus.INCLUDED
        record.error_message = ""
        if db is not None:
            record_generated(
                db, ctx.batch.batch_id, donor, ctx.template_manifest.id, ctx.batch.delivery
            )
    except Exception as exc:
        record.pdf_path = None
        if not excluded:
            record.status = RecordStatus.ERROR
        record.error_message = str(exc)


def generate(
    ctx: BatchContext, db: Database | None = None, on_progress: ProgressCallback | None = None
) -> None:
    total = len(ctx.ingest.donors)
    for i, donor in enumerate(ctx.ingest.donors, start=1):
        record = ctx.records[donor.row_index]
        if record.status != RecordStatus.REMOVED:
            _generate_one(ctx, record, db)
        if on_progress:
            on_progress(i, total, donor.addressee)
    write_manifest(ctx)


def mutate(
    ctx: BatchContext,
    row_index: int,
    action: str,
    overrides: Overrides | None = None,
    db: Database | None = None,
) -> None:
    record = ctx.records[row_index]
    if action == "skip":
        record.status = RecordStatus.SKIPPED
    elif action == "remove":
        record.status = RecordStatus.REMOVED
    elif action in ("unskip", "restore"):
        record.status = RecordStatus.ERROR if record.error_message else RecordStatus.INCLUDED
    elif action == "edit":
        if overrides is not None:
            record.overrides = overrides
        record.edited = True
        _generate_one(ctx, record, db)
        _invalidate_previews(record)
    else:
        raise ValueError(f"Unknown mutate action: {action}")
    write_manifest(ctx)


def _invalidate_previews(record: Record) -> None:
    if record.pdf_path is None:
        return
    for preview in record.pdf_path.parent.glob("preview_p*.png"):
        preview.unlink(missing_ok=True)
    marker = record.pdf_path.parent / ".preview_dpi"
    marker.unlink(missing_ok=True)


# Delivery artifacts


def _write_removed_csv(ctx: BatchContext, out_path: Path) -> int:
    removed_rows = [
        row_index for row_index, r in ctx.records.items() if r.status == RecordStatus.REMOVED
    ]
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(ctx.ingest.raw_header)
        for row_index in sorted(removed_rows):
            writer.writerow(ctx.ingest.raw_rows[row_index])
    return len(removed_rows)


def build_run_summary(contexts: list[BatchContext], db: Database) -> bytes:
    rows = {}
    for ctx in contexts:
        queue = {}
        if ctx.batch.delivery == DeliveryMethod.EMAIL:
            queue = {row["row_index"]: row for row in list_queue(db, ctx.batch.batch_id)}
        for row_index, record in ctx.records.items():
            findings = ctx.validation.rows.get(row_index, [])
            email = queue.get(row_index)
            rows[row_index] = [
                row_index,
                record.constituent_id,
                record.donor.addressee,
                record.status.value,
                email["status"] if email else record.delivery_state.value,
                record.edited,
                ";".join(w.rule_id for w in findings),
                record.error_message,
                ctx.batch.delivery.value,
                ctx.batch.batch_id,
                "\n".join(w.message for w in findings),
                email["last_error"] if email else "",
                ctx.delivery_error,
            ]

    with io.StringIO(newline="") as output:
        writer = csv.writer(output)
        writer.writerow(
            [
                "row_index",
                "constituent_id",
                "addressee",
                "status",
                "delivery_state",
                "edited",
                "warning_rule_ids",
                "error_message",
                "delivery_method",
                "batch_id",
                "validation_messages",
                "delivery_error",
                "batch_error",
            ]
        )
        writer.writerows(rows[row_index] for row_index in sorted(rows))
        return output.getvalue().encode("utf-8")


def export_mail(ctx: BatchContext, db: Database | None = None) -> dict[str, Path]:
    if ctx.batch.delivery != DeliveryMethod.MAIL:
        raise ValueError("Print files require a mailed statement batch.")

    included = [r for r in ctx.records.values() if r.status == RecordStatus.INCLUDED and r.pdf_path]
    fonts_dir = ctx.config.repo_root / "assets" / "fonts"
    record_paths = [(r.row_index, r.pdf_path) for r in included]
    donors_by_row = ctx.donors_by_row()

    mail_path, envelopes_path = build_mail_outputs(
        record_paths, donors_by_row, ctx.template_manifest, fonts_dir, ctx.output_dir
    )

    removed_path = ctx.output_dir / "removed.csv"
    removed_count = _write_removed_csv(ctx, removed_path)

    for r in included:
        if db is not None:
            update_history_status(db, ctx.batch.batch_id, r.constituent_id, "exported")

    for r in included:
        r.delivery_state = DeliveryState.EXPORTED
    write_manifest(ctx)

    outputs = {
        "statements_mail": mail_path,
        "envelopes": envelopes_path,
    }
    if removed_count:
        outputs["removed"] = removed_path
    return outputs


def build_email_attachment_name(ctx: BatchContext, donor: Donor) -> str:
    fields = dict(ctx.field_maps[donor.row_index])
    addressee = donor.addressee.strip() or "Donor"
    fields["Addressee"] = addressee
    fields["Primary Addressee"] = addressee
    pattern = ctx.template_manifest.raw.get("email", {}).get(
        "attachment_name_pattern", "{{Statement Year}} Giving Statement - {{Addressee}}.pdf"
    )
    return _sanitize_attachment_name(render(pattern, fields, plain_text=True).output)


def build_email_items(ctx: BatchContext) -> list[dict]:
    if ctx.batch.delivery != DeliveryMethod.EMAIL:
        raise ValueError("Email delivery requires an emailed statement batch.")

    items = []
    for row_index in sorted(ctx.records):
        record = ctx.records[row_index]
        if record.status != RecordStatus.INCLUDED or not record.pdf_path:
            continue
        donor = record.donor
        if not donor.email.strip():
            continue
        rendered = ctx.rendered_blocks.get(row_index) or _render_blocks_for(ctx, donor)
        rendered = _apply_overrides(rendered, record.overrides)
        items.append(
            {
                "row_index": row_index,
                "constituent_id": donor.constituent_id,
                "to_address": donor.email.strip(),
                "subject": rendered["email_subject"],
                "body_html": rendered["email_body_html"],
                "attachment_path": str(record.pdf_path),
                "attachment_name": build_email_attachment_name(ctx, donor),
            }
        )
    return items


def build_email_preview(items: list[dict]) -> bytes:
    with io.BytesIO() as output:
        merge_pdfs((Path(item["attachment_path"]) for item in items), output)
        return output.getvalue()


def stage_emails(ctx: BatchContext, db: Database | None = None) -> list[dict]:
    items = build_email_items(ctx)
    if db is not None:
        stage_records(db, ctx.batch.batch_id, items)
    for item in items:
        ctx.records[item["row_index"]].delivery_state = DeliveryState.STAGED
    write_manifest(ctx)
    return items


def finalize(ctx: BatchContext, db: Database | None = None) -> None:
    if db is not None:
        update_batch_status(db, ctx.batch.batch_id, "finalized")
    write_manifest(ctx)


# Batch manifests


def _record_to_dict(record: Record) -> dict:
    return {
        "row_index": record.row_index,
        "constituent_id": record.constituent_id,
        "status": record.status.value,
        "delivery_state": record.delivery_state.value,
        "edited": record.edited,
        "warnings": [asdict(w) for w in record.warnings],
        "overrides": asdict(record.overrides),
        "pdf_path": str(record.pdf_path) if record.pdf_path else None,
        "error_message": record.error_message,
        "layout_result": asdict(record.layout_result) if record.layout_result else None,
    }


def write_manifest(ctx: BatchContext) -> None:
    data = {
        "manifest_version": 1,
        "batch": {
            "batch_id": ctx.batch.batch_id,
            "csv_filename": ctx.batch.csv_filename,
            "csv_sha256": ctx.batch.csv_sha256,
            "template_id": ctx.batch.template_id,
            "delivery": ctx.batch.delivery.value,
            "statement_year": ctx.batch.statement_year,
            "created_at_utc": ctx.batch.created_at_utc,
            "row_count": ctx.batch.row_count,
        },
        "records": {str(k): _record_to_dict(v) for k, v in ctx.records.items()},
    }
    tmp_path = ctx.manifest_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp_path, ctx.manifest_path)


def read_manifest(batch_dir: Path) -> dict:
    manifest_path = batch_dir / "manifest.json"
    return json.loads(manifest_path.read_text(encoding="utf-8"))


def list_resumable_batches(batches_dir: Path) -> list[dict]:
    resumable = []
    if not batches_dir.exists():
        return resumable
    for child in sorted(batches_dir.iterdir()):
        manifest_path = child / "manifest.json"
        if manifest_path.exists():
            try:
                data = json.loads(manifest_path.read_text(encoding="utf-8"))
                resumable.append(data)
            except json.JSONDecodeError:
                continue
    return resumable
