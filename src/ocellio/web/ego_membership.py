"""Project membership for a node list only (ego mode, Pulse v3 a40/a44).

Shared by ``/api/graph?focus=`` (``api._pulse_context``, also the
feed expander) and the entity page (``entity_data.load_membership``):
the same result as the global index (``pulse_data._project_index``) for
these nodes, without reading every node (review a40). Lives as its own module
so the entity page's data layer imports nothing from the router
(a44 review). Read-only; ``index_from_rows`` filters secrets in Python.
"""
from __future__ import annotations

import asyncpg

from ocellio.web.project_sets import ProjectMembership, index_from_rows

# Active part_of edges of the nodes plus one level above, from their targets —
# build_membership adds the parents of a node's projects (and the
# grandparents of a project node) to its project set.
_EGO_PART_OF_SQL = """
WITH l1 AS (
  SELECT src_id, dst_id FROM edges
   WHERE valid_to IS NULL AND label = 'part_of' AND src_id = ANY($1::uuid[]))
SELECT src_id, dst_id FROM l1
UNION
SELECT e.src_id, e.dst_id FROM edges e
 WHERE e.valid_to IS NULL AND e.label = 'part_of'
   AND e.src_id IN (SELECT dst_id FROM l1)
"""


async def ego_membership(conn: asyncpg.Connection,
                         node_ids: list[str]) -> ProjectMembership:
    """Project membership for ``node_ids``: reads the part_of edges above and the
    rows of their ends; secrets drop out in ``index_from_rows``."""
    part_of = await conn.fetch(_EGO_PART_OF_SQL, node_ids)
    ids = set(node_ids) | {str(r["dst_id"]) for r in part_of}
    rows = await conn.fetch(
        "SELECT id, kind, title, status, updated_at FROM nodes "
        "WHERE id = ANY($1::uuid[])", list(ids))
    membership, _visible, _projects = index_from_rows(rows, part_of)
    return membership
