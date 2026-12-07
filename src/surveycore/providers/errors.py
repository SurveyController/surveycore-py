from __future__ import annotations

from datetime import datetime


class SurveyProviderStatusError(RuntimeError):
    pass


class SurveyPausedError(SurveyProviderStatusError):
    pass


class SurveyStoppedError(SurveyProviderStatusError):
    pass


class SurveyEnterpriseUnavailableError(SurveyProviderStatusError):
    pass


class SurveyNotOpenError(SurveyProviderStatusError):
    def __init__(self, *args: object, opens_at: datetime | None = None) -> None:
        super().__init__(*args)
        self.opens_at = opens_at


class SubmissionVerificationRequiredError(RuntimeError):
    pass


class SubmitProxyUnavailableError(RuntimeError):
    pass


class SurveyProviderUnavailableAtRuntimeError(SurveyProviderStatusError):
    pass


__all__ = [
    "SubmissionVerificationRequiredError",
    "SubmitProxyUnavailableError",
    "SurveyEnterpriseUnavailableError",
    "SurveyNotOpenError",
    "SurveyPausedError",
    "SurveyProviderStatusError",
    "SurveyProviderUnavailableAtRuntimeError",
    "SurveyStoppedError",
]
