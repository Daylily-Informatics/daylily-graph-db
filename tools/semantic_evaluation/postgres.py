"""Two fixed SQL plans and the owner-local semantic API under matched scope."""

from sqlalchemy import and_, func, literal, select

from daylily_tapdb.models.instance import generic_instance
from daylily_tapdb.models.lineage import generic_instance_lineage

from .cases import (
    LINEAGE_VERSION, ROUTES, RULE_VERSION, TYPES, Answer, Bound, Identity, code,
    one_per_target,
)


def registry():
    from daylily_tapdb.semantics import NativeRule, Predicate, Role, SemanticRegistry

    predicates = []
    rules = []
    for step in dict.fromkeys(hop for path in ROUTES.values() for hop in path):
        name = step.relation if step.reverse else step.predicate
        predicates.append(Predicate(
            name=name,
            source=step.target if step.reverse else step.source,
            target=step.source if step.reverse else step.target,
            inverse=step.predicate if step.reverse else None,
        ))
        rules.append(NativeRule(
            predicate=name, relationship_type=step.relation,
            direction="parent_to_child", version=LINEAGE_VERSION,
        ))
    for name, path in ROUTES.items():
        predicates.append(Predicate(
            name=name, source=path[0].source, target=path[-1].target,
            paths=(tuple(step.predicate for step in path),),
        ))
    return SemanticRegistry(
        service_id="evaluation", version=RULE_VERSION,
        roles=tuple(Role(name=role, templates=(code(role),)) for role in TYPES),
        predicates=tuple(predicates), rules=tuple(rules),
    )


class Reader:
    """A single writer target, immutable owner scope and closed fixture."""

    def __init__(self, rt, db, bound: Bound, scope: str):
        self.rt, self.db, self.bound = rt, db, bound
        self.scope = scope
        self.hidden = tuple(bound.nodes[i].euid for i in bound.fixture.hidden(scope))

    def policy(self, row):
        return and_(
            row.tenant_id == self.rt.tenant,
            row.domain_code == self.rt.domain,
            row.issuer_app_code == self.rt.owner,
            row.is_deleted.is_(False),
            row.euid.not_in(self.hidden),
        )

    def rebuild(self):
        """On-demand strategies have no refresh work."""

    def read(self, question: str, root: str, *, ids_only: bool) -> Answer | dict:
        raise NotImplementedError

    def for_comparison(self, question: str, response: Answer) -> Answer:
        """Called after the stopwatch stops, never during proof assembly."""
        return response


class Semantic(Reader):
    """Measure the public, evidence-bearing contract as delivered."""

    def __init__(self, *args):
        super().__init__(*args)
        self.registry = registry()

    def read(self, question: str, root: str, *, ids_only: bool) -> dict:
        from daylily_tapdb.semantics import (
            SemanticIncompleteError, SemanticQuery, SemanticVisibility, related,
        )

        if ids_only:
            raise ValueError("The semantic API includes evidence")
        request = SemanticQuery(
            root_euid=root, predicate=question, rule_version=RULE_VERSION,
            mode="strict", max_nodes=10_000, max_edges=50_000,
            max_results=10_000, max_depth=32,
        )
        with self.rt.actor("evaluation-read"), self.db.session_scope(read_snapshot=True) as session:
            try:
                return related(
                    session, request, registry=self.registry,
                    tenant_scope=frozenset({str(self.rt.tenant)}),
                    visibility=SemanticVisibility(instance=self.policy, lineage=self.policy),
                )
            except SemanticIncompleteError as exc:
                return {"meta": exc.meta, "items": []}

    def for_comparison(self, question: str, data: dict) -> Answer:
        # The public response already contains a complete ordered witness.
        # Only the independent answer key needs it in the ordinal kit's shape.
        meta = data["meta"]
        ids = frozenset(item["euid"] for item in data["items"])
        proofs = []
        for item in data["items"]:
            if len(item["witness"]) != len(ROUTES[question]):
                return Answer(ids, None)
            proof = []
            for step, hop in zip(ROUTES[question], item["witness"], strict=True):
                source = Identity(hop["source_euid"], hop["source_revision"])
                if not proof:
                    proof.append(source)
                if (
                    proof[-1] != source or hop["relationship_type"] != step.relation
                    or hop["version"] != LINEAGE_VERSION
                    or hop["direction"] != ("child_to_parent" if step.reverse else "parent_to_child")
                ):
                    return Answer(ids, None)
                proof.extend((
                    Identity(hop["lineage_euid"], hop["lineage_revision"]),
                    Identity(hop["target_euid"], hop["target_revision"]),
                ))
            if proof[-1] != Identity(item["euid"], item["record_revision"]):
                return Answer(ids, None)
            proofs.append(tuple(proof))
        return Answer(
            ids, tuple(proofs),
            complete=meta["complete"], partial=meta["partial"], truncated=meta["truncated"],
        )


