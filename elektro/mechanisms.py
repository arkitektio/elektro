"""Mechanisms as data: ensure a definition exists on the server, keyed by its hash."""

from typing import TYPE_CHECKING

from elektro_mechanisms import MechanismDefinition, definition_hash, validate

from elektro.api.schema import Mechanism, MechanismRefInput

if TYPE_CHECKING:
    from elektro.elektro import Elektro


async def aensure_mechanism(
    elektro: "Elektro",
    definition: MechanismDefinition,
    source_mod: str | None = None,
    converter: str | None = None,
) -> Mechanism:
    """The server's mechanism for these dynamics, created if missing (idempotent by hash)."""
    validate(definition)
    return await elektro.acreate_mechanism(
        definition=definition.model_dump(mode="json"),
        source_mod=source_mod,
        converter=converter,
    )


def pin(name: str, definition: MechanismDefinition) -> MechanismRefInput:
    """A model config's pin of ``definition`` under ``name``."""
    return MechanismRefInput(name=name, hash=definition_hash(definition))
