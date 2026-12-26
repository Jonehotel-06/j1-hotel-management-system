"""Add the Bar Store stock-account window index to the stock ledger.

Why this migration exists
-------------------------
Every Bin-card / stock-account load reads the movement ledger for ONE store
inside ONE session window:

    SELECT … FROM inventory_stockmovement
     WHERE location_id = %s AND occurred_at >= %s AND occurred_at < %s

The two pre-existing indexes lead with ``item`` and with ``type``, so neither
can serve that predicate: the database walked the location index (or the whole
table) and filtered every row. On a busy bar this is the single hottest read in
the Inventory module and grows with every sale ever recorded.

``inv_movement_loc_occurred_idx`` on (location, occurred_at) matches the
predicate exactly and is used by:

* ``bar_store_service._session_movement_rows`` (stock account + stock accounts
  history + History panel);
* ``bar_store_service.item_history`` movement ledger;
* the stock-at-hand / movement APIs that filter a store by date range.

Backward compatibility
----------------------
Adding an index is additive and reversible: no column, row, constraint or
default changes, nothing is dropped, nothing is rewritten, and every existing
query keeps returning exactly the same rows. ``AddIndex`` is a no-op for data,
and ``RemoveIndex`` in the reverse direction only drops the new index
(see rollback/ROLLBACK_INSTRUCTIONS.md).

Safe to run on a live database: MySQL 8.0+ builds this index online/in-place
(``ALGORITHM=INPLACE, LOCK=NONE``) and SQLite/PostgreSQL build it without
blocking reads.
"""
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("inventory", "0022_seed_bar_store_categories"),
    ]

    operations = [
        migrations.AddIndex(
            model_name="stockmovement",
            index=models.Index(
                fields=["location", "occurred_at"],
                name="inv_movement_loc_occurred_idx",
            ),
        ),
    ]
