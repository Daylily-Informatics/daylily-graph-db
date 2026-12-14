"""Engine identity for this TapDB qualification target.

RDS exposes the compatible PostgreSQL minor in EngineVersion. Only the
authenticated Aurora writer reports the Aurora patch level.
"""

POSTGRES_VERSION = "18.6"
POSTGRES_VERSION_NUM = 180006
AURORA_VERSION = "18.6.2"
