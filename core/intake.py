from __future__ import annotations

import csv
import io
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Callable

import pandas as pd

from core.config import AppConfig, CsvSchema
from core.models import WORKPLACE_GIVING_WITHOUT_INDIVIDUAL, Donor, Gift, HistoryHit, Warning_
from core.utils import CsvError, DateParseError, DeliveryMethod, parse_date, parse_money

# CSV ingestion

_LEGACY_GIFT_INDEX = re.compile(r"^(?P<base>.+?)\s+(?P<idx>\d+)$")
_SOFT_CREDIT_FIELDS = {
    "soft_credit_1": "Soft Credits 1 Recipient ID",
    "soft_credit_2": "Soft Credits 2 Recipient ID",
}
_IRA_ATTRIBUTION_ERROR = "E-IRA"


@dataclass(frozen=True)
class IngestResult:
    raw_header: list[str]
    raw_rows: dict[int, list[str]]
    donors: list[Donor]
    gift_issues: dict[int, list[Warning_]]
    encoding_used: str
    gift_group_indexes: list[int]
    incomplete_groups: list[int]


def _decode(csv_bytes: bytes, candidates: tuple[str, ...]) -> tuple[str, str]:
    last_exc: Exception | None = None
    for enc in candidates:
        try:
            return csv_bytes.decode(enc), enc
        except (UnicodeDecodeError, LookupError) as exc:
            last_exc = exc
            continue
    raise CsvError(f"Could not decode CSV using any of {candidates}: {last_exc}")


def _detect_gift_groups(
    headers: list[str], schema: CsvSchema
) -> tuple[dict[int, dict[str, str]], list[int]]:
    index_re = re.compile(schema.index_regex)
    fields_by_header = {header: field for field, header in schema.gift_pattern_fields.items()}
    fields_by_header.setdefault("Receipt Amount", "receipt")
    fields_by_header.setdefault("Gift Reference", "reference")
    for field, header in _SOFT_CREDIT_FIELDS.items():
        fields_by_header.setdefault(header, field)
    groups: dict[int, dict[str, str]] = {}
    for header in headers:
        m = index_re.match(header) or _LEGACY_GIFT_INDEX.fullmatch(header)
        if not m:
            continue
        base, idx_str = m.group("base"), m.group("idx")
        idx = int(idx_str)
        if idx < 1 or idx > schema.max_groups:
            continue
        logical = fields_by_header.get(base)
        if logical:
            groups.setdefault(idx, {})[logical] = header

    if not groups:
        unnumbered = {fields_by_header[h]: h for h in headers if h in fields_by_header}
        if "amount" in unnumbered:
            groups[1] = unnumbered
    incomplete = [
        idx for idx, fields in groups.items() if "amount" in fields and "date" not in fields
    ]
    return groups, incomplete


def _ira_owner(
    row: pd.Series,
    fields: dict[str, str],
    constituent_id_header: str,
) -> tuple[str, bool, bool]:
    spouse_id_header = "Spouse Constituent ID"
    first_name_header = "First Name"
    spouse_name_header = "Spouse First Name"
    missing = [
        header
        for header in (constituent_id_header, spouse_id_header, first_name_header, spouse_name_header)
        if header not in row
    ]
    missing.extend(
        header for field, header in _SOFT_CREDIT_FIELDS.items() if field not in fields
    )
    if missing:
        raise ValueError(f"missing IRA attribution columns: {', '.join(missing)}")

    constituent_id = row[constituent_id_header].strip()
    spouse_id = row[spouse_id_header].strip()
    if not constituent_id:
        raise ValueError(f"{constituent_id_header} is blank")

    recipients = {row[fields[field]].strip() for field in _SOFT_CREDIT_FIELDS} - {""}
    credits_constituent = constituent_id in recipients
    credits_spouse = spouse_id in recipients
    if credits_constituent and credits_spouse:
        raise ValueError("soft credits match both the constituent and spouse IDs")
    unmatched_soft_credits = bool(recipients) and not (credits_constituent or credits_spouse)

    # A soft credit names the other household member, not the IRA owner.
    owner_header = spouse_name_header if credits_constituent else first_name_header
    owner_name = row[owner_header].strip()
    if not owner_name:
        raise ValueError(f"{owner_header} is blank for the IRA owner")
    return owner_name, credits_constituent, unmatched_soft_credits


