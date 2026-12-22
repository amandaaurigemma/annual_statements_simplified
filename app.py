from __future__ import annotations

import json
import shutil
import sys
from html import escape

import streamlit as st
from pypdf.errors import PdfReadError

from core.batch import (
    BatchContext,
    build_email_items,
    build_email_preview,
    build_run_summary,
    create_batches,
    export_mail,
    generate,
    mutate,
    stage_emails,
)
from core.config import AppConfig, load_app_config
from core.delivery import (
    cancel,
    confirm_send_now,
    get_export,
    list_queue,
    prepare_export,
    queue_counts,
    retry_failed,
)
from core.messaging import DraftSender, EmailWorker, OutlookSender, notify
from core.models import Overrides
from core.persistence import Database, backup_now, integrity_check
from core.templates import discover_templates
from core.utils import (
    STATUS_COLOR_AMBER,
    STATUS_COLOR_GREEN,
    STATUS_COLOR_RED,
    CsvError,
    DeliveryMethod,
    EmailQueueStatus,
    HistoryDbError,
    RecordStatus,
    default_statement_year,
)

# Session


K_AUTHED = "authed"
K_RUN_STAGE = "run_stage"
K_BATCH_CONTEXTS = "batch_contexts"
K_PRINT_OUTPUTS = "print_outputs"
K_EMAIL_PREVIEW = "email_preview"
K_SESSION_ID = "session_id"
K_ACTIVE_WORKER = "active_worker"

RUN_STAGE_KEYS = (K_RUN_STAGE, K_BATCH_CONTEXTS, K_PRINT_OUTPUTS, K_EMAIL_PREVIEW)


@st.cache_resource
def get_config() -> AppConfig:
    return load_app_config()


@st.cache_resource
def get_db() -> Database:
    config = get_config()
    return Database(config.history_db_path, config.backups_dir, config.history.backup_keep)


def init_session() -> None:
    if K_SESSION_ID not in st.session_state:
        import uuid

        st.session_state[K_SESSION_ID] = uuid.uuid4().hex[:8]
    if K_RUN_STAGE not in st.session_state:
        st.session_state[K_RUN_STAGE] = 1


def reset_run() -> None:
    for key in RUN_STAGE_KEYS:
        st.session_state.pop(key, None)
    st.session_state[K_RUN_STAGE] = 1


# Shared controls


STAGE_LABELS = ["Upload", "Validate", "Generate", "Review", "Deliver", "Done"]
DELIVERY_LABELS = {DeliveryMethod.MAIL: "Mailed", DeliveryMethod.EMAIL: "Emailed"}

_STATUS_COLORS = {
    "included": STATUS_COLOR_GREEN,
    "sent": STATUS_COLOR_GREEN,
    "exported": STATUS_COLOR_GREEN,
    "skipped": STATUS_COLOR_AMBER,
    "staged": STATUS_COLOR_AMBER,
    "queued": STATUS_COLOR_AMBER,
    "removed": STATUS_COLOR_RED,
    "error": STATUS_COLOR_RED,
    "failed": STATUS_COLOR_RED,
    "unknown": STATUS_COLOR_RED,
}


def status_badge(status: str) -> str:
    color = _STATUS_COLORS.get(status, "#666666")
    return f'<span style="color:{color}; font-weight:600;">{status.upper()}</span>'


def render_stepper(active_stage: int) -> None:
    cols = st.columns(len(STAGE_LABELS))
    for i, (col, label) in enumerate(zip(cols, STAGE_LABELS), start=1):
        with col:
            if i < active_stage:
                st.markdown(f"✅ **{label}**")
            elif i == active_stage:
                st.markdown(f"🔵 **{label}**")
            else:
                st.markdown(f"⚪ {label}")


# Statement run


