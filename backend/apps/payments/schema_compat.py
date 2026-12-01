# apps/payments/schema_compat.py
"""Schema-drift compatibility helpers for ``payments_refund``.

Historically, ``payments.0003_refund_cancellation_request`` could be recorded as
applied via ``--fake`` without physically adding ``cancellation_request_id`` to
``payments_refund`` on MySQL. Migration ``payments.0005`` repairs the column at
deploy time, and these helpers keep every runtime read/write path resilient even
before migrations finish or on any drifted environment.
"""
from __future__ import annotations

import logging
from decimal import Decimal

from django.db import DatabaseError, connection
from django.db.models import Sum

from .models import Refund

logger = logging.getLogger("apps")

# Cached per connection alias once verified True; False is re-checked on demand
# so an online migration starts using the real column immediately without a
# worker restart.
_COLUMN_CONFIRMED_ALIASES: set[str] = set()


def refund_has_cancellation_request_column(using: str = "default") -> bool:
    if using in _COLUMN_CONFIRMED_ALIASES:
        return True
    conn = connection if using == "default" else None
    if conn is None:
        from django.db import connections
        conn = connections[using]
    try:
        with conn.cursor() as cursor:
            if "payments_refund" not in conn.introspection.table_names(cursor):
                return False
            cols = {
                col.name
                for col in conn.introspection.get_table_description(cursor, "payments_refund")
            }
        if "cancellation_request_id" in cols:
            _COLUMN_CONFIRMED_ALIASES.add(using)
            return True
        return False
    except DatabaseError as exc:
        logger.warning("Could not introspect payments_refund schema (%s)", exc)
        return False


def clear_refund_schema_cache() -> None:
    """Test helper to reset cached column detection after DDL changes."""
    _COLUMN_CONFIRMED_ALIASES.clear()


def safe_refund_queryset(*, select_related_fields: tuple[str, ...] = ("payment", "booking", "requested_by")):
    """Return a Refund queryset that never selects a missing cancellation_request column."""
    has_col = refund_has_cancellation_request_column()
    qs = Refund.objects.all()
    if not has_col:
        qs = qs.defer("cancellation_request")
    fields = [
        field for field in select_related_fields
        if has_col or not (field == "cancellation_request" or field.startswith("cancellation_request__"))
    ]
    if fields:
        qs = qs.select_related(*fields)
    return qs


def refunds_for_enquiry(enquiry) -> list[Refund]:
    """Load Refund rows linked to ``enquiry`` without crashing on schema drift."""
    cached = getattr(enquiry, "_prefetched_refund_rows", None)
    if cached is not None:
        return list(cached)

    try:
        if refund_has_cancellation_request_column():
            return list(
                Refund.objects.filter(cancellation_request_id=enquiry.pk)
                .select_related("payment", "booking", "requested_by")
                .order_by("-created_at")
            )
    except DatabaseError as exc:
        logger.warning("Fallback refund lookup for enquiry #%s (%s)", getattr(enquiry, "pk", None), exc)

    # Fallback when ``cancellation_request_id`` column is absent: match by
    # related payment or booking, preferring metadata.cancellation_reference.
    try:
        qs = safe_refund_queryset()
        if getattr(enquiry, "related_payment_id", None):
            candidates = list(qs.filter(payment_id=enquiry.related_payment_id).order_by("-created_at"))
        elif getattr(enquiry, "related_booking_id", None):
            candidates = list(qs.filter(booking_id=enquiry.related_booking_id).order_by("-created_at"))
        else:
            return []
        cancel_ref = (getattr(enquiry, "cancellation_reference", "") or "").strip()
        if cancel_ref:
            matched = [
                r for r in candidates
                if isinstance(getattr(r, "metadata", None), dict)
                and r.metadata.get("cancellation_reference") == cancel_ref
            ]
            if matched:
                return matched
        return candidates
    except DatabaseError as exc:
        logger.warning("Could not load fallback refunds for enquiry #%s (%s)", getattr(enquiry, "pk", None), exc)
        return []


def attach_refund_summaries_to_enquiries(enquiries) -> list:
    """Batch-load latest refunds and payment processed totals for a page of enquiries."""
    items = list(enquiries)
    if not items:
        return items

    enquiry_ids = [e.pk for e in items if getattr(e, "pk", None)]
    payment_ids = list({e.related_payment_id for e in items if getattr(e, "related_payment_id", None)})

    by_enquiry_id: dict[int, list[Refund]] = {pk: [] for pk in enquiry_ids}
    processed_by_payment_id: dict[int, Decimal] = {}

    try:
        if payment_ids:
            rows = (
                safe_refund_queryset(select_related_fields=())
                .filter(payment_id__in=payment_ids, status=Refund.Status.PROCESSED)
                .values("payment_id")
                .annotate(total=Sum("amount"))
            )
            for row in rows:
                processed_by_payment_id[row["payment_id"]] = Decimal(row["total"] or 0)
    except DatabaseError as exc:
        logger.warning("Could not batch-load payment refund totals (%s)", exc)

    has_col = refund_has_cancellation_request_column()
    if has_col and enquiry_ids:
        try:
            refund_rows = (
                Refund.objects.filter(cancellation_request_id__in=enquiry_ids)
                .select_related("payment", "booking", "requested_by")
                .order_by("-created_at")
            )
            for refund in refund_rows:
                by_enquiry_id.setdefault(refund.cancellation_request_id, []).append(refund)
        except DatabaseError as exc:
            logger.warning("Batch refund load failed; falling back per-payment (%s)", exc)
            has_col = False

    if not has_col:
        booking_ids = list({e.related_booking_id for e in items if getattr(e, "related_booking_id", None)})
        try:
            from django.db.models import Q

            q = Q()
            if payment_ids:
                q |= Q(payment_id__in=payment_ids)
            if booking_ids:
                q |= Q(booking_id__in=booking_ids)
            pool = list(safe_refund_queryset().filter(q).order_by("-created_at")) if q else []
        except DatabaseError:
            pool = []

        for e in items:
            cancel_ref = (getattr(e, "cancellation_reference", "") or "").strip()
            candidates = [
                r for r in pool
                if (e.related_payment_id and r.payment_id == e.related_payment_id)
                or (not e.related_payment_id and e.related_booking_id and r.booking_id == e.related_booking_id)
            ]
            if cancel_ref:
                exact = [
                    r for r in candidates
                    if isinstance(getattr(r, "metadata", None), dict)
                    and r.metadata.get("cancellation_reference") == cancel_ref
                ]
                if exact:
                    candidates = exact
            by_enquiry_id[e.pk] = candidates

    for e in items:
        e._prefetched_refund_rows = by_enquiry_id.get(e.pk, [])
        if getattr(e, "related_payment_id", None):
            e._prefetched_payment_refunded_total = processed_by_payment_id.get(
                e.related_payment_id, Decimal("0.00")
            )

    return items