def ingest_csv(csv_bytes: bytes, config: AppConfig) -> IngestResult:
    schema = config.csv_schema
    if not csv_bytes.strip():
        raise CsvError("Uploaded file is empty")

    text, encoding_used = _decode(csv_bytes, schema.encoding_candidates)

    reader = csv.reader(io.StringIO(text))
    try:
        raw_header = next(reader)
    except StopIteration as exc:
        raise CsvError("Uploaded file has no header row") from exc

    if len(set(raw_header)) != len(raw_header):
        seen: dict[str, int] = {}
        dupes = []
        for h in raw_header:
            seen[h] = seen.get(h, 0) + 1
        dupes = [h for h, c in seen.items() if c > 1]
        raise CsvError(f"Duplicate header names in CSV: {dupes}")

    raw_rows: dict[int, list[str]] = {}
    for row_index, row in enumerate(reader):
        raw_rows[row_index] = row

    if not raw_rows:
        raise CsvError("Uploaded file has no data rows")

    required = (*schema.required_headers, schema.statement_type_header)
    missing = [h for h in required if h not in raw_header]
    if missing:
        message = f"Missing required column(s): {', '.join(missing)}"
        raise CsvError(message, operator_message=message)

    groups, incomplete_groups = _detect_gift_groups(raw_header, schema)
    if not any("amount" in fields for fields in groups.values()):
        raise CsvError("No gift columns detected in the uploaded CSV")

    df = pd.read_csv(io.StringIO(text), dtype=str, keep_default_na=False, skip_blank_lines=False)

    donors: list[Donor] = []
    gift_issues: dict[int, list[Warning_]] = {}
    gift_group_indexes = sorted(groups)

    for row_index, row in df.iterrows():
        raw_row = raw_rows[row_index]
        if not raw_row or (len(raw_row) == 1 and not raw_row[0].strip()):
            continue
        gifts: list[Gift] = []
        issues: list[Warning_] = []
        for idx in gift_group_indexes:
            fields = groups[idx]
            amount_header = fields.get("amount")
            if not amount_header:
                continue
            amount_raw = row.get(amount_header, "")
            if not amount_raw.strip():
                continue
            reference = row.get(fields.get("reference", ""), "")
            is_ira = config.ira.marker_substring in reference
            ira_owner_name = ""
            ira_from_spouse = False
            if is_ira:
                try:
                    ira_owner_name, ira_from_spouse, unmatched_soft_credits = _ira_owner(
                        row, fields, schema.constituent_id_header
                    )
                except ValueError as exc:
                    issues.append(
                        Warning_(_IRA_ATTRIBUTION_ERROR, "error", f"Gift {idx}: {exc}")
                    )
                else:
                    if unmatched_soft_credits:
                        issues.append(
                            Warning_(
                                "W-IRA-SOFT-CREDIT",
                                "warning",
                                f"Gift {idx}: No soft credit matches the constituent or spouse ID. "
                                "Attributed to the primary constituent's IRA.",
                            )
                        )
            try:
                amount = parse_money(amount_raw)
            except Exception:
                issues.append(
                    Warning_("E-AMT", "error", f"Gift {idx}: unparseable amount {amount_raw!r}")
                )
                continue
            date_header = fields.get("date")
            date_raw = row.get(date_header, "") if date_header else ""
            try:
                gift_date = parse_date(date_raw)
            except DateParseError:
                issues.append(
                    Warning_("E-DAT", "error", f"Gift {idx}: unparseable date {date_raw!r}")
                )
                continue
            receipt_header = fields.get("receipt")
            receipt_raw = row.get(receipt_header, "") if receipt_header else ""
            receipt_amount = parse_money(receipt_raw) if receipt_raw.strip() else Decimal("0.00")
            gifts.append(
                Gift(
                    index=idx,
                    date=gift_date,
                    amount=amount,
                    receipt_amount=receipt_amount,
                    reference=reference,
                    is_ira=is_ira,
                    constituent_code=row.get(fields.get("constituent_code", ""), "").strip(),
                    fund_id=row.get(fields.get("fund_id", ""), "").strip(),
                    ira_owner_name=ira_owner_name,
                    ira_from_spouse=ira_from_spouse,
                )
            )

        if issues:
            gift_issues[row_index] = issues

        total_amount = sum((g.amount for g in gifts), Decimal("0.00"))
        total_receipt = sum((g.receipt_amount for g in gifts), Decimal("0.00"))
        has_ira = any(g.is_ira for g in gifts)

        address_lines = tuple(
            v for h in schema.address_line_headers if (v := row.get(h, "").strip())
        )
        city = row.get(schema.city_header, "")
        state = row.get(schema.state_header, "")
        state = config.state_abbreviations.get(state.strip().casefold(), state)
        zip_code = row.get(schema.zip_header, "")
        merge_fields = {h: row.get(h, "") for h in raw_header}
        merge_fields[schema.state_header] = state
        merge_fields["Statement Year"] = ""
        merge_fields["Total Amount"] = ""
        merge_fields["Total Receipt Amount"] = ""
        merge_fields["Gift Count"] = str(len(gifts))
        merge_fields["Today"] = ""
        merge_fields["City State Zip"] = f"{city}, {state} {zip_code}"

        donor = Donor(
            row_index=row_index,
            constituent_id=row.get(schema.constituent_id_header, ""),
            addressee=row.get(schema.addressee_header, ""),
            salutation=row.get(schema.salutation_header, ""),
            address_lines=address_lines,
            city=city,
            state=state,
            zip=zip_code,
            email=row.get(schema.email_header, "") if schema.email_header in raw_header else "",
            gifts=tuple(gifts),
            merge_fields=merge_fields,
            total_amount=total_amount,
            total_receipt=total_receipt,
            has_ira=has_ira,
        )
        donors.append(donor)

    if not donors:
        raise CsvError("Uploaded file has no data rows")

    return IngestResult(
        raw_header=raw_header,
        raw_rows=raw_rows,
        donors=donors,
        gift_issues=gift_issues,
        encoding_used=encoding_used,
        gift_group_indexes=gift_group_indexes,
        incomplete_groups=incomplete_groups,
    )