def render_run() -> None:
    config = get_config()
    db = get_db()
    st.title("Statement Run")
    stage = st.session_state.get(K_RUN_STAGE, 1)
    render_stepper(stage)
    st.divider()

    if stage == 1:
        _stage_upload(config)
    elif stage == 2:
        _stage_validation()
    elif stage == 3:
        _stage_generation(db)
    elif stage == 4:
        _stage_review(db)
    elif stage == 5:
        _stage_deliver(db)
    elif stage == 6:
        _stage_done(db)


def _stage_upload(config) -> None:
    templates = discover_templates(config.templates_dir)
    template_options = {t.display_name: t.id for t in templates}

    uploaded = st.file_uploader("Donor CSV export", type=["csv"])
    template_label = st.selectbox("Template", list(template_options.keys()))
    year = st.number_input("Statement Year", value=default_statement_year(config.timezone), step=1)

    disabled = uploaded is None
    if st.button("Validate", type="primary", disabled=disabled):
        try:
            with st.spinner("Reading and validating the upload..."):
                contexts = create_batches(
                    uploaded.getvalue(),
                    uploaded.name,
                    template_options[template_label],
                    int(year),
                    config,
                    db=get_db(),
                )
            st.session_state[K_BATCH_CONTEXTS] = contexts
            st.session_state[K_RUN_STAGE] = 2
            st.rerun()
        except CsvError as exc:
            st.error(exc.operator_message + f" (ref: {exc.reference_code})")


def _stage_validation() -> None:
    contexts = st.session_state[K_BATCH_CONTEXTS]
    blocking = [message for ctx in contexts for message in ctx.validation.blocking]

    if blocking:
        st.error("This upload cannot proceed:")
        for msg in blocking:
            st.write(f"- {msg}")
        if st.button("Start over"):
            reset_run()
            st.rerun()
        return

    for ctx in contexts:
        _render_batch_validation(ctx)

    col1, col2 = st.columns(2)
    if col1.button("Generate statements", type="primary"):
        st.session_state[K_RUN_STAGE] = 3
        st.rerun()
    if col2.button("Start over"):
        reset_run()
        st.rerun()


def _render_batch_validation(ctx: BatchContext) -> None:
    st.subheader(DELIVERY_LABELS[ctx.batch.delivery])
    report = ctx.validation
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Rows", len(ctx.ingest.donors))
    c2.metric("Gift columns detected", len(ctx.ingest.gift_group_indexes))
    c3.metric("Warnings", sum(len(v) for v in report.rows.values()))
    c4.metric("Duplicate hits", len(report.duplicate_hits))

    if report.rows:
        rows_table = [
            {
                "row": ri,
                "constituent_id": ctx.records[ri].constituent_id,
                "rule": w.rule_id,
                "severity": w.severity,
                "message": w.message,
            }
            for ri, warnings in sorted(report.rows.items())
            for w in warnings
        ]
        st.dataframe(rows_table, width="stretch")
        st.download_button(
            "Download validation CSV",
            report.to_csv_bytes(),
            f"validation-{ctx.batch.delivery.value}.csv",
            "text/csv",
            key=f"validation-{ctx.batch.batch_id}",
        )
    else:
        st.info("No findings -- this upload is clean.")


def _stage_generation(db) -> None:
    contexts = st.session_state[K_BATCH_CONTEXTS]
    progress = st.progress(0.0, text="Starting...")
    total = sum(ctx.batch.row_count for ctx in contexts)
    completed = 0

    def on_progress(done, _batch_total, label):
        progress.progress((completed + done) / total, text=f"{completed + done} / {total} — {label}")

    with st.spinner("Generating statements..."):
        for ctx in contexts:
            generate(ctx, db=db, on_progress=on_progress)
            completed += ctx.batch.row_count

    st.session_state[K_RUN_STAGE] = 4
    st.rerun()


