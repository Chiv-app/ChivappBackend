from datetime import date, time
from pydantic import BaseModel, Field
from typing import Annotated, List, Literal

from app.services.profile_details import EventType, GroupSize, ProfileType

# Topes para que una sola búsqueda no arme cientos de condiciones LIKE sobre toda la tabla (S-09).
SearchTerm = Annotated[str, Field(max_length=60)]


class MusicianSearchFilters(BaseModel):
    city: str | None = Field(default=None, max_length=120)
    genres: List[SearchTerm] | None = Field(default=None, max_length=15)
    instruments: List[SearchTerm] | None = Field(default=None, max_length=15)
    min_price_per_event: float | None = None
    max_price_per_event: float | None = None
    available_date: date | None = None
    # Opcional junto con available_date: exige que esa hora esté libre.
    available_time: time | None = None
    profile_type: ProfileType | None = None
    group_sizes: List[GroupSize] | None = Field(default=None, max_length=5)
    # El músico debe animar todos los tipos de evento elegidos.
    event_types: List[EventType] | None = Field(default=None, max_length=9)
    sort_by: Literal["recommended", "price_asc", "price_desc", "rating_desc"] = "recommended"
    skip: int = 0
    limit: int = 20


class MusicianSearchResult(BaseModel):
    musician_id: str           # musician_profile.id
    slug: str | None = None
    stage_name: str
    city: str | None
    zone: str | None
    genres: list[str] | None
    instruments: list[str] | None
    price_per_event: float | None
    price_per_hour: float | None = None
    availability_type: str | None = None
    rating_avg: float | None
    rating_count: int | None
    main_image_url: str | None = None
    is_verified: bool = True
    profile_type: str = "solo"
    group_size: str | None = None

    model_config = {"from_attributes": False}
