"""CAS 客户端：登录、MFA、跨 service 出票。"""

from __future__ import annotations

import re
import time
import urllib.parse
import uuid
from typing import Any, Callable

import requests

from ysu_sdk.cas._crypto import encrypt_password
from ysu_sdk.cas._parser import (
    extract_error_message,
    extract_hidden_fields,
    is_ip_frozen,
    is_reauth_page,
)
from ysu_sdk.cas.constants import (
    AUTH_INDEX_URL,
    AUTH_LOGIN_URL,
    AUTH_LOGOUT_URL,
    BFP_INFO_URL,
    CER_BASE_URL,
    CHECK_CAPTCHA_URL,
    COMBINED_LOGIN_URL,
    DEFAULT_LOGIN_SERVICE,
    GET_CAPTCHA_URL,
    MFA_FINGERPRINT_COOKIE,
    MFA_METHOD_TO_AUTH_CODE_TYPE,
    MFA_METHOD_TO_CODE,
    REAUTH_SEND_CODE_URL,
    REAUTH_SUBMIT_URL,
    REAUTH_TYPE_URL,
    WECHAT_CALLBACK_URL,
    WECHAT_POLL_BASE,
)
from ysu_sdk.cas.credential import CASCredential
from ysu_sdk.cas.exceptions import (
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
)


_TICKET_RE = re.compile(r"ticket=(ST-[^&\s]+)")
_LOGIN_PAGE_CACHE_TTL_SECONDS = 60.0
_DESKTOP_UA = "Mozilla/5.0 (X11; Linux x86_64) ysu-sdk"


def _is_reauth_location(url: str) -> bool:
    return "reAuthCheck" in url or "isMultifactor" in url


def _is_unauthenticated_location(url: str) -> bool:
    parsed = urllib.parse.urlparse(urllib.parse.urljoin(AUTH_LOGIN_URL, url))
    return "/authserver/login" in parsed.path or _is_reauth_location(url)


