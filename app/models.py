"""Data models: the incoming webhook payload and the structured lead insights."""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


# ---------- Incoming webhook ----------

class FileMetadata(BaseModel):
    model_config = ConfigDict(extra="allow")
    file_size_bytes: int | None = None
    duration_seconds: float | None = None
    encoding_format: str | None = None
    created_at: str | None = None


class DownloadInfo(BaseModel):
    model_config = ConfigDict(extra="allow")
    url: str | None = None
    link_expires_in_seconds: int | None = None
    method: str | None = None


class CallWebhookPayload(BaseModel):
    """Payload Wati sends when a call ends. Unknown fields are kept, not rejected."""
    model_config = ConfigDict(extra="allow")
    call_id: str
    recording_status: str | None = None
    file_metadata: FileMetadata | None = None
    download: DownloadInfo | None = None


# ---------- Structured output from OpenAI ----------

LeadTemperature = Literal["cold", "warm", "hot"]

# Score band for each temperature (cold ≈ 2, warm ≈ 5, hot ≈ 9-10)
SCORE_BANDS: dict[str, tuple[int, int]] = {
    "cold": (1, 3),
    "warm": (4, 7),
    "hot": (8, 10),
}


class LeadInsights(BaseModel):
    """What we want out of every call. Nullable fields are null when not stated in the call."""

    customer_name: str | None = Field(description="Caller's name as best understood, else null")
    email: str | None = Field(
        description="Caller's email, normalised to a valid-looking address (lowercase, no spaces). Null if never given."
    )
    email_confidence: Literal["high", "medium", "low", "not_provided"] = Field(
        description="How sure we are the email is correct. Use low when it was garbled or spelled inconsistently."
    )
    phone_number: str | None = Field(
        description="Caller's phone number in international format if stated or present in call metadata, else null"
    )
    country: str | None = Field(description="Country the caller lives in, else null")
    sentiment: Literal["positive", "neutral", "negative"]
    sentiment_reason: str = Field(description="One sentence explaining the sentiment")
    query_category: str = Field(
        description="Short label for what the call was about, e.g. 'Course enquiry', 'Fees', 'Application status', 'Complaint'"
    )
    query_summary: str = Field(description="1-2 sentences on what the caller wanted")
    programs_of_interest: list[str] = Field(description="Courses/programs the caller showed interest in")
    questions_asked: list[str] = Field(description="The caller's main questions, paraphrased")
    interest_signals: list[str] = Field(
        description="Concrete buying signals, e.g. 'asked about fees', 'agreed to apply', 'gave email'"
    )
    concerns_or_objections: list[str] = Field(description="Hesitations, objections or blockers raised")
    lead_temperature: LeadTemperature
    lead_score: int = Field(description="1-10. cold: 1-3 (typically 2), warm: 4-7 (typically 5), hot: 8-10 (9 or 10)")
    score_reasoning: str = Field(description="Why this temperature and score, citing the call")
    recommended_next_action: str = Field(description="What the admissions team should do next")