def _stage_review(db) -> None:
    contexts = st.session_state[K_BATCH_CONTEXTS]
    email_ctx = next((ctx for ctx in contexts if ctx.batch.delivery == DeliveryMethod.EMAIL), None)
    if email_ctx is not None:
        _render_email_preview(email_ctx)
        st.divider()

    if len(contexts) == 1:
        ctx = contexts[0]
        st.subheader(DELIVERY_LABELS[ctx.batch.delivery])
    else:
        batches = {ctx.batch.delivery: ctx for ctx in contexts}
        delivery = st.selectbox("Batch to review", list(batches), format_func=DELIVERY_LABELS.get)
        ctx = batches[delivery]

    included = sum(1 for r in ctx.records.values() if r.status == RecordStatus.INCLUDED)
    skipped = sum(1 for r in ctx.records.values() if r.status == RecordStatus.SKIPPED)
    removed = sum(1 for r in ctx.records.values() if r.status == RecordStatus.REMOVED)
    errored = sum(1 for r in ctx.records.values() if r.status == RecordStatus.ERROR)

    left, right = st.columns([2, 3])

    with left:
        filter_choice = st.selectbox(
            "Filter", ["All", "Warnings", "Errors", "Edited", "Skipped", "Removed"]
        )
        rows = []
        for ri in sorted(ctx.records):
            r = ctx.records[ri]
            if filter_choice == "Warnings" and ri not in ctx.validation.rows:
                continue
            if filter_choice == "Errors" and r.status != RecordStatus.ERROR and not r.error_message:
                continue
            if filter_choice == "Edited" and not r.edited:
                continue
            if filter_choice == "Skipped" and r.status != RecordStatus.SKIPPED:
                continue
            if filter_choice == "Removed" and r.status != RecordStatus.REMOVED:
                continue
            rows.append(
                {
                    "row": ri,
                    "addressee": r.donor.addressee,
                    "cid": r.constituent_id,
                    "gifts": len(r.donor.gifts),
                    "total": str(r.donor.total_amount),
                    "status": r.status.value,
                }
            )
        st.dataframe(rows, width="stretch", height=400)
        review_labels = {
            r["row"]: f"{r['addressee']} · ID {r['cid']} · Row {r['row']}" for r in rows
        }
        selected_row = st.selectbox(
            "Find a constituent by name, ID, or row",
            list(review_labels),
            format_func=review_labels.__getitem__,
            key=f"review-row-{ctx.batch.batch_id}",
        )

    with right:
        record = ctx.records.get(selected_row)
        if record is not None:
            st.markdown(
                f"### {escape(record.donor.addressee)}  {status_badge(record.status.value)}",
                unsafe_allow_html=True,
            )
            st.write(
                f"CID: {record.constituent_id} · Gifts: {len(record.donor.gifts)} · Total: {record.donor.total_amount}"
            )
            for w in ctx.validation.rows.get(selected_row, []):
                st.warning(f"{w.rule_id}: {w.message}")
            if record.error_message:
                st.error(record.error_message)

            action = None
            overrides = None
            with st.expander("Edit statement text"):
                rendered = ctx.rendered_blocks.get(selected_row, {})
                intro = st.text_area(
                    "Intro", value=record.overrides.intro_text or rendered.get("intro", "")
                )
                closing = st.text_area(
                    "Closing", value=record.overrides.closing_text or rendered.get("closing", "")
                )
                if st.button("Save edits"):
                    action = "edit"
                    overrides = Overrides(intro_text=intro, closing_text=closing)

            b1, b2, b3 = st.columns(3)
            if record.status != RecordStatus.SKIPPED and b1.button("Skip"):
                action = "skip"
            if record.status != RecordStatus.REMOVED and b2.button("Remove"):
                action = "remove"
            if record.status in (RecordStatus.SKIPPED, RecordStatus.REMOVED) and b3.button(
                "Restore"
            ):
                action = "restore"
            if action:
                if ctx.batch.delivery == DeliveryMethod.EMAIL:
                    st.session_state.pop(K_EMAIL_PREVIEW, None)
                mutate(ctx, selected_row, action, overrides=overrides, db=db)
                st.rerun()

    st.divider()
    st.caption(f"{included} included · {skipped} skipped · {removed} removed · {errored} errors")
    if st.button("Continue to Deliver", type="primary"):
        st.session_state.pop(K_EMAIL_PREVIEW, None)
        st.session_state[K_RUN_STAGE] = 5
        st.rerun()