def split_by_delivery(ingest: IngestResult, schema: CsvSchema) -> dict[DeliveryMethod, IngestResult]:
    methods = {"mailed": DeliveryMethod.MAIL, "emailed": DeliveryMethod.EMAIL}
    groups: dict[DeliveryMethod, list[Donor]] = defaultdict(list)
    invalid_rows = []
    for donor in ingest.donors:
        statement_type = donor.merge_fields[schema.statement_type_header].strip().casefold()
        delivery = methods.get(statement_type)
        if delivery is None:
            invalid_rows.append(donor.row_index + 2)
        else:
            groups[delivery].append(donor)

    if invalid_rows:
        rows = ", ".join(str(row) for row in invalid_rows[:10])
        detail = f"{rows} and {len(invalid_rows) - 10} more" if len(invalid_rows) > 10 else rows
        message = f"Set {schema.statement_type_header} to Emailed or Mailed in CSV row(s) {detail}."
        raise CsvError(message, operator_message=message)

    if DeliveryMethod.EMAIL in groups:
        missing = [h for h in schema.required_headers_email_delivery if h not in ingest.raw_header]
        if missing:
            message = f"Emailed statements require column(s): {', '.join(missing)}"
            raise CsvError(message, operator_message=message)

    return {
        delivery: replace(
            ingest,
            donors=donors,
            raw_rows={d.row_index: ingest.raw_rows[d.row_index] for d in donors},
            gift_issues={
                d.row_index: ingest.gift_issues[d.row_index]
                for d in donors
                if d.row_index in ingest.gift_issues
            },
        )
        for delivery, donors in groups.items()
    }


