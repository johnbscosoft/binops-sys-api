from pydantic import BaseModel, Field


class SingleSmsPayload(BaseModel):
    phone_number: str = Field(min_length=10, max_length=16, pattern=r"^\+?\d{10,15}$")
    message: str = Field(min_length=1, max_length=480)


class BulkSmsPayload(BaseModel):
    phone_numbers: list[str] = Field(min_length=1, max_length=1000)
    message: str = Field(min_length=1, max_length=480)