def _render_email_preview(ctx: BatchContext) -> None:
    items = build_email_items(ctx)
    st.caption(f"{len(items)} giving summaries currently selected for email.")
    preview = st.session_state.get(K_EMAIL_PREVIEW)
    if preview is None and st.button("Prepare email preview PDF", disabled=not items):
        try:
            with st.spinner("Combining giving summaries..."):
                preview = build_email_preview(items)
        except (OSError, PdfReadError) as exc:
            st.error(f"Unable to prepare the email preview: {exc}")
        else:
            st.session_state[K_EMAIL_PREVIEW] = preview

    if preview is not None:
        st.download_button(
            "Download email preview PDF",
            preview,
            file_name=f"{ctx.batch.batch_id}-preview.pdf",
            mime="application/pdf",
            on_click="ignore",
        )


def _stage_deliver(db) -> None:
    for ctx in st.session_state[K_BATCH_CONTEXTS]:
        st.subheader(DELIVERY_LABELS[ctx.batch.delivery])
        _render_batch_delivery(ctx, db)

    if st.button("Finish run"):
        st.session_state[K_RUN_STAGE] = 6
        st.rerun()


def _render_batch_delivery(ctx: BatchContext, db: Database) -> None:
    if ctx.batch.delivery == DeliveryMethod.MAIL:
        outputs = st.session_state.get(K_PRINT_OUTPUTS)
        if st.button("Generate print files", type="primary", disabled=bool(outputs)):
            try:
                with st.spinner("Building mail merge and envelopes..."):
                    outputs = export_mail(ctx, db=db)
            except (OSError, PdfReadError, HistoryDbError) as exc:
                ctx.delivery_error = str(exc)
            else:
                st.session_state[K_PRINT_OUTPUTS] = outputs
                ctx.delivery_error = ""
                st.rerun()

        if ctx.delivery_error:
            st.error(f"Unable to generate print files: {ctx.delivery_error}")

        if outputs:
            for path in outputs.values():
                st.download_button(
                    f"Download {path.name}", path.read_bytes(), path.name, on_click="ignore"
                )
    else:
        _render_email_delivery(ctx, db)


def _render_email_delivery(ctx: BatchContext, db: Database) -> None:
    batch_id = ctx.batch.batch_id
    payload = get_export(db, batch_id)
    if payload is not None:
        ctx.delivery_error = ""
        _render_power_automate_download(batch_id, payload)
        return

    items = build_email_items(ctx)
    st.write(f"{len(items)} email(s) ready for delivery.")
    if get_config().email.send_mode == "send":
        if st.button("Create Power Automate package", type="primary", disabled=not items):
            try:
                with st.spinner("Building the Power Automate package..."):
                    prepare_export(db, batch_id, items)
            except (ValueError, OSError, HistoryDbError) as exc:
                ctx.delivery_error = str(exc)
            else:
                st.rerun()
    else:
        st.caption("Set Send mode to send in Settings to create a Power Automate package.")

    if sys.platform == "win32" and st.button("Stage for Outlook", disabled=not items):
        try:
            stage_emails(ctx, db=db)
        except (OSError, HistoryDbError) as exc:
            ctx.delivery_error = str(exc)
        else:
            ctx.delivery_error = ""
            st.success("Open History → Email delivery to continue with Outlook.")

    if ctx.delivery_error:
        st.error(f"Unable to prepare email delivery: {ctx.delivery_error}")


def _stage_done(db: Database) -> None:
    contexts = st.session_state[K_BATCH_CONTEXTS]
    st.subheader("Run summary")
    st.caption("Includes every constituent row from the upload and its status at the end of the run.")
    st.download_button(
        "Download run summary CSV",
        build_run_summary(contexts, db),
        file_name="run_summary.csv",
        mime="text/csv",
        on_click="ignore",
    )
    if st.button("Start new run", type="primary"):
        reset_run()
        st.rerun()


