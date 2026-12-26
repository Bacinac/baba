# cuda.bindings.runtime is a compiled extension that ships no type information;
# this declares every name in it as dynamically typed.
from typing import Any

def __getattr__(name: str) -> Any: ...
