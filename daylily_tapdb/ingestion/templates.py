"""Coordinates of the installed, operator-seeded ingestion templates."""

from .contracts import SOURCE_TYPES, IngestionError

RECORD = "integration/import/record/1.0/"
RECEIPT = "integration/import/receipt/1.0/"
SOURCE_RELATION = "import_source"
PROJECTION_RELATION = "mapped_instance"
WRITER_TOKEN = object()


def source_template(source_type: str) -> str:
    if source_type not in SOURCE_TYPES:
        raise IngestionError("unknown input type")
    return f"integration/source/{source_type}/1.0/"


def managed(obj: object) -> bool:
    if (
        getattr(obj, "category", None) != "integration"
        or getattr(obj, "version", None) != "1.0"
    ):
        return False
    kind, subtype = getattr(obj, "type", None), getattr(obj, "subtype", None)
    return (kind == "source" and subtype in SOURCE_TYPES) or (
        kind == "import" and subtype in {"record", "receipt"}
    )


def protected(obj: object) -> bool:
    if managed(obj):
        return True
    if hasattr(obj, "parent_instance_uid"):
        return managed(obj.parent_instance) or managed(obj.child_instance)
    return False
