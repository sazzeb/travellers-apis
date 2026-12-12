from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, field_validator

class Place(BaseModel):
    model_config = ConfigDict(from_attributes=True, str_strip_whitespace=True, allow_inf_nan=False)
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(min_length=1, max_length=4000)
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)


class PlaceOut(Place):
    id: int


class VectorQuery(BaseModel):
    embedding: list[FiniteFloat] = Field(min_length=384, max_length=384)

    @field_validator("embedding")
    @classmethod
    def unit_range(cls, vector):
        if not any(vector) or max(map(abs, vector)) > 1:
            raise ValueError("Expected a nonzero normalized embedding")
        return vector


class PlaceIn(Place):
    vector: VectorQuery | None = None