# Email queue


def _build_sender(config):
    sender = OutlookSender()
    if config.email.send_mode == "draft":
        return DraftSender(sender), EmailQueueStatus.DRAFT_SAVED, "Save Outlook Drafts"
    return sender, EmailQueueStatus.SENT, "Send Now with Outlook"


def _render_power_automate_download(batch_id: str, payload: bytes) -> None:
    st.info("The handoff is prepared. Download it, upload it to SharePoint, and run the flow.")
    st.download_button(
        "Download Power Automate package",
        payload,
        file_name=f"{batch_id}-approved-emails.json",
        mime="application/json",
        on_click="ignore",
    )


def _render_email_history(db: Database) -> None:
    batch_ids = sorted(
        {row["batch_id"] for row in db.query("SELECT DISTINCT batch_id FROM email_queue")}
    )
    if not batch_ids:
        st.info("No email batches yet. Use the Deliver step in Statement Run to create a package.")
        return

    config = get_config()
    batch_id = st.selectbox("Email batch", batch_ids)
    counts = queue_counts(db, batch_id)
    st.write(counts)

    rows = list_queue(db, batch_id)
    payload = get_export(db, batch_id)
    st.dataframe(
        [
            {
                "id": r["id"],
                "cid": r["constituent_id"],
                "to": r["to_address"],
                "subject": r["subject"],
                "status": r["status"],
                "attempts": r["attempts"],
                "last_error": r["last_error"],
            }
            for r in rows
        ],
        width="stretch",
    )

    if payload is not None:
        _render_power_automate_download(batch_id, payload)
        return

    staged_count = counts.get(EmailQueueStatus.STAGED.value, 0)
    cancelled_count = counts.get(EmailQueueStatus.CANCELLED.value, 0)
    if (
        config.email.send_mode == "send"
        and staged_count
        and staged_count + cancelled_count == len(rows)
    ):
        if st.button("Create Power Automate package", type="primary"):
            try:
                prepare_export(db, batch_id)
            except (ValueError, OSError, HistoryDbError) as exc:
                st.error(f"Unable to create the package: {exc}")
            else:
                st.rerun()

    if sys.platform == "win32":
        queued_count = counts.get(EmailQueueStatus.QUEUED.value, 0)
        active_worker = st.session_state.get(K_ACTIVE_WORKER)
        worker_active = active_worker is not None and active_worker.is_alive()
        sender, success_status, action = _build_sender(config)
        with st.popover(action, disabled=worker_active or staged_count + queued_count == 0):
            st.write(f"{staged_count} staged and {queued_count} queued email(s).")
            confirmed = st.checkbox(
                "I have reviewed these emails to my satisfaction.", key=f"outlook-{batch_id}"
            )
            if st.button("Confirm " + action, disabled=not confirmed, type="primary"):
                confirm_send_now(db, batch_id)
                worker = EmailWorker(
                    db,
                    config,
                    sender,
                    batch_id,
                    config.teams_webhook_success,
                    config.teams_webhook_error,
                    success_status=success_status,
                )
                worker.start()
                st.session_state[K_ACTIVE_WORKER] = worker
                st.rerun()
    else:
        st.caption(
            "Desktop Outlook delivery requires Windows. Create new Power Automate packages from Statement Run."
        )

    failed_ids = [r["id"] for r in rows if r["status"] == EmailQueueStatus.FAILED.value]
    if failed_ids and st.button(f"Retry {len(failed_ids)} failed"):
        retry_failed(db, failed_ids)
        st.rerun()

    cancellable_ids = [
        r["id"]
        for r in rows
        if r["status"] in (EmailQueueStatus.STAGED.value, EmailQueueStatus.QUEUED.value)
    ]
    if cancellable_ids and st.button(f"Cancel {len(cancellable_ids)} staged/queued"):
        cancel(db, cancellable_ids)
        st.rerun()


# History