# Validation


@dataclass
class ValidationReport:
    blocking: list[str] = field(default_factory=list)
    general_warnings: list[Warning_] = field(default_factory=list)
    rows: dict[int, list[Warning_]] = field(default_factory=dict)
    duplicate_hits: dict[int, list[HistoryHit]] = field(default_factory=dict)
    auto_skip_rows: set[int] = field(default_factory=set)
    exception_rows: set[int] = field(default_factory=set)

    def _add(self, row_index: int, warning: Warning_) -> None:
        self.rows.setdefault(row_index, []).append(warning)

    @property
    def has_blocking_errors(self) -> bool:
        return bool(self.blocking)

    def to_csv_bytes(self) -> bytes:
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["row_index", "constituent_id", "rule_id", "severity", "message"])
        for row_index in sorted(self.rows):
            for w in self.rows[row_index]:
                writer.writerow([row_index, "", w.rule_id, w.severity, w.message])
        return buf.getvalue().encode("utf-8")


HistoryLookup = Callable[[list[str]], dict[str, list[HistoryHit]]]


def validate(
    ingest: IngestResult,
    delivery: DeliveryMethod,
    *,
    history_lookup: HistoryLookup | None = None,
    upload_counts: Counter[str] | None = None,
) -> ValidationReport:
    report = ValidationReport()

    for idx in ingest.incomplete_groups:
        report.general_warnings.append(
            Warning_(
                "W-GRP",
                "warning",
                f"Gift group {idx} has an amount column but no matching date column",
            )
        )

    for row_index, issues in ingest.gift_issues.items():
        for w in issues:
            report._add(row_index, w)
            if w.rule_id == _IRA_ATTRIBUTION_ERROR:
                report.exception_rows.add(row_index)

    if upload_counts is None:
        upload_counts = Counter(donor.constituent_id for donor in ingest.donors)

    for donor in ingest.donors:
        row_index = donor.row_index

        if not donor.gifts:
            report._add(row_index, Warning_("W-NOGIFT", "warning", "Donor has zero gifts"))

        workplace_gifts = [gift for gift in donor.gifts if gift.is_workplace_giving]
        if workplace_gifts and not any(gift.is_individual for gift in workplace_gifts):
            report._add(
                row_index,
                Warning_("W-WORKPLACE", "warning", WORKPLACE_GIVING_WITHOUT_INDIVIDUAL),
            )

        occurrences = upload_counts[donor.constituent_id]
        if occurrences > 1:
            report._add(
                row_index,
                Warning_(
                    "W-DUPFILE",
                    "warning",
                    f"Constituent ID {donor.constituent_id} appears "
                    f"{occurrences} times in this upload",
                ),
            )

        if delivery == DeliveryMethod.EMAIL:
            if not donor.email.strip():
                report._add(row_index, Warning_("W-NOEMAIL", "error", "Email address is blank"))
                report.auto_skip_rows.add(row_index)

        if delivery == DeliveryMethod.MAIL:
            missing = []
            if not donor.addressee.strip():
                missing.append("Addressee")
            if not donor.address_lines:
                missing.append("Address Line 1")
            if not donor.city.strip():
                missing.append("City")
            if not donor.state.strip():
                missing.append("State")
            if not donor.zip.strip():
                missing.append("ZIP Code")
            if missing:
                report._add(
                    row_index,
                    Warning_(
                        "W-ADDR", "warning", f"Missing address field(s): {', '.join(missing)}"
                    ),
                )

    if history_lookup is not None:
        cids = list(dict.fromkeys(donor.constituent_id for donor in ingest.donors))
        hits_by_cid = history_lookup(cids)
        for donor in ingest.donors:
            hits = hits_by_cid.get(donor.constituent_id)
            if hits:
                report.duplicate_hits[donor.row_index] = hits
                for hit in hits:
                    report._add(donor.row_index, Warning_("W-DUPHIST", "warning", hit.as_message()))

    return report
