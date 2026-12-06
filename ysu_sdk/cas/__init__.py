"""CAS 子包的公开 API。"""

from ysu_sdk.cas.client import CASClient
from ysu_sdk.cas.credential import CASCredential
from ysu_sdk.cas.exceptions import (
    CASError,
    CASNetworkError,
    CASProtocolError,
    IPBlockedError,
    LoginFailedError,
    MFAFailedError,
    MFARequiredError,
    NeedCaptchaError,
    NotAuthenticatedError,
)
from ysu_sdk.cas.types import (
    AuthStatus,
    CaptchaChallenge,
    MFAChallenge,
    MFAMethod,
    ServiceTicket,
    Step1Result,
    WechatMFAContext,
    WechatQRPollResult,
    WechatQRStatus,
)

__all__ = [
    # Client
    "CASClient",
    "CASCredential",
    # Types
    "AuthStatus",
    "CaptchaChallenge",
    "MFAChallenge",
    "MFAMethod",
    "ServiceTicket",
    "Step1Result",
    "WechatMFAContext",
    "WechatQRPollResult",
    "WechatQRStatus",
    # Exceptions
    "CASError",
    "CASProtocolError",
    "IPBlockedError",
    "LoginFailedError",
    "MFAFailedError",
    "MFARequiredError",
    "NeedCaptchaError",
    "NotAuthenticatedError",
    "CASNetworkError",
]
