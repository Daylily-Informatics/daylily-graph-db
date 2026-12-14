"""Public release identity. No network calls or Git operations on the runner."""

import argparse
import json
from pathlib import Path
import re


def release_file(value):
    info = json.loads(Path(value).read_text(encoding="utf-8"))
    if not isinstance(info, dict) or set(info) != {"release_tag", "release_commit"}:
        raise argparse.ArgumentTypeError("Specify release_tag and release_commit only")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", str(info["release_tag"])):
        raise argparse.ArgumentTypeError("Expected the numeric TapDB release tag")
    if not re.fullmatch(r"[0-9a-f]{40}", str(info["release_commit"])):
        raise argparse.ArgumentTypeError("Expected the full Git commit for the release")
    return info


def options(parser):
    parser.add_argument(
        "--release",
        type=release_file,
        help="Public JSON for the exact installed TapDB release tag and source commit",
    )
    parser.add_argument(
        "--kit-revision",
        help="Source commit of the kit used for measurement, separate from TapDB",
    )


def attribute(doc, opts):
    """Allow attribution on capture or during assembly of a known submission."""
    if opts.release:
        installed = doc["versions"]["daylily-tapdb"]
        if (
            installed != opts.release["release_tag"]
            or doc["revision"] not in opts.release.values()
        ):
            raise ValueError(
                "Release does not match installed TapDB and client revision"
            )
        for field, value in opts.release.items():
            if doc.setdefault(field, value) != value:
                raise ValueError("Cannot overwrite a recorded TapDB release")
    if opts.kit_revision:
        if not re.fullmatch(r"[0-9a-f]{40}", opts.kit_revision):
            raise ValueError("Use a full source commit for the benchmark kit")
        if doc.setdefault("kit_revision", opts.kit_revision) != opts.kit_revision:
            raise ValueError("Cannot overwrite a recorded benchmark kit revision")
