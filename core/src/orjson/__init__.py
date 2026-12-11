"""`import orjson` lands here: the compiled orjson is installed nowhere (see
the root pyproject), and `home_core.stdlib_orjson` answers on `json`."""

from home_core.stdlib_orjson import (  # noqa: F401
    OPT_APPEND_NEWLINE,
    OPT_INDENT_2,
    OPT_NAIVE_UTC,
    OPT_NON_STR_KEYS,
    OPT_OMIT_MICROSECONDS,
    OPT_PASSTHROUGH_DATACLASS,
    OPT_PASSTHROUGH_DATETIME,
    OPT_PASSTHROUGH_SUBCLASS,
    OPT_SERIALIZE_DATACLASS,
    OPT_SERIALIZE_NUMPY,
    OPT_SERIALIZE_UUID,
    OPT_SORT_KEYS,
    OPT_STRICT_INTEGER,
    OPT_UTC_Z,
    JSONDecodeError,
    JSONEncodeError,
    dumps,
    loads,
)