class CASClient:
    """燕山大学统一身份认证（CAS）网关客户端。

    所有需要登录态的方法都依赖 ``self.session`` 中持有的 ``CASTGC``
    cookie。通过 :meth:`authorize` 可以把这份凭据用到任意 service URL
    上，从而拿到该业务系统的 per-service cookie。
    """

    def __init__(
        self,
        credential: CASCredential | None = None,
        *,
        session: requests.Session | None = None,
        timeout: float = 30,
    ) -> None:
        self.session = session or requests.Session()
        self.timeout = timeout
        self._login_page_cache: tuple[str, str, float] | None = None
        if credential is not None:
            credential.apply(self.session)

    # ──────────────────────────────────────────────────────────────────── #
    # 状态与设备指纹
    # ──────────────────────────────────────────────────────────────────── #

    def inspect_auth_status(self) -> AuthStatus:
        """细粒度检查当前 session 的认证状态，区分未登录与卡在 MFA 页面。

        Raises:
            CASNetworkError: 网关不可达（连接被拒、超时、被 WAF 重置等）。
            IPBlockedError: 当前 IP 被网关冻结。
            CASProtocolError: 网关返回非预期状态码或缺少跳转目标。
        """
        try:
            resp = self.session.get(
                AUTH_INDEX_URL,
                allow_redirects=False,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise CASNetworkError(f"CAS gateway unreachable: {exc}") from exc

        if resp.status_code in (301, 302, 303, 307, 308):
            location = resp.headers.get("Location", "")
            if not location:
                raise CASProtocolError("CAS status redirect is missing its destination")
            if _is_reauth_location(location):
                return AuthStatus(authenticated=False, needs_mfa=True)
            if _is_unauthenticated_location(location):
                return AuthStatus(authenticated=False, needs_mfa=False)
            return AuthStatus(authenticated=True, needs_mfa=False)

        if resp.status_code == 200:
            text = resp.text
            if is_ip_frozen(text):
                raise IPBlockedError("IP 被认证网关冻结，请稍后再试或联系管理员")
            if _is_reauth_location(resp.url):
                return AuthStatus(authenticated=False, needs_mfa=True)
            if _is_unauthenticated_location(resp.url):
                return AuthStatus(authenticated=False, needs_mfa=False)
            if is_reauth_page(text):
                return AuthStatus(authenticated=False, needs_mfa=True)
            return AuthStatus(authenticated=True, needs_mfa=False)

        if resp.status_code in (401, 403):
            return AuthStatus(authenticated=False, needs_mfa=False)

        raise CASProtocolError(f"CAS status request returned HTTP {resp.status_code}")

    def is_authenticated(self) -> bool:
        """判断当前 session 是否仍持有有效 TGC。"""
        return self.inspect_auth_status().authenticated

    def ensure_mfa_fingerprint(self, fingerprint: str | None = None) -> str | None:
        """在无有效 ``CASTGC`` 时向网关登记浏览器设备指纹以信任当前会话。

        注意：``/authserver/bfp/info`` 响应会下发 ``CASTGC=; Max-Age=0``，因此
        仅当当前 session 尚未持有 ``CASTGC`` 且缺失指纹 Cookie 时才会请求该端点。
        """
        for cookie in self.session.cookies:
            if cookie.name == MFA_FINGERPRINT_COOKIE and cookie.value:
                return cookie.value

        for cookie in self.session.cookies:
            if cookie.name == "CASTGC" and cookie.value:
                return None

        bfp = fingerprint or uuid.uuid4().hex
        try:
            self.session.get(
                BFP_INFO_URL,
                params={"bfp": bfp, "_": int(time.time() * 1000)},
                allow_redirects=False,
                timeout=min(self.timeout, 10),
            )
        except requests.RequestException:
            return None

        for cookie in self.session.cookies:
            if cookie.name == MFA_FINGERPRINT_COOKIE and cookie.value:
                return cookie.value
        return None

    def prepare_login(self, *, force_refresh: bool = False) -> None:
        """预热登录流程：登记 MFA 设备指纹并缓存登录页 HTML。"""
        self.ensure_mfa_fingerprint()
        self._get_login_page(force_refresh=force_refresh)

    def logout(self) -> None:
        """向 CAS 网关发起登出并清理本地 ``CASTGC`` 等登录态 Cookie。"""
        tgc = ""
        for cookie in self.session.cookies:
            if cookie.name == "CASTGC" and cookie.value:
                tgc = cookie.value
                break
        if tgc:
            try:
                self.session.get(
                    AUTH_LOGOUT_URL,
                    allow_redirects=True,
                    timeout=self.timeout,
                )
            except requests.RequestException:
                pass
        self._login_page_cache = None
        for cookie in list(self.session.cookies):
            if cookie.name == "CASTGC":
                self.session.cookies.clear(
                    domain=cookie.domain, path=cookie.path, name=cookie.name
                )

    def credential(self) -> CASCredential:
        """从当前 session 提取一份新鲜的 :class:`CASCredential`。"""
        return CASCredential.from_session(self.session)

    # ──────────────────────────────────────────────────────────────────── #
    # 一次性登录（交互式 / 阻塞式）
    # ──────────────────────────────────────────────────────────────────── #

    def login(
        self,
        username: str,
        password: str,
        *,
        captcha_solver: Callable[[CaptchaChallenge], str] | None = None,
        mfa_handler: Callable[[MFAChallenge], str] | None = None,
        mfa_method: MFAMethod = "cpdaily",
    ) -> CASCredential:
        """完成一次完整登录。两个回调都是同步的，会阻塞到调用方返回字符串为止。

        Raises:
            NeedCaptchaError: 需要图形验证码但未提供 ``captcha_solver``。
            MFARequiredError: 需要 MFA 但未提供 ``mfa_handler``。
            LoginFailedError: 用户名/密码错误。
            IPBlockedError: 当前 IP 被冻结。
            MFAFailedError: MFA 验证码错误或过期。
        """
        captcha_str = ""
        captcha = self.fetch_captcha(username)
        if captcha is not None:
            if captcha_solver is None:
                raise NeedCaptchaError("server requires a captcha but no solver was provided")
            captcha_str = captcha_solver(captcha)

        step1 = self.login_step1(username, password, captcha=captcha_str)

        if step1.authenticated:
            return self.credential()

        if step1.needs_mfa:
            if mfa_handler is None:
                raise MFARequiredError("server requires MFA but no handler was provided")
            challenge = self.request_mfa_code(username, method=mfa_method)
            code = mfa_handler(challenge)
            if not code or not code.strip():
                raise MFAFailedError("empty MFA code")
            return self.submit_mfa_code(challenge, code.strip())

        raise CASProtocolError("login_step1 returned an ambiguous result")

    # ──────────────────────────────────────────────────────────────────── #
    # 编程式分步入口
    # ──────────────────────────────────────────────────────────────────── #

    def fetch_captcha(self, username: str) -> CaptchaChallenge | None:
        """如果服务端要求验证码则抓取图片，否则返回 ``None``。"""
        try:
            resp = self.session.get(
                CHECK_CAPTCHA_URL,
                params={"username": username},
                timeout=min(self.timeout, 10),
            )
            data = resp.json()
        except (requests.RequestException, ValueError):
            return None

        if not data.get("isNeed", False):
            return None

        img_resp = self.session.get(
            GET_CAPTCHA_URL,
            params={"_": int(time.time() * 1000)},
            timeout=min(self.timeout, 10),
        )
        img_resp.raise_for_status()
        return CaptchaChallenge(image_png=img_resp.content)

    def login_step1(
        self,
        username: str,
        password: str,
        *,
        captcha: str | None = None,
    ) -> Step1Result:
        """提交第一重凭据，返回结构化结果。

        Raises:
            NeedCaptchaError: 服务端拒绝缺失/错误的验证码。
            IPBlockedError: 当前 IP 被冻结。
            LoginFailedError: 用户名 / 密码错误。
            CASProtocolError: 登录页结构与预期不符。
        """
        html, final_url = self._get_login_page()
        if "/authserver/login" not in final_url:
            if _is_reauth_location(final_url) or is_reauth_page(html):
                return Step1Result(authenticated=False, needs_mfa=True, username=username)
            verified = self.inspect_auth_status()
            if verified.authenticated:
                self._login_page_cache = None
                return Step1Result(authenticated=True, needs_mfa=False, username=username)
            if verified.needs_mfa:
                return Step1Result(authenticated=False, needs_mfa=True, username=username)
            raise LoginFailedError("CAS session is not authenticated")

        fields = extract_hidden_fields(html, cllt="userNameLogin")
        execution = fields.get("execution")
        salt = fields.get("pwdEncryptSalt")
        if not execution:
            raise CASProtocolError("login page missing 'execution' field")
        if not salt:
            raise CASProtocolError("login page missing 'pwdEncryptSalt' field")

        encrypted = encrypt_password(password, salt)
        data = {
            "username": username,
            "password": encrypted,
            "captcha": captcha or "",
            "_eventId": "submit",
            "cllt": "userNameLogin",
            "dllt": "generalLogin",
            "lt": "",
            "execution": execution,
            "rememberMe": "true",
        }
        encoded_service = urllib.parse.quote(DEFAULT_LOGIN_SERVICE, safe="")
        login_url = (
            f"{AUTH_LOGIN_URL}?service={encoded_service}"
            f"&_={int(time.time() * 1000)}"
        )
        resp = self.session.post(
            login_url,
            data=data,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": CER_BASE_URL,
                "Referer": f"{AUTH_LOGIN_URL}?service={encoded_service}",
            },
            allow_redirects=False,
            timeout=self.timeout,
        )
        result = self._classify_step1_response(resp, username)
        if result.authenticated:
            verified = self.inspect_auth_status()
            if not verified.authenticated:
                if verified.needs_mfa:
                    return Step1Result(
                        authenticated=False, needs_mfa=True, username=username
                    )
                raise LoginFailedError("CAS session verification failed after login")
            self._login_page_cache = None
        return result

    def request_mfa_code(
        self,
        username: str,
        method: MFAMethod = "cpdaily",
    ) -> MFAChallenge:
        """切换 MFA 类型并请求一次性验证码。"""
        type_code = MFA_METHOD_TO_CODE[method]
        encoded_service = urllib.parse.quote(DEFAULT_LOGIN_SERVICE, safe="")
        referer = (
            f"{CER_BASE_URL}/authserver/reAuthCheck/reAuthLoginView.do"
            f"?isMultifactor=true&service={encoded_service}"
        )

        # 1. 切换 reAuthType
        self.session.post(
            REAUTH_TYPE_URL,
            data={
                "isMultifactor": "true",
                "reAuthType": type_code,
                "service": DEFAULT_LOGIN_SERVICE,
            },
            headers={
                "Referer": referer,
                "X-Requested-With": "XMLHttpRequest",
            },
            timeout=min(self.timeout, 15),
        )

        # 2. 请求验证码
        auth_code_type = MFA_METHOD_TO_AUTH_CODE_TYPE[method]
        resp = self.session.post(
            REAUTH_SEND_CODE_URL,
            data={
                "userName": username,
                "authCodeTypeName": auth_code_type,
            },
            headers={
                "Referer": referer,
                "X-Requested-With": "XMLHttpRequest",
            },
            timeout=min(self.timeout, 15),
        )
        try:
            result: dict[str, Any] = resp.json()
        except ValueError as exc:
            raise CASProtocolError(
                f"reauth send-code returned non-JSON: {resp.text[:200]!r}"
            ) from exc

        res = result.get("res", "")
        msg = result.get("returnMessage", "")

        if res in ("success", "cpdaily_success", "wechat_success", "other_success"):
            return MFAChallenge(
                method=method,
                method_code=type_code,
                mobile_hint=str(result.get("mobile", "")),
                username=username,
                raw=result,
            )
        if res == "code_time_fail":
            raise MFAFailedError(f"send too frequent: {msg}")
        raise CASProtocolError(f"unexpected reauth send-code response: res={res!r} msg={msg!r}")

    def submit_mfa_code(
        self,
        challenge: MFAChallenge,
        code: str,
    ) -> CASCredential:
        """提交 MFA 验证码。成功返回最新凭据，失败抛 :class:`MFAFailedError`。"""
        encoded_service = urllib.parse.quote(DEFAULT_LOGIN_SERVICE, safe="")
        referer = (
            f"{CER_BASE_URL}/authserver/reAuthCheck/reAuthLoginView.do"
            f"?isMultifactor=true&service={encoded_service}"
        )
        data = {
            "service": DEFAULT_LOGIN_SERVICE,
            "reAuthType": challenge.method_code,
            "isMultifactor": "true",
            "skipTmpReAuth": "true",
            "dynamicCode": code,
            "password": "",
            "uuid": "",
            "answer1": "",
            "answer2": "",
            "otpCode": "",
        }
        resp = self.session.post(
            REAUTH_SUBMIT_URL,
            data=data,
            allow_redirects=False,
            timeout=self.timeout,
            headers={
                "Referer": referer,
                "X-Requested-With": "XMLHttpRequest",
            },
        )

        # 3xx：跟随重定向，最终是否落到非登录页决定成败
        if resp.status_code in (301, 302, 303, 307, 308):
            location = resp.headers.get("Location", "")
            try:
                follow = self.session.get(
                    location, timeout=self.timeout, allow_redirects=True
                )
                if "/authserver/login" not in follow.url:
                    return self.credential()
            except requests.RequestException:
                # 跟随失败但 Location 已能证明 ST 已派发
                if "ticket=" in location and "/authserver/login" not in location:
                    return self.credential()

        # 200：先看 JSON 错误码，再看显式 HTML 错误标记
        if resp.status_code == 200:
            try:
                result = resp.json()
                code_field = result.get("code") or result.get("res")
                if code_field in ("reAuth_failed", "reAuth_unauthorized"):
                    raise MFAFailedError(f"server rejected MFA code: {result}")
            except ValueError:
                pass

            text = resp.text
            if any(
                marker in text
                for marker in ("reauth_error_submit", "reAuth_failed", "reAuth_unauthorized")
            ):
                if "reAuth_success" not in text and "loginSuccess" not in text:
                    raise MFAFailedError("MFA page reported failure")

        # 兜底：再触发一次 CAS 登录看看是否已经认证
        if self.is_authenticated():
            self._login_page_cache = None
            return self.credential()

        raise MFAFailedError("MFA submission did not produce a valid session")

    # ──────────────────────────────────────────────────────────────────── #
    # 微信扫码 MFA
    # ──────────────────────────────────────────────────────────────────── #

    def initiate_wechat_mfa(self) -> WechatMFAContext:
        """初始化微信扫码 MFA，返回二维码 UUID、OAuth state 与扫码图片 URL。"""
        referer = f"{CER_BASE_URL}/authserver/reAuthCheck/reAuthLoginView.do?isMultifactor=true"
        success = urllib.parse.quote(DEFAULT_LOGIN_SERVICE, safe="")
        url = (
            f"{COMBINED_LOGIN_URL}?type=weixin&reAuth=2"
            f"&success={success}&skipTmpReAuth=true"
        )
        resp = self.session.get(
            url,
            headers={"User-Agent": _DESKTOP_UA, "Referer": referer},
            allow_redirects=False,
            timeout=self.timeout,
        )

        wx_oauth_url = ""
        if resp.status_code in (301, 302, 303, 307, 308):
            location = resp.headers.get("Location", "")
            if not location:
                raise CASProtocolError(
                    "combinedLogin.do returned redirect without Location header"
                )
            wx_oauth_url = location
        elif resp.status_code == 200:
            if "open.weixin.qq.com" in resp.url:
                wx_oauth_url = resp.url
            else:
                meta_match = re.search(
                    r'content="0;\s*url=([^"]+)"', resp.text, re.IGNORECASE
                )
                if meta_match:
                    wx_oauth_url = meta_match.group(1)
                else:
                    raise CASProtocolError(
                        "combinedLogin.do returned status 200 without WeChat redirect"
                    )
        else:
            raise CASProtocolError(
                f"unexpected status {resp.status_code} from combinedLogin.do"
            )

        parsed = urllib.parse.urlparse(wx_oauth_url)
        state = urllib.parse.parse_qs(parsed.query).get("state", [None])[0]
        if not state:
            raise CASProtocolError("WeChat OAuth URL missing state parameter")

        wx_resp = self.session.get(
            wx_oauth_url,
            headers={"User-Agent": _DESKTOP_UA, "Accept": "text/html"},
            allow_redirects=True,
            timeout=min(self.timeout, 10),
        )
        qr_match = re.search(r"/connect/qrcode/([a-zA-Z0-9]+)", wx_resp.text)
        if not qr_match:
            raise CASProtocolError(
                "could not extract WeChat QR UUID from OAuth page"
            )
        qr_uuid = qr_match.group(1)
        return WechatMFAContext(
            uuid=qr_uuid,
            state=state,
            qr_image_url=f"https://open.weixin.qq.com/connect/qrcode/{qr_uuid}",
            oauth_url=wx_oauth_url,
        )

    def poll_wechat_qr(
        self,
        qr_uuid: str,
        *,
        last_errcode: int | None = None,
    ) -> WechatQRPollResult:
        """轮询微信扫码状态。"""
        params: dict[str, Any] = {"uuid": qr_uuid}
        if last_errcode is not None:
            params["last"] = last_errcode
        resp = self.session.get(
            WECHAT_POLL_BASE,
            params=params,
            headers={
                "Referer": "https://open.weixin.qq.com/",
                "User-Agent": _DESKTOP_UA,
            },
            allow_redirects=True,
            timeout=min(self.timeout, 30),
        )
        errcode_match = re.search(r"window\.wx_errcode=(\d+)", resp.text)
        code_match = re.search(r"window\.wx_code='([^']*)'", resp.text)
        errcode = int(errcode_match.group(1)) if errcode_match else None
        code = code_match.group(1) if code_match else ""

        if errcode == 405 and code:
            return WechatQRPollResult(status="confirmed", code=code, errcode=errcode)
        if errcode == 404:
            return WechatQRPollResult(status="scanned", errcode=errcode)
        if errcode in (408, 403):
            return WechatQRPollResult(status="waiting", errcode=errcode)
        return WechatQRPollResult(status="expired", errcode=errcode)

    def complete_wechat_mfa(self, code: str, state: str) -> CASCredential:
        """使用微信扫码确认返回的 ``code`` 与 ``state`` 完成 CAS 登录。"""
        callback_url = (
            f"{WECHAT_CALLBACK_URL}?code={urllib.parse.quote(code, safe='')}"
            f"&state={urllib.parse.quote(state, safe='')}"
        )
        resp = self.session.get(
            callback_url,
            headers={"Referer": "https://open.weixin.qq.com/"},
            allow_redirects=False,
            timeout=self.timeout,
        )
        if resp.status_code == 200:
            resp = self.session.get(
                AUTH_LOGIN_URL,
                headers={"Referer": callback_url},
                allow_redirects=False,
                timeout=self.timeout,
            )

        for _ in range(10):
            if resp.status_code not in (301, 302, 303, 307, 308):
                break
            location = resp.headers.get("Location", "")
            if not location:
                break
            next_url = urllib.parse.urljoin(resp.url, location)
            if "ticket=" in next_url and "/authserver/login" not in next_url:
                resp = self.session.get(
                    next_url, allow_redirects=True, timeout=self.timeout
                )
                break
            resp = self.session.get(
                next_url, allow_redirects=False, timeout=self.timeout
            )

        if self.is_authenticated():
            self._login_page_cache = None
            return self.credential()

        raise CASProtocolError("WeChat MFA completed but session not established")

    # ──────────────────────────────────────────────────────────────────── #
    # 跨 service 出票
    # ──────────────────────────────────────────────────────────────────── #

    def authorize(
        self,
        service_url: str,
        *,
        session: requests.Session | None = None,
    ) -> requests.Session:
        """凭已有的 TGC 给 ``service_url`` 出票，并把 ST 落到目标 session 上。

        - ``session=None``：新建一个 :class:`requests.Session`（推荐 —— 隔离不同
          业务的 cookie）；
        - ``session=existing``：把 ST / per-service cookie 落到给定 session 上。

        ``authorize()`` 返回前会把目标 session 上回流的 CAS 域 cookie（如服务端
        轮换的 ``happyVoyage``）同步回 ``self.session``，让 :class:`CASClient`
        内部凭据始终是最新的。

        Raises:
            NotAuthenticatedError: 缺少 TGC 或服务端把请求踢回了登录页。
            CASProtocolError: 重定向链与预期不符。
        """
        target = session if session is not None else requests.Session()

        # 把 cer 域上的 cookie 同步过去 —— 否则目标 session 没 TGC 拿不到 ST
        CASCredential.from_session(self.session).apply(target)

        encoded = urllib.parse.quote(service_url, safe="")
        url = f"{AUTH_LOGIN_URL}?service={encoded}"
        try:
            resp = target.get(url, allow_redirects=True, timeout=self.timeout)
        except requests.RequestException as exc:
            raise CASProtocolError(f"authorize redirect chain failed: {exc}") from exc

        # 落地页要么就是 service_url 本身，要么至少不能是 CAS 登录页/MFA 页/IP 冻结页
        final_parsed = urllib.parse.urlparse(resp.url)
        cas_origin = urllib.parse.urlparse(AUTH_LOGIN_URL).netloc
        service_origin = urllib.parse.urlparse(service_url).netloc
        on_cas = final_parsed.netloc == cas_origin
        if on_cas and is_ip_frozen(resp.text):
            raise IPBlockedError("IP 被认证网关冻结，请稍后再试或联系管理员")
        if (
            _is_unauthenticated_location(resp.url)
            or (on_cas and service_origin != cas_origin)
            or (on_cas and is_reauth_page(resp.text))
        ):
            raise NotAuthenticatedError(
                "CAS bounced back to login or MFA page; TGC missing or expired"
            )

        # 把目标 session 上的 cer cookie（含轮换后的 happyVoyage）回流到 self.session
        CASCredential.from_session(target).apply(self.session)

        return target

    def acquire_service_ticket(self, service_url: str) -> ServiceTicket:
        """为 ``service_url`` 获取一次性 Service Ticket（支持同域多跳及异常页检测）。"""
        parsed_service = urllib.parse.urlparse(service_url)
        if parsed_service.scheme not in ("http", "https") or not parsed_service.netloc:
            raise CASProtocolError(f"invalid CAS service URL: {service_url!r}")

        cas_origin = urllib.parse.urlparse(AUTH_LOGIN_URL).netloc
        ticket_session = requests.Session()
        CASCredential.from_session(self.session).apply(ticket_session)

        current_url = (
            f"{AUTH_LOGIN_URL}?service={urllib.parse.quote(service_url, safe='')}"
        )
        max_same_origin_redirects = 3

        for hop in range(max_same_origin_redirects + 1):
            try:
                resp = ticket_session.get(
                    current_url, allow_redirects=False, timeout=self.timeout
                )
            except requests.RequestException as exc:
                raise CASProtocolError(f"CAS ticket request failed: {exc}") from exc

            if resp.status_code in (301, 302, 303, 307, 308):
                location = resp.headers.get("Location", "")
                if not location:
                    raise CASProtocolError("CAS ticket redirect missing Location header")
                resolved = urllib.parse.urljoin(current_url, location)
                if _is_unauthenticated_location(resolved) or _is_reauth_location(
                    resolved
                ):
                    raise NotAuthenticatedError(
                        "CAS requires login or secondary authentication"
                    )
                m = _TICKET_RE.search(resolved)
                if m:
                    CASCredential.from_session(ticket_session).apply(self.session)
                    return ServiceTicket(ticket=m.group(1), redirect_url=resolved)
                if (
                    urllib.parse.urlparse(resolved).netloc == cas_origin
                    and hop < max_same_origin_redirects
                ):
                    current_url = resolved
                    continue
                raise CASProtocolError("CAS redirect did not include a service ticket")

            if resp.status_code in (401, 403):
                raise NotAuthenticatedError(
                    "CAS requires login or secondary authentication"
                )
            if resp.status_code >= 400:
                raise CASProtocolError(
                    f"CAS ticket request returned HTTP {resp.status_code}"
                )
            if 200 <= resp.status_code < 300:
                if is_ip_frozen(resp.text):
                    raise IPBlockedError("IP 被认证网关冻结，请稍后再试或联系管理员")
                if is_reauth_page(resp.text) or _is_unauthenticated_location(
                    resp.url or current_url
                ):
                    raise NotAuthenticatedError(
                        "CAS requires login or secondary authentication"
                    )
            raise CASProtocolError("CAS did not issue a service ticket")

        raise CASProtocolError("CAS ticket acquisition exceeded redirect limit")

    def get_service_ticket(self, service_url: str) -> str:
        """更底层：为 ``service_url`` 获取 ST 字符串。

        一般用户不需要直接调这个；用 :meth:`authorize` 即可。
        """
        return self.acquire_service_ticket(service_url).ticket

    # ──────────────────────────────────────────────────────────────────── #
    # 内部辅助
    # ──────────────────────────────────────────────────────────────────── #

    def _get_login_page(self, *, force_refresh: bool = False) -> tuple[str, str]:
        """拉取 CAS 登录页 HTML 与最终 URL（带短期缓存及失效 TGC 清理）。"""
        if not force_refresh and self._login_page_cache is not None:
            cached_html, cached_url, cached_ts = self._login_page_cache
            if time.monotonic() - cached_ts < _LOGIN_PAGE_CACHE_TTL_SECONDS:
                return cached_html, cached_url

        self.ensure_mfa_fingerprint()
        url = f"{AUTH_LOGIN_URL}?service={urllib.parse.quote(DEFAULT_LOGIN_SERVICE, safe='')}"
        resp = self.session.get(url, allow_redirects=True, timeout=self.timeout)
        if "/authserver/login" in resp.url:
            has_tgc = any(c.name == "CASTGC" for c in self.session.cookies)
            if has_tgc:
                for c in list(self.session.cookies):
                    if c.name == "CASTGC":
                        self.session.cookies.clear(
                            domain=c.domain, path=c.path, name=c.name
                        )
                resp = self.session.get(url, allow_redirects=True, timeout=self.timeout)

        resp.raise_for_status()
        self._login_page_cache = (resp.text, resp.url, time.monotonic())
        return resp.text, resp.url

    def _classify_step1_response(
        self,
        resp: requests.Response,
        username: str,
    ) -> Step1Result:
        """把第一重提交的响应翻译成 :class:`Step1Result`。"""
        if resp.status_code in (301, 302, 303, 307, 308):
            location = resp.headers.get("Location", "")

            if "reAuthCheck" in location or "isMultifactor" in location:
                # MFA 入口；跟随一次让 session 落地到 reauth 页面
                self.session.get(location, timeout=self.timeout)
                return Step1Result(authenticated=False, needs_mfa=True, username=username)

            if DEFAULT_LOGIN_SERVICE in location or "ticket=" in location:
                # 直接拿到 ST，跟随一次完成 service 端落地
                self.session.get(location, timeout=self.timeout)
                return Step1Result(authenticated=True, needs_mfa=False, username=username)

            # 其他重定向：跟随后再判断
            try:
                follow = self.session.get(location, timeout=self.timeout)
            except requests.RequestException as exc:
                raise CASProtocolError(f"failed to follow redirect: {exc}") from exc

            if DEFAULT_LOGIN_SERVICE in follow.url or "ticket=" in follow.url:
                return Step1Result(authenticated=True, needs_mfa=False, username=username)
            if is_reauth_page(follow.text):
                return Step1Result(authenticated=False, needs_mfa=True, username=username)

            raise CASProtocolError(
                f"unrecognized redirect chain after first-factor: {follow.url}"
            )

        if resp.status_code == 200:
            text = resp.text
            if is_ip_frozen(text):
                raise IPBlockedError("IP 被认证网关冻结，请稍后再试或联系管理员")
            if is_reauth_page(text):
                return Step1Result(authenticated=False, needs_mfa=True, username=username)
            error = extract_error_message(text)
            if error:
                # 服务端常用同一个 element 提示 "需要验证码" 与 "用户名密码错"，
                # 关键词区分一下
                if "验证码" in error or "captcha" in error.lower():
                    raise NeedCaptchaError(error)
                raise LoginFailedError(error)
            raise LoginFailedError("first-factor authentication failed (no error message extracted)")

        raise CASProtocolError(f"unexpected status code from CAS: {resp.status_code}")
