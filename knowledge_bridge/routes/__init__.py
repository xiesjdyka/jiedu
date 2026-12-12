"""Modular route registration package for knowledge_bridge.web."""
from pydantic import BaseModel


class OwnerConfirmRequest(BaseModel):
    owner_confirmed: bool = False


def register_all(w):
    from . import (
        archives_sources,
        butler,
        client_access,
        knowledge_base,
        memory,
        protection,
        wiki,
    )

    w.OwnerConfirmRequest = OwnerConfirmRequest
    for module in (
        butler,
        protection,
        client_access,
        knowledge_base,
        archives_sources,
        memory,
        wiki,
    ):
        module.register(w)
