"""Registry loading, verification, and ChangeSpec bundle compilation."""

from patchwright.registry.compiler import (
    build_registry,
    compile_rule_file,
    draft_rule,
    extract_operation_schema,
)
from patchwright.registry.loader import (
    RegistryEntry,
    RegistryIndex,
    canonical_spec_bytes,
    compute_spec_sha256,
    load_change_spec,
    load_registry_index,
    load_specs_from_registry,
)

__all__ = [
    "RegistryEntry",
    "RegistryIndex",
    "build_registry",
    "canonical_spec_bytes",
    "compile_rule_file",
    "compute_spec_sha256",
    "draft_rule",
    "extract_operation_schema",
    "load_change_spec",
    "load_registry_index",
    "load_specs_from_registry",
]
