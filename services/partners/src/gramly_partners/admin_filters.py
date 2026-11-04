from datetime import date, datetime, time, timedelta
from typing import Annotated, Literal

from fastapi import HTTPException, Query
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import String, cast, or_

from .services import MOSCOW


class RecordFilters(BaseModel):
    page: int = Field(default=1, ge=1, le=100000)
    bot_id: int | None = Field(default=None, ge=1)
    q: str = Field(default="", max_length=128)
    status: str = Field(default="all", max_length=32)
    date_from: date | None = None
    date_to: date | None = None
    mode: Literal["test", "live"] | None = None

    @model_validator(mode="after")
    def valid_period(self):
        if self.date_from and self.date_to and self.date_to < self.date_from:
            raise ValueError("Дата окончания раньше начала")
        if ((self.date_from and self.date_from.year < 2)
                or (self.date_to and self.date_to.year >= 9999)):
            raise ValueError("Недопустимый период")
        return self

    def conditions(self, *search_columns, created_at=None, state=None):
        conditions = []
        query = self.q.strip().lstrip("@")
        if query:
            conditions.append(or_(*(cast(column, String).icontains(query, autoescape=True)
                                    for column in search_columns)))
        if self.status not in ("", "all"):
            if state is None:
                raise HTTPException(422, "Фильтр статуса недоступен")
            conditions.append(state == self.status)
        if self.date_from or self.date_to:
            if created_at is None:
                raise HTTPException(422, "Фильтр дат недоступен")
            if self.date_from:
                conditions.append(created_at >= datetime.combine(self.date_from, time.min, MOSCOW))
            if self.date_to:
                conditions.append(created_at < datetime.combine(self.date_to + timedelta(days=1), time.min, MOSCOW))
        return conditions


RecordFiltersDep = Annotated[RecordFilters, Query()]
