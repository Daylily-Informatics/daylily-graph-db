"""Read the original local writer through a private, operator-supplied Unix relay.

The native server stays on its own TCP loopback. A direct Unix connection to
PostgreSQL cannot satisfy the physical TCP address and port in the inventory.
The operating service supplies the isolated, credential-free relay.
"""

from __future__ import annotations

import os
import stat
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Mapping

from sqlalchemy import event
from sqlalchemy.engine import Connection

from daylily_tapdb import runtime_principal
from daylily_tapdb.backup.errors import BackupVerificationError


def _endpoint(socket_dir: Path, config: Mapping[str, Any]) -> Path:
    if (
        config.get("engine_type") != "local"
        or config.get("host") != "localhost"
        or config.get("hostaddr")
        or config.get("unix_socket_dir")
        or str(config.get("port")) != "5432"
        or str(config.get("server_port", "5432")) != "5432"
    ):
        raise BackupVerificationError(
            "Private source proof requires the original local TCP endpoint on localhost:5432"
        )
    # libpq treats a comma as a list of alternate hosts. This transport
    # authorizes a single canonical directory and no alternate connection.
    if (
        not socket_dir.is_absolute()
        or "," in str(socket_dir)
        or socket_dir.resolve() != socket_dir
    ):
        raise BackupVerificationError(
            "Select one absolute canonical source socket directory"
        )
    info = socket_dir.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o700
        or info.st_uid != os.geteuid()
    ):
        raise BackupVerificationError(
            "The source socket directory must be operator-owned and mode 0700"
        )
    return socket_dir / ".s.PGSQL.5432"


def validate_source(
    socket_dir: Path, config: Mapping[str, Any], control: Mapping[str, Any]
) -> None:
    """Check transport selection at planning time without opening a socket."""
    _endpoint(socket_dir, config)
    _endpoint(socket_dir, control)


@contextmanager
def proof_session(
    cfg: Mapping[str, Any], *, isolation_level: str, socket_dir: Path
) -> Iterator[Connection]:
    """Open one of the two read-only source sessions for a reviewed relocation."""
    info = _endpoint(socket_dir, cfg).lstat()
    if (
        not stat.S_ISSOCK(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_uid != os.geteuid()
    ):
        raise BackupVerificationError(
            "The source relay must be an operator-owned Unix socket with mode 0600"
        )
    target = runtime_principal._target(cfg)
    engine = runtime_principal._operator_engine(cfg, target, isolation_level)

    @event.listens_for(engine, "do_connect")
    def _private_transport(_dialect, _record, _args, params):
        # Only libpq's transport changes. Keep the configured identity, operator
        # credentials, original database and physical server checks intact.
        params["host"] = str(socket_dir)

    with runtime_principal._verified_session(
        engine, target, read_only=True
    ) as connection:
        yield connection
