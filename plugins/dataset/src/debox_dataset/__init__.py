"""debox-dataset: lake tables. Delta tables in lake scopes, written, read and inspected."""

from __future__ import annotations

from debox.dispatch import ModuleSpec
from debox_dataset import contracts, doctor, handlers, manage, quality
from debox_dataset.configs import DatasetConfig
from debox_dataset.facade import DatasetFacade
from debox_dataset.refs import ARTIFACT_TYPE

# owns_scope=False: lakes are storage scopes of kind `lake`, which storage gives the dataset
# module to write (its LAKE_OWNER); the module has no scope of its own
MODULE = ModuleSpec(
    "dataset",
    DatasetConfig,
    (
        *handlers.HANDLERS,
        *quality.HANDLERS,
        *manage.HANDLERS,
        *contracts.HANDLERS,
        *doctor.HANDLERS,
    ),
    artifact_types=(ARTIFACT_TYPE,),
    facade=DatasetFacade,  # s.dataset["alias.table"]
)

__all__ = ["MODULE"]
