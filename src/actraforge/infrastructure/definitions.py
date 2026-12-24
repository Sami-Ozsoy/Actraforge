"""Load the configured action definitions and target profiles."""

import json
from pathlib import Path

from actraforge.domain import ActionDefinition, TargetProfile
from actraforge.infrastructure.codec import CodecError, decode
from actraforge.infrastructure.db import Definitions

DEFINITIONS_FILE_ENV = "ACTRAFORGE_DEFINITIONS_FILE"


def load_definitions(path: str | Path) -> Definitions:
    """Read a mapping of definition names to codec-encoded definition/profile pairs."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (ValueError, RecursionError) as error:
        raise CodecError("Invalid definitions JSON") from error
    if not isinstance(raw, dict) or not raw:
        raise CodecError("Expected a nonempty mapping of configured definitions")
    definitions: dict[str, tuple[ActionDefinition, TargetProfile]] = {}
    for name, encoded in raw.items():
        match decode(encoded):
            case (ActionDefinition() as definition, TargetProfile() as profile):
                if name == definition.definition_id and (
                    definition.target_profile.profile_id,
                    definition.target_profile.version,
                ) == (profile.profile_id, profile.version):
                    definitions[name] = definition, profile
                    continue
        raise CodecError("Configured definition and target profile must agree")
    return definitions
