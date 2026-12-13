"""Single classification rule: is a POS order a Mini Mart retail sale?

Mini Mart checkouts deliberately reuse the POS ledger models (``PosOrder``,
``PosOrderLine``, ``PosTender``) so stock, tender capture, receipts and the
immutable finance ledger keep exactly one implementation. The cost of that
reuse is that every POS-shaped query has to be able to tell a retail sale
apart from restaurant / bar / takeaway / room-service business.

That distinction lives here, once, so the POS screens, the Room Service
screens and the finance outlet reports cannot disagree with each other.

Two independent criteria are used:

* ``minimart_sale`` — the durable one-to-one relation. Every Mini Mart sale
  row owns exactly one POS order, so this is the authoritative test and it
  survives even if an order's ``metadata`` is later amended by another flow.
* ``metadata.minimart`` — the legacy flag written by earlier releases. It is
  kept so historical retail sales that predate the relation still classify.

Why not ``exclude(metadata__minimart=True)``?

    A JSON key that is ABSENT evaluates to SQL NULL. ``NULL = true`` is NULL
    and ``NOT NULL`` is still NULL, which SQL treats as false — so an
    ``exclude()`` on that lookup drops EVERY row, including genuine restaurant
    and bar orders. The predicate below is written positively
    (``IS NULL OR = false``) and was verified on the JSON lookups of both
    SQLite (development / tests) and MySQL (production).
"""

from django.db.models import Q

#: Definitive "this order is a POS-managed sale" predicate.
POS_OWNED_ORDER = Q(minimart_sale__isnull=True) & (
    Q(metadata__minimart=False) | Q(metadata__minimart__isnull=True)
)


def exclude_minimart_orders(queryset):
    """Return ``queryset`` without any Mini Mart retail sale.

    Safe to apply to any ``PosOrder`` queryset: it never removes restaurant,
    bar, takeaway or room-service orders, and it never deletes or mutates a
    Mini Mart record — it only classifies it out of the POS-facing result.
    """
    return queryset.filter(POS_OWNED_ORDER)


def is_minimart_order(order) -> bool:
    """Python-side twin of :func:`exclude_minimart_orders`, for a loaded row."""
    if order is None:
        return False
    if getattr(order, "minimart_sale_id", None):
        return True
    metadata = getattr(order, "metadata", None)
    return isinstance(metadata, dict) and metadata.get("minimart") is True
