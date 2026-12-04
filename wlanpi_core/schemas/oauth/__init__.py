"""Schemas for the internal OAuth endpoints the WebUI calls.

Field names here are the WebUI's contract (wlanpi_webui/oauth): it reads
is_dynamic, treats a missing redirectable as true, and turns the decision's
redirect_url into a 303.
"""

from datetime import datetime

from pydantic import BaseModel, ConfigDict


class AuthorizeParams(BaseModel):
    """The raw /oauth/authorize query parameters, posted as JSON.

    Unknown parameters are ignored, so whatever the client sent can be
    forwarded unchanged.
    """

    model_config = ConfigDict(extra="ignore")

    client_id: str | None = None
    redirect_uri: str | None = None
    response_type: str | None = None
    state: str | None = None
    code_challenge: str | None = None
    code_challenge_method: str | None = None
    scope: str | None = None
    resource: str | list[str] | None = None


class ConsentView(BaseModel):
    """What the consent screen shows for a pending request."""

    client_id: str
    client_name: str | None
    is_dynamic: bool
    redirect_uri: str
    scope: str
    resources: list[str]


class PendingAuthorization(ConsentView):
    """A validated authorize request, stored until the user decides."""

    request_id: str


class AuthorizeErrorResponse(BaseModel):
    """An authorize error. redirect_url is present only when redirectable."""

    error: str
    error_description: str
    redirectable: bool
    redirect_url: str | None = None


class DecisionRequest(BaseModel):
    """The signed-in user's consent decision."""

    model_config = ConfigDict(extra="ignore")

    username: str
    approve: bool


class DecisionResponse(BaseModel):
    """Where to send the browser, for approval and denial alike."""

    redirect_url: str


class GrantView(BaseModel):
    """One connected app of a user, for the WebUI's Connected apps page."""

    grant_id: int
    client_id: str
    client_name: str | None
    is_dynamic: bool
    scope: str
    resources: list[str]
    created_at: datetime
    last_used: datetime | None
    revoked: bool


class GrantList(BaseModel):
    """A user's grants, newest first, revoked ones included."""

    grants: list[GrantView]