class FixedSQL(Reader):
    """Set-oriented fixed joins. This baseline knows the complete path shape."""

    def source(self, question, *, root=None, ids_only=False):
        route = ROUTES[question]
        nodes = generic_instance.__table__
        edges = generic_instance_lineage.__table__
        first = nodes.alias("root_node")

        def typed(node, role):
            return and_(
                self.policy(node.c), node.c.category == "data",
                node.c.type == "evaluation", node.c.subtype == role,
                node.c.version == "1.0",
            )

        # Carry only the visible frontier between hops. A flat join of all
        # eleven RLS-protected aliases can multiply unrelated rows before
        # PostgreSQL applies the single-root filter.
        initial = select(
            first.c.uid, first.c.euid.label("root_euid"),
            first.c.record_revision.label("root_revision"),
        ).where(typed(first, route[0].source))
        if root is None:
            # Restrict bulk materialization to this batch, even on a reused target.
            roots = [0] if question == "impact" else [
                c.result for c in self.bound.fixture.cases
            ]
            initial = initial.where(first.c.euid.in_([self.bound.nodes[i].euid for i in roots]))
        else:
            initial = initial.where(first.c.euid == root)
        frontier = initial.cte("roots").prefix_with("MATERIALIZED", dialect="postgresql")
        for i, step in enumerate(route):
            edge, nxt = edges.alias(f"e{i}"), nodes.alias(f"n{i}")
            a, b = edge.c.parent_instance_uid, edge.c.child_instance_uid
            if step.reverse:
                a, b = b, a
            trail = [] if ids_only else list(frontier.c)[1:] + [
                edge.c.euid.label(f"edge_{i}"), edge.c.record_revision.label(f"edge_rev_{i}"),
            ]
            adjacent = (
                select(b.label("uid"), *trail)
                .select_from(frontier.join(edge, a == frontier.c.uid))
                .where(
                    self.policy(edge.c), edge.c.relationship_type == step.relation,
                    edge.c.version == LINEAGE_VERSION, edge.c.bstatus == "active",
                    edge.c.json_addl["properties"]["v0_edge"].is_(None),
                )
                .cte(f"edges_{i}").prefix_with("MATERIALIZED", dialect="postgresql")
            )
            columns = [nxt.c.euid.label(f"node_{i}")]
            if not ids_only:
                columns.append(nxt.c.record_revision.label(f"node_rev_{i}"))
            frontier = (
                select(nxt.c.uid, *list(adjacent.c)[1:], *columns)
                .select_from(adjacent.join(nxt, nxt.c.uid == adjacent.c.uid))
                .where(typed(nxt, step.target))
                .cte(f"nodes_{i}").prefix_with("MATERIALIZED", dialect="postgresql")
            )

        target = frontier.c[f"node_{len(route) - 1}"]
        if ids_only:
            return select(target).distinct()
        return select(
            literal(question), frontier.c.root_euid, target,
            func.jsonb_build_array(*list(frontier.c)[1:]),
        )

    def read(self, question: str, root: str, *, ids_only: bool) -> Answer:
        with self.rt.actor("evaluation-read"), self.db.session_scope(read_snapshot=True) as session:
            rows = session.execute(self.source(question, root=root, ids_only=ids_only))
            if ids_only:
                return Answer(frozenset(rows.scalars()), None)
            paths = [
                tuple(Identity(raw[i], raw[i + 1]) for i in range(0, len(raw), 2))
                for _, _, _, raw in rows
            ]
        return one_per_target(paths, self.bound)
