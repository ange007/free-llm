# -*- coding: utf-8 -*-
"""`catalogue_stamp` - who each catalogue row is and what it costs, written beside the row.

A reader that cannot ask the identity layer (the orchestrator's panel host carries no gateway module: `identity` needs the rating matcher, which reads the
gateway's stores) reads the answer the writer of the catalogue worked out. Every row gets two keys:

  identity     {product, line, family, name}   `identity.model_key` of the id the account is asked for (product: that id; line: across snapshots;
               family: the same weights at any provider, in any precision: the key rows of different providers are ONE model by) and
               `rating_match.display_name` (what a table calls the model)
  price_class  {class, source}                 `modelplan.quota.row_class`: `identity.price_class` of the row as the planner would write it, with the
               learned kinds and the owner's free accounts - `free`, `included`, `priced` or `unknown`

The writers of the catalogue call `stamp` as their last step (`model-catalog`, `provider-discover`), so a row the one adds the other stamps too.
A row nothing can judge is stamped `unknown`, never left out: a reader treats a row with no stamp as unread, not as free.
"""
import identity
import rating_match
import provider_map


def _row_class(row, free_accounts):
    try:
        from modelplan import quota
        klass, source = quota.row_class(row, free_accounts)
    except Exception:                                    # noqa: BLE001 - a class that cannot be worked out is no class: unknown, never free
        klass, source = identity.UNKNOWN, "error"
    return {"class": klass, "source": source}


def stamp(models, free_accounts=()):
    """Stamp every row of `models` (`{basket: [row]}`, the catalogue's `models`) in place. Returns how many rows were stamped."""
    reg = provider_map.load().registry
    free = set(free_accounts or ())
    count = 0
    for basket, rows in (models or {}).items():
        for row in rows if isinstance(rows, list) else ():
            if not isinstance(row, dict) or not row.get("id"):
                continue
            seen = dict(row, provider=row.get("provider") or basket)
            who = identity.of_row(reg, seen)
            key = identity.model_key(row["id"], who, reg)
            row["identity"] = {"product": key.product, "line": key.line, "family": key.family, "name": rating_match.display_name(row["id"])}
            row["price_class"] = _row_class(seen, free)
            count += 1
    return count
