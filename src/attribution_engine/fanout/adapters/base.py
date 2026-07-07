"""the adapter contract api and base dto

each network's request body is described by a pydantic model (its dto)
this dto must inherit from conversion dto and implement from_conversion
that method must be pure and deterministic, specially stable around the event_id

the base adapter is generic over that dto, so a concrete adapter is just

    class MetaAdapter(BaseAdapter[MetaEvent]):
        network = "meta"

The base resolves the model from the [MetaEvent] type argument and does the rendering
the adapter adds nothing but its network name
"""

from typing import Any, ClassVar, Self, get_args, get_origin

from pydantic import BaseModel

from attribution_engine.messaging.adnetwork.schemas import Conversion, Network


class ConversionDTO(BaseModel):
    """base of every network payload model. event_id is mandatory"""

    event_id: str

    @classmethod
    def from_conversion(cls, conversion: Conversion) -> Self:
        """
        create the concrete dto from the original conversion
        must be deterministic on event_id
        """
        raise NotImplementedError


class BaseAdapter[ModelT: ConversionDTO]:
    # the network name. it is used for registering the class
    network: ClassVar[Network]
    # the concrete dto, populated in the __init_subclass__ to allow declarative generic typing
    _dto: ClassVar[type[ConversionDTO]]

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        # pull the model out of BaseAdapter[SomeModel] so the adapter body stays a bare declaration
        for base in getattr(cls, "__orig_bases__", ()):
            if get_origin(base) is BaseAdapter:
                (cls._dto,) = get_args(base)
                return

    def payload(self, conversion: Conversion) -> dict[str, Any]:
        """render the network request body
        mode="json" to avoid serialization problems (datetime -> ISO, Decimal -> exact string, ULID/UUID, etc)
        exclude_none drops absent optional fields
        """
        return self._dto.from_conversion(conversion).model_dump(mode="json", exclude_none=True)