def render_history() -> None:
    db = get_db()
    st.title("History")

    batches = db.query("SELECT * FROM batches ORDER BY created_at_utc DESC")
    st.dataframe(
        [
            {
                "batch_id": b["batch_id"],
                "created": b["created_at_local"],
                "template": b["template_id"],
                "delivery": b["delivery"],
                "rows": b["statement_year"],
                "status": b["status"],
            }
            for b in batches
        ],
        width="stretch",
    )

    st.divider()
    st.subheader("Constituent lookup")
    cid = st.text_input("Constituent ID")
    if cid:
        rows = db.query(
            "SELECT * FROM statement_history WHERE constituent_id = ? ORDER BY generated_at_utc DESC",
            (cid,),
        )
        if rows:
            st.dataframe(
                [
                    {
                        "batch_id": r["batch_id"],
                        "csv": r["csv_filename"],
                        "template": r["template_id"],
                        "delivery": r["delivery"],
                        "status": r["status"],
                        "when": r["generated_at_local"],
                    }
                    for r in rows
                ],
                width="stretch",
            )
        else:
            st.info("No history for this Constituent ID.")

    with st.expander("Email delivery"):
        _render_email_history(db)


# Settings


def render_settings() -> None:
    config = get_config()
    st.title("Settings")

    st.subheader("Email")
    send_mode = st.selectbox(
        "Send mode", ["send", "draft"], index=0 if config.email.send_mode == "send" else 1
    )
    throttle = st.number_input(
        "Throttle seconds", value=config.email.throttle_seconds, min_value=0.0
    )
    dpi = st.number_input("Preview DPI", value=config.preview.dpi, min_value=50, max_value=300)

    if st.button("Save settings"):
        app_config_path = config.repo_root / "config" / "app_config.json"
        raw = json.loads(app_config_path.read_text(encoding="utf-8"))
        raw["email"]["send_mode"] = send_mode
        raw["email"]["throttle_seconds"] = throttle
        raw["preview"]["dpi"] = int(dpi)
        app_config_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")
        st.cache_resource.clear()
        st.success("Settings saved. Reloading...")
        st.rerun()

    st.divider()
    st.subheader("Templates")
    try:
        templates = discover_templates(config.templates_dir)
        for t in templates:
            st.write(f"✅ {t.display_name} (`{t.id}`) — {t.description}")
    except Exception as exc:
        st.error(f"Template validation failed: {exc}")

    if st.button("Reload templates"):
        st.rerun()


# Status


def render_status() -> None:
    config = get_config()
    db = get_db()
    st.title("Status")

    st.write(f"Python: {sys.version.split()[0]}  ·  Platform: {sys.platform}")

    if st.button("Verify database"):
        ok = integrity_check(db.conn)
        st.success("Database OK") if ok else st.error("Database integrity check FAILED")

    if st.button("Back up now"):
        dest = backup_now(config.history_db_path, config.backups_dir, config.history.backup_keep)
        st.success(f"Backed up to {dest}") if dest else st.info("No database file to back up yet.")

    if st.button("Validate templates"):
        try:
            templates = discover_templates(config.templates_dir)
            st.success(f"All {len(templates)} templates loaded strict-clean.")
        except Exception as exc:
            st.error(str(exc))

    if st.button("Send Teams status notification"):
        ok = notify(
            config.teams_webhook_success,
            "Application status notification",
            {"triggered_by": "Status page"},
        )
        st.success("Sent") if ok else st.warning("Not sent (blank webhook or request failed)")

    usage = shutil.disk_usage(config.data_dir if config.data_dir.exists() else config.repo_root)
    st.write(f"Disk free: {usage.free / (1024**3):.1f} GB")

    if sys.platform == "win32":
        if st.button("Check Outlook COM reachable"):
            try:
                OutlookSender()._app_or_attach()
                st.success("Outlook reachable")
            except Exception as exc:
                st.error(str(exc))
    else:
        st.info("Outlook COM checks are only available when running on Windows.")
