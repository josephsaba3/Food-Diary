from datetime import date
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Category(StrEnum):
    breakfast = "breakfast"
    mid_morning_snack = "mid_morning_snack"
    lunch = "lunch"
    mid_afternoon_snack = "mid_afternoon_snack"
    dinner = "dinner"
    evening_snack = "evening_snack"


CATEGORIES = {"breakfast": "Breakfast", "mid_morning_snack": "Morning snack", "lunch": "Lunch",
              "mid_afternoon_snack": "Afternoon snack", "dinner": "Dinner", "evening_snack": "Evening snack"}
IMPORT_FROM = {"breakfast": "breakfast", "lunch": "dinner", "dinner": "dinner"}
MealTime = Annotated[str | None, Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")]


class MealInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    food: str = Field(min_length=1, max_length=5000)
    time: MealTime = None
    symptoms: str = Field(default="", max_length=5000)
    symptom_status: Literal["unrecorded", "none", "reported"] = "unrecorded"
    expected_version: int = Field(ge=0)

    @field_validator("time", mode="before")
    @classmethod
    def empty_time(cls, value):
        return None if value == "" else value

    @model_validator(mode="after")
    def symptoms_consistent(self):
        if self.symptoms and self.symptom_status == "none":
            raise ValueError("A no-symptoms entry cannot also contain symptoms.")
        if self.symptoms:
            self.symptom_status = "reported"
        elif self.symptom_status == "reported":
            raise ValueError("Describe the symptoms, or choose not recorded / no symptoms.")
        return self


GLASS_ML = 250  # one tap of "+250 ml" on the Today page
MAX_WATER_ML = 5000  # per meal slot


class WaterInput(BaseModel):
    """Millilitres to add to a slot's water (negative takes some away; the total never goes below 0)."""
    model_config = ConfigDict(extra="forbid")
    ml: int = Field(ge=-MAX_WATER_ML, le=MAX_WATER_ML)

    @field_validator("ml")
    @classmethod
    def not_zero(cls, value):
        if value == 0:
            raise ValueError("Add or take away some water.")
        return value


class NoteInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    text: str = Field(max_length=10000)
    expected_version: int = Field(ge=0)



class GarminKey(BaseModel):
    model_config = ConfigDict(extra="forbid")
    api_key: str = Field(min_length=1, max_length=4000)


class GarminHistory(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: date | None = None
    end: date | None = None
    days: int = Field(default=180, ge=1, le=731)


class GarminAccountLogin(BaseModel):
    """Garmin Connect email and password: passed to Garmin's sign-in once, never stored or logged."""
    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=1000, repr=False)


class GarminAccountCode(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(min_length=4, max_length=12)


class GarminSync(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: date | None = None
    end: date | None = None
    days: int = Field(default=1, ge=1, le=92)


class PushKeys(BaseModel):
    p256dh: str = Field(min_length=80, max_length=200, pattern=r"^[A-Za-z0-9_-]+=*$")
    auth: str = Field(min_length=16, max_length=100, pattern=r"^[A-Za-z0-9_-]+=*$")


class PushSubscribe(BaseModel):
    """What the browser's PushSubscription.toJSON() gives, plus a short device label."""
    model_config = ConfigDict(extra="ignore")
    endpoint: str = Field(min_length=12, max_length=2000, pattern=r"^https://[^\s/]+/\S*$")
    keys: PushKeys
    device: str = Field(default="", max_length=120)


class PushEndpoint(BaseModel):
    model_config = ConfigDict(extra="ignore")
    endpoint: str = Field(min_length=12, max_length=2000)


class Race(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=60)
    date: date
    goal: bool = False


class Races(BaseModel):
    model_config = ConfigDict(extra="forbid")
    races: list[Race] = Field(max_length=8)


class PastBuild(BaseModel):
    """Fitness on the way to an earlier race, to draw behind this build: each point is [days before that race, fitness]."""
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    format: Literal["past-build-v1"]
    name: str = Field(min_length=1, max_length=60)
    date: date
    points: list[tuple[Annotated[int, Field(ge=0, le=365)], Annotated[float, Field(ge=0, le=300, allow_inf_nan=False)]]] = Field(min_length=2, max_length=400)

    @field_validator("points")
    @classmethod
    def in_order(cls, value):
        if len({days for days, _ in value}) != len(value):
            raise ValueError("Give each day before the race once.")
        return sorted(value, key=lambda p: -p[0])


class EquipmentInput(BaseModel):
    """One item of equipment. day is when the event last happened; leave it null if it isn't known exactly."""
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    sport: Literal["swim", "bike", "run"]
    name: str = Field(min_length=1, max_length=60)
    event: Literal["bought", "serviced", "replaced"] = "bought"
    day: date | None = None
    km: float | None = Field(default=None, ge=0, le=200_000, allow_inf_nan=False)
    count_workouts: bool = True
    note: str = Field(default="", max_length=500)
    expected_version: int = Field(ge=0)


class PlannedSessionInput(BaseModel):
    """One session of the training plan. To add one, give day, sport and title. To change one, give its id and
    expected_version with only what changes: anything left out is kept."""
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    id: int | None = None
    expected_version: int = Field(default=0, ge=0)
    day: date | None = None
    sport: Literal["swim", "bike", "run", "strength", "race", "rest"] | None = None
    title: str | None = Field(default=None, min_length=1, max_length=100)
    minutes: int | None = Field(default=None, ge=1, le=1440)
    target: str | None = Field(default=None, max_length=80)
    detail: str | None = Field(default=None, max_length=1000)
    test: bool | None = None
    mark: Literal["done", "skipped"] | None = None

    @model_validator(mode="after")
    def enough_to_add(self):
        if self.id is None and not (self.day and self.sport and self.title):
            raise ValueError("A new session needs a day, a sport and a title.")
        if self.id is None and self.expected_version:
            raise ValueError("A new session has expected_version 0. To change one, give its id.")
        return self

    def changes(self):
        """What to store. Null clears minutes and mark; for the rest it means the same as leaving it out."""
        given = self.model_dump(include=self.model_fields_set - {"id", "expected_version"})
        return {k: v for k, v in given.items() if v is not None or k in ("minutes", "mark")}


class PlanFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    format: Literal["training-plan-v1"]
    sessions: list[PlannedSessionInput] = Field(min_length=1, max_length=400)

    @field_validator("sessions")
    @classmethod
    def all_new(cls, value):
        if any(s.id is not None for s in value):
            raise ValueError("Sessions in a plan file have no id.")
        return value
