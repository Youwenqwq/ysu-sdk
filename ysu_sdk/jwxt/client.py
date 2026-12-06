"""教务系统客户端：信息查询业务封装。

基于 EMAP 平台 API 封装，所有查询方法均返回结构化数据类型。
"""

from __future__ import annotations

import datetime
import functools
import json
import re
import threading
import time
from typing import Any, Callable, TypeVar

import requests

from ysu_sdk._datetime import to_iso_date, to_iso_datetime
from ysu_sdk.cas.client import CASClient
from ysu_sdk.jwxt.constants import (
    APP_IDS,
    API_PATHS,
    JWXT_APP_BASE,
    JWXT_BASE_URL,
    KCBCX_INDEX_URL,
)
from ysu_sdk.jwxt.exceptions import JWXTBusinessError, JWXTProtocolError, NotLoggedInError
from ysu_sdk.jwxt.session import JWXTSession
from ysu_sdk.jwxt.types import (
    AcademicCompletion,
    AcademicCompletionGroup,
    AcademicWarning,
    ClassInfo,
    ClassPeriod,
    ClassroomInfo,
    CodeItem,
    Course,
    CourseAdjustment,
    CurrentWeek,
    EvaluationAnswer,
    EvaluationDetail,
    EvaluationTask,
    EvaluationType,
    Exam,
    GPAStats,
    Grade,
    GradeDistribution,
    GradeRanking,
    GradeStatistics,
    MakeupExamBatch,
    MakeupExamCourse,
    MajorInfo,
    OverallAdjustment,
    Question,
    QuestionOption,
    StudentInfo,
    TermCalendar,
    TrainingPlan,
    UnscheduledCourse,
)


def _build_api_url(path: str) -> str:
    """拼接完整 API URL。以 ``/`` 开头的路径视为站内绝对路径（如代码表）。"""
    if path.startswith("/"):
        return f"{JWXT_BASE_URL}{path}"
    return f"{JWXT_APP_BASE}/{path}"


def _emap_post(
    session: requests.Session,
    url: str,
    data: dict[str, str] | None = None,
    *,
    timeout: float = 30,
    referer: str | None = None,
    cookies: dict[str, str] | None = None,
) -> dict[str, Any]:
    """发送 EMAP 风格的 POST 请求并解析响应。

    Args:
        session: 已携带 cookie 的 requests.Session。
        url: 目标 API URL。
        data: 请求表单数据。
        timeout: 请求超时秒数。

    Returns:
        响应 JSON 中的 ``datas`` 字典。

    Raises:
        NotLoggedInError: 响应被重定向到登录页或返回未登录标记。
        JWXTBusinessError: 响应结构正确但业务 code 非 0（业务规则拒绝）。
        JWXTProtocolError: 响应格式异常（非 JSON、envelope 残缺等）。
    """
    if data is None:
        data = {}

    headers = {
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "X-Requested-With": "XMLHttpRequest",
        "Accept": "application/json, text/javascript, */*; q=0.01",
    }
    if referer is not None:
        # 代码表等部分端点校验 Referer（缺失时返回 code=404 信封）
        headers["Referer"] = referer

    resp = session.post(
        url,
        data=data,
        headers=headers,
        cookies=cookies,
        timeout=timeout,
    )
    resp.raise_for_status()

    # EMAP 有时在session过期时返回登录页HTML而非JSON
    content_type = resp.headers.get("Content-Type", "")
    if "text/html" in content_type and "authserver/login" in resp.text:
        raise NotLoggedInError("session expired, redirected to CAS login page")

    try:
        result: dict[str, Any] = resp.json()
    except (ValueError, TypeError) as exc:
        raise JWXTProtocolError(f"non-JSON response from {url}: {resp.text[:200]!r}") from exc

    code = result.get("code")
    if code != "0" and code != 0:
        raise JWXTBusinessError(code, result.get("msg"), url)

    return result.get("datas", {})


def _extract_rows(datas: dict[str, Any], key: str) -> list[dict[str, Any]]:
    """从 EMAP 响应 datas 中提取 rows 数组。"""
    node = datas.get(key, {})
    if isinstance(node, dict):
        return node.get("rows", [])
    if isinstance(node, list):
        return node
    return []


_TRUTHY_TOKENS: frozenset[str] = frozenset({"1", "是", "true", "True"})


def _to_bool(val: Any) -> bool:
    """把 EMAP 常见的真/假表示（``"1"`` / ``"是"`` / ``"true"`` 等）转成 bool。

    ``None``、空串、其它任何字符串都视为 ``False``。
    """
    return str(val) in _TRUTHY_TOKENS


# —— 日期/时间格式归一（共享实现见 ysu_sdk._datetime） ——

_to_iso_date = to_iso_date
_to_iso_datetime = to_iso_datetime


_EXAM_TIME_RANGE_RE = re.compile(r"(\d{1,2}:\d{2})\s*[-–~]\s*(\d{1,2}:\d{2})")


def _exam_time_range(val: Any) -> tuple[str, str]:
    """从 ``"2026-06-29 13:30-15:05(星期一)"`` 这类考试时间段描述中
    提取 ``(开始, 结束)`` 的 ``HH:MM`` 对；匹配失败返回 ``("", "")``。"""
    m = _EXAM_TIME_RANGE_RE.search(str(val or ""))
    return (m.group(1), m.group(2)) if m else ("", "")


# 实验/未排课接口共享的 KBLB 取值映射。
_COURSE_CATEGORY_TO_KBLB: dict[str, str] = {
    "all": "0",
    "theory": "1",
    "experiment": "2",
}

# jxbcjtjcx / jxbcjfbcx / jxbxspmcx 的 TJLX 到对外 ``scope`` 的映射。
_TJLX_TO_SCOPE: dict[str, str] = {"01": "class", "02": "course"}


def _build_grade_stats_request(
    *,
    term: str,
    class_id: str | None,
    course_code: str | None,
) -> dict[str, str]:
    """为 ``jxbcjtjcx`` / ``jxbcjfbcx`` / ``jxbxspmcx`` 构造请求体。

    ``class_id`` 与 ``course_code`` 必须仅提供其一：
    - 仅 ``class_id`` → ``TJLX=01`` 教学班统计；
    - 仅 ``course_code`` → ``TJLX=02`` 课程总体统计，并把 ``JXBID`` 置为 ``"*"``。
    """
    if (class_id is None) == (course_code is None):
        raise ValueError("class_id 与 course_code 须仅提供其一")
    if class_id is not None:
        return {"JXBID": class_id, "XNXQDM": term, "TJLX": "01"}
    return {"JXBID": "*", "KCH": str(course_code), "XNXQDM": term, "TJLX": "02"}


_F = TypeVar("_F", bound=Callable[..., Any])


def _with_lazy_reauth(fn: _F) -> _F:
    """业务方法装饰器：默认信任现有 JWXT 会话，过期时回 CAS 拿一次新 ST。

    流程：

    1. 进入前 ``_ensure_authorized()``：session 上已有 jwxt 域 cookie 就跳过；
       没有则走一次 ``cas.authorize``（cold start 路径）。
    2. 执行业务方法。
    3. 若抛 :class:`NotLoggedInError`（HTTP 401/403 或被重定向到 CAS 登录页），
       调用 ``_reauthorize()`` 清掉过期 jwxt cookies 并重新 ``authorize``，
       然后**整段重试**业务方法一次。

    重试时业务方法体内自带的 ``_ensure_weu(app_id)`` 会被再次执行，自然恢复
    ``_WEU``，无需装饰器关心当前 app id。重试只做一次：再失败就直接抛出。
    """

    @functools.wraps(fn)
    def wrapper(self: "JWXTClient", *args: Any, **kwargs: Any) -> Any:
        self._ensure_authorized()
        try:
            return fn(self, *args, **kwargs)
        except NotLoggedInError:
            self._reauthorize()
            return fn(self, *args, **kwargs)

    return wrapper  # type: ignore[return-value]


class JWXTClient:
    """燕山大学教务系统信息查询客户端。

    依赖 :class:`CASClient` 完成 CAS 认证并持有教务系统 cookie。
    所有查询方法均在 ``self.session`` 上发送请求。

    用法示例::

        cas = CASClient()
        cas.login("username", "password")

        jwxt = JWXTClient(cas)
        grades = jwxt.query_grades()
        schedule = jwxt.query_schedule()
    """

    def __init__(
        self,
        cas_client: CASClient,
        *,
        session: requests.Session | None = None,
        jwxt_session: JWXTSession | None = None,
        timeout: float = 30,
    ) -> None:
        self.cas = cas_client
        self.timeout = timeout
        self.session = session if session is not None else requests.Session()
        self._weu_store: dict[str, str] = {}
        self._weu_lock = threading.Lock()
        self._weu_local = threading.local()
        if jwxt_session is not None:
            jwxt_session.apply(self.session)
        # 不在此处 ensure_authorized：改为业务方法装饰器在首次调用时按需执行，
        # 避免无意义的 CAS 调用（特别是 ysu-api 等 stateless 调用方）。

    # ──────────────────────────────────────────────────────────────────── #
    # 内部辅助
    # ──────────────────────────────────────────────────────────────────── #

    def _ensure_authorized(self) -> None:
        """确保 session 已携带教务系统 cookie。

        若 ``self.session`` 上已有 ``jwxt.ysu.edu.cn`` 的 cookie 则跳过，
        否则通过 ``CASClient.authorize`` 拿 ST 落盘。
        """
        for c in self.session.cookies:
            if c.domain and "jwxt.ysu.edu.cn" in c.domain:
                return

        service = f"{JWXT_BASE_URL}/jwapp/sys/emaphome/portal/index.do"
        self.cas.authorize(service, session=self.session)
        with self._weu_lock:
            self._weu_store.clear()

    def _reauthorize(self) -> None:
        """显式作废当前 JWXT 会话，重新走 CAS 拿 ST。

        被 :func:`_with_lazy_reauth` 装饰器在捕获 :class:`NotLoggedInError`
        后调用：先清掉 ``jwxt.ysu.edu.cn`` 域上所有可能过期的 cookie，再让
        ``cas.authorize`` 给我们重发一组新 ``JSESSIONID`` / ``_WEU``。

        ``RequestsCookieJar.clear(domain=...)`` 在域不存在时会抛 ``KeyError``，
        这对我们没有意义——目标就是"清空该域"，不存在就当作已清完。
        """
        for domain in ("jwxt.ysu.edu.cn", ".jwxt.ysu.edu.cn"):
            try:
                self.session.cookies.clear(domain=domain)
            except KeyError:
                pass
        service = f"{JWXT_BASE_URL}/jwapp/sys/emaphome/portal/index.do"
        self.cas.authorize(service, session=self.session)
        with self._weu_lock:
            self._weu_store.clear()

    def session_snapshot(self) -> JWXTSession:
        """从当前 session 提取一份新鲜的 :class:`JWXTSession`。

        供外部调用方（如 ysu-api 的响应阶段中间件）把可能旋转过的 jwxt cookie
        持久化或回传给客户端。
        """
        return JWXTSession.from_session(self.session)

    def _ensure_weu(self, app_id: str) -> None:
        """按 ``app_id`` 隔离获取并缓存 ``_WEU`` 权限 token，支持并发调用不同应用。"""
        self._weu_local.app_id = app_id
        with self._weu_lock:
            if app_id in self._weu_store:
                return

        url = f"{JWXT_BASE_URL}/jwapp/sys/emaphome/appShow.do"
        with self._weu_lock:
            if app_id in self._weu_store:
                return

            temp_session = requests.Session()
            for cookie in self.session.cookies:
                if cookie.name != "_WEU":
                    temp_session.cookies.set_cookie(cookie)

            try:
                temp_session.get(
                    url,
                    params={"id": app_id},
                    headers={
                        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    },
                    timeout=self.timeout,
                    allow_redirects=False,
                )
            except requests.RequestException:
                return

            weu_val = next(
                (c.value for c in temp_session.cookies if c.name == "_WEU" and c.value),
                None,
            )
            if weu_val:
                self._weu_store[app_id] = weu_val

    def _post(
        self,
        path: str,
        data: dict[str, str] | None = None,
        *,
        referer: str | None = None,
    ) -> dict[str, Any]:
        """``_emap_post`` 的快捷封装，自动拼接 URL、附加隔离的 ``_WEU`` 并处理异常。"""
        url = _build_api_url(path)
        app_id = getattr(self._weu_local, "app_id", None)
        weu_val = self._weu_store.get(app_id) if app_id else None
        req_cookies = {"_WEU": weu_val} if weu_val else None
        try:
            return _emap_post(
                self.session,
                url,
                data,
                timeout=self.timeout,
                referer=referer,
                cookies=req_cookies,
            )
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code in (401, 403):
                raise NotLoggedInError(f"HTTP {exc.response.status_code} from {url}") from exc
            raise JWXTProtocolError(f"HTTP error from {url}: {exc}") from exc
        except requests.RequestException as exc:
            raise JWXTProtocolError(f"request failed for {url}: {exc}") from exc

    def _get_current_term(self, app_id: str, path_key: str) -> str:
        """查询当前学年学期代码（如 ``2025-2026-2``）。"""
        self._ensure_weu(app_id)
        datas = self._post(API_PATHS[path_key])
        rows = _extract_rows(datas, path_key.rsplit("_", 1)[-1])
        if not rows:
            raise JWXTProtocolError("current term query returned empty result")
        term = str(rows[0].get("DM") or "")
        if not term:
            raise JWXTProtocolError("current term query returned empty DM")
        return term

    # ──────────────────────────────────────────────────────────────────── #
    # 成绩查询
    # ──────────────────────────────────────────────────────────────────── #

    @_with_lazy_reauth
    def query_grades(
        self,
        *,
        term: str | None = None,
        course_name: str | None = None,
        page_size: int = 100,
        page_number: int = 1,
    ) -> list[Grade]:
        """查询学生成绩。

        Args:
            term: 学年学期，如 ``"2025-2026-1"``；为 ``None`` 则查询全部。
            course_name: 按课程名模糊匹配；为 ``None`` 则不筛选。
            page_size: 每页条数，默认 100（一般一次取完）。
            page_number: 页码，从 1 开始。

        Returns:
            成绩列表，按学期降序排列。
        """
        self._ensure_weu(APP_IDS["cjcx"])

        query: list[dict[str, Any]] = []
        if term:
            query.append({
                "name": "XNXQDM",
                "value": term,
                "linkOpt": "and",
                "builder": "m_value_equal",
            })
        if course_name:
            query.append({
                "name": "XSKCM",
                "value": course_name,
                "linkOpt": "and",
                "builder": "include",
            })

        # 前端默认携带的固定过滤条件：有效成绩、不显示最高成绩
        query.extend([
            {
                "name": "SFYX",
                "caption": "是否有效",
                "linkOpt": "AND",
                "builderList": "cbl_m_List",
                "builder": "m_value_equal",
                "value": "1",
                "value_display": "是",
            },
            {
                "name": "SHOWMAXCJ",
                "caption": "显示最高成绩",
                "linkOpt": "AND",
                "builderList": "cbl_String",
                "builder": "equal",
                "value": 0,
                "value_display": "否",
            },
            {
                "name": "BY1",
                "caption": "备用1",
                "linkOpt": "AND",
                "builderList": "cbl_m_List",
                "builder": "equal",
                "value": "1",
            },
        ])

        data = {
            "querySetting": json.dumps(query, ensure_ascii=False),
            "pageSize": str(page_size),
            "pageNumber": str(page_number),
            "*order": "-XNXQDM,-KCH,-KXH",
        }
        datas = self._post(API_PATHS["cjcx"], data)
        rows = _extract_rows(datas, "xscjcx")
        return [_parse_grade(r) for r in rows]

    @_with_lazy_reauth
    def query_gpa_stats(
        self,
        *,
        student_id: str | None = None,
    ) -> GPAStats:
        """查询学分绩点统计。

        Args:
            student_id: 学号；为 ``None`` 则自动查询当前登录学生信息。

        Returns:
            :class:`GPAStats`
        """
        if student_id is None:
            student_id = self.query_student_info().student_id

        self._ensure_weu(APP_IDS["cjcx"])

        # 服务端要求把同一个学号塞 6 个等价字段
        data = {f"XH{i}": student_id for i in range(1, 7)}
        datas = self._post(API_PATHS["cjcx_gpa"], data)
        rows = _extract_rows(datas, "cxzxfaxfjd")
        if not rows:
            raise JWXTProtocolError("query_gpa_stats returned empty result")
        return _parse_gpa_stats(rows[0])

    @_with_lazy_reauth
    def query_grade_statistics(
        self,
        *,
        term: str | None = None,
        class_id: str | None = None,
        course_code: str | None = None,
    ) -> GradeStatistics:
        """查询成绩统计（最高分 / 最低分 / 平均分）。

        ``class_id`` 与 ``course_code`` 必须仅提供其一：

        - 仅提供 ``class_id``：按教学班统计（``TJLX=01``），范围限定为
          该教学班；
        - 仅提供 ``course_code``：按课程总体统计（``TJLX=02``），聚合该
          课程在指定学期的所有教学班，返回结果中 ``class_id`` 为 ``"*"``。

        Args:
            term: 学年学期，如 ``"2025-2026-2"``；为 ``None`` 则查询当前学期。
            class_id: 教学班ID（``JXBID``），可从 :meth:`query_grades`
                返回的 ``Grade.class_id`` 取得。
            course_code: 课程号（``KCH``）。

        Returns:
            :class:`GradeStatistics`

        Raises:
            ValueError: ``class_id`` 与 ``course_code`` 同时提供或同时为空。
            JWXTProtocolError: 服务端返回空结果。
        """
        self._ensure_weu(APP_IDS["cjcx"])

        if term is None:
            term = self._get_current_term(
                APP_IDS["studentWdksapApp"], "wdksap_dqxnxq"
            )
        payload = _build_grade_stats_request(
            term=term, class_id=class_id, course_code=course_code
        )
        datas = self._post(API_PATHS["jxbcjtjcx"], payload)
        rows = _extract_rows(datas, "jxbcjtjcx")
        if not rows:
            raise JWXTProtocolError("query_grade_statistics returned empty result")
        return _parse_grade_statistics(rows[0])

    @_with_lazy_reauth
    def query_grade_distribution(
        self,
        *,
        term: str | None = None,
        class_id: str | None = None,
        course_code: str | None = None,
    ) -> list[GradeDistribution]:
        """查询成绩分布（按等级分桶的人数）。

        ``class_id`` 与 ``course_code`` 必须仅提供其一：

        - 仅提供 ``class_id``：按教学班统计（``TJLX=01``）；
        - 仅提供 ``course_code``：按课程总体统计（``TJLX=02``），结果中
          ``class_id`` 为 ``"*"``。

        Args:
            term: 学年学期；为 ``None`` 则查询当前学期。
            class_id: 教学班ID（``JXBID``）。
            course_code: 课程号（``KCH``）。

        Returns:
            按等级代码升序排列的分布列表（``"01"`` 优秀 → ``"05"`` 不及格）。

        Raises:
            ValueError: ``class_id`` 与 ``course_code`` 同时提供或同时为空。
        """
        self._ensure_weu(APP_IDS["cjcx"])

        if term is None:
            term = self._get_current_term(
                APP_IDS["studentWdksapApp"], "wdksap_dqxnxq"
            )
        payload = _build_grade_stats_request(
            term=term, class_id=class_id, course_code=course_code
        )
        payload["*order"] = "+DJDM"
        datas = self._post(API_PATHS["jxbcjfbcx"], payload)
        rows = _extract_rows(datas, "jxbcjfbcx")
        return [_parse_grade_distribution(r) for r in rows]

    @_with_lazy_reauth
    def query_grade_ranking(
        self,
        *,
        term: str | None = None,
        student_id: str | None = None,
        class_id: str | None = None,
        course_code: str | None = None,
    ) -> GradeRanking:
        """查询学生成绩排名。

        ``class_id`` 与 ``course_code`` 必须仅提供其一：

        - 仅提供 ``class_id``：教学班内排名（``TJLX=01``）；
        - 仅提供 ``course_code``：课程总体排名（``TJLX=02``），聚合该课程
          所有教学班，返回结果中 ``class_id`` 为 ``"*"``。

        Args:
            term: 学年学期；为 ``None`` 则查询当前学期。
            student_id: 学号；为 ``None`` 则自动查询当前登录学生信息。
            class_id: 教学班ID（``JXBID``）。
            course_code: 课程号（``KCH``）。

        Returns:
            :class:`GradeRanking`

        Raises:
            ValueError: ``class_id`` 与 ``course_code`` 同时提供或同时为空。
            JWXTProtocolError: 服务端返回空结果。
        """
        if student_id is None:
            student_id = self.query_student_info().student_id

        self._ensure_weu(APP_IDS["cjcx"])

        if term is None:
            term = self._get_current_term(
                APP_IDS["studentWdksapApp"], "wdksap_dqxnxq"
            )
        payload = _build_grade_stats_request(
            term=term, class_id=class_id, course_code=course_code
        )
        payload["XH"] = student_id
        datas = self._post(API_PATHS["jxbxspmcx"], payload)
        rows = _extract_rows(datas, "jxbxspmcx")
        if not rows:
            raise JWXTProtocolError("query_grade_ranking returned empty result")
        return _parse_grade_ranking(rows[0])

    # ──────────────────────────────────────────────────────────────────── #
    # 课表查询
    # ──────────────────────────────────────────────────────────────────── #

    @_with_lazy_reauth
    def query_schedule(
        self,
        *,
        term: str | None = None,
    ) -> list[Course]:
        """查询学生整学期课表。

        Args:
            term: 学年学期，如 ``"2025-2026-1"``；为 ``None`` 则查询当前学期。

        Returns:
            课程列表。
        """
        self._ensure_weu(APP_IDS["wdkb"])

        if term is None:
            term = self._get_current_term(APP_IDS["studentWdksapApp"], "wdksap_dqxnxq")

        datas = self._post(API_PATHS["wdkb"], {"XNXQDM": term})
        rows = _extract_rows(datas, "cxxszhxqkb")
        return [_parse_course(r) for r in rows]

    @_with_lazy_reauth
    def query_schedule_experimental(
        self,
        *,
        term: str | None = None,
        student_id: str | None = None,
        course_category: str = "all",
    ) -> list[Course]:
        """查询学生课表（实验选课结果）。

        该接口比 ``query_schedule`` 返回更完整的课表信息，
        包含理论课与实验课。差异字段（如 ``YPSJDD``、``SYXZMC`` 等）
        可通过每条记录的 ``raw`` 字典获取。

        Args:
            term: 学年学期；为 ``None`` 则查询当前学期。
            student_id: 学号；为 ``None`` 则自动查询当前登录学生信息。
            course_category: 课表类别，``"all"`` 全部、``"theory"`` 理论、
                ``"experiment"`` 实验。

        Returns:
            课程列表。
        """
        return self._query_courses_by_kblb(
            path_key="wdkb_sy",
            row_key="cxxskb",
            term=term,
            student_id=student_id,
            course_category=course_category,
        )

    @_with_lazy_reauth
    def query_unscheduled_courses(
        self,
        *,
        term: str | None = None,
        student_id: str | None = None,
        course_category: str = "all",
    ) -> list[Course]:
        """查询学生理论/实验未排课列表。

        返回尚未安排具体时间地点的课程。

        Args:
            term: 学年学期；为 ``None`` 则查询当前学期。
            student_id: 学号；为 ``None`` 则自动查询当前登录学生信息。
            course_category: 课表类别，``"all"`` 全部、``"theory"`` 理论、
                ``"experiment"`` 实验。

        Returns:
            未排课课程列表。
        """
        return self._query_courses_by_kblb(
            path_key="wdkb_sy_unscheduled",
            row_key="cxxsllsywpk",
            term=term,
            student_id=student_id,
            course_category=course_category,
        )

    @_with_lazy_reauth
    def query_unscheduled_theory_courses(
        self,
        *,
        term: str | None = None,
        week: int | None = None,
    ) -> list[UnscheduledCourse]:
        """查询学生未排课程（理论课表口径，对应 ``xswpkc``）。

        与 :meth:`query_unscheduled_courses` 的区别：后者走实验课应用的
        「理论实验未排课」接口，本方法走理论课表应用的「上课时间暂未确定的
        课程」接口，返回含合班行政班列表的更详细信息。

        Args:
            term: 学年学期；为 ``None`` 则查询当前学期。
            week: 教学周次（``SKZC``）；为 ``None`` 则不按周过滤。

        Returns:
            未排课程列表。
        """
        if term is None:
            term = self._get_current_term(APP_IDS["studentWdksapApp"], "wdksap_dqxnxq")
        self._ensure_weu(APP_IDS["wdkb"])

        form = {"XNXQDM": term}
        if week is not None:
            form["SKZC"] = str(week)
        datas = self._post(API_PATHS["wdkb_wpkc"], form)
        rows = _extract_rows(datas, "xswpkc")
        return [_parse_unscheduled_course(r) for r in rows]

    @_with_lazy_reauth
    def query_adjusted_courses(
        self,
        *,
        term: str | None = None,
        week: int | None = None,
    ) -> list[CourseAdjustment]:
        """查询学生调课课程记录（对应 ``xsdkkc``）。

        Args:
            term: 学年学期；为 ``None`` 则查询当前学期。
            week: 教学周次（``SKZC``）；为 ``None`` 则不按周过滤。

        Returns:
            调课记录列表（含调整前后的时间与地点）。
        """
        if term is None:
            term = self._get_current_term(APP_IDS["studentWdksapApp"], "wdksap_dqxnxq")
        self._ensure_weu(APP_IDS["wdkb"])

        form = {"XNXQDM": term, "*order": "-SQSJ"}
        if week is not None:
            form["SKZC"] = str(week)
        datas = self._post(API_PATHS["wdkb_dkkc"], form)
        rows = _extract_rows(datas, "xsdkkc")
        return [_parse_course_adjustment(r) for r in rows]

    @_with_lazy_reauth
    def query_overall_adjustments(
        self,
        *,
        term: str | None = None,
        page_size: int = 100,
        page_number: int = 1,
    ) -> list[OverallAdjustment]:
        """查询整体调课记录（对应 ``cxztdkjl``，全校/批次性调课）。

        Args:
            term: 学年学期；为 ``None`` 则查询当前学期。
            page_size: 每页条数。
            page_number: 页码（从 1 开始）。

        Returns:
            整体调课记录列表。
        """
        if term is None:
            term = self._get_current_term(APP_IDS["studentWdksapApp"], "wdksap_dqxnxq")
        self._ensure_weu(APP_IDS["wdkb"])

        datas = self._post(API_PATHS["ztdkjl"], {
            "XNXQDM": term,
            "pageSize": str(page_size),
            "pageNumber": str(page_number),
        })
        rows = _extract_rows(datas, "cxztdkjl")
        return [_parse_overall_adjustment(r) for r in rows]

    def _query_courses_by_kblb(
        self,
        *,
        path_key: str,
        row_key: str,
        term: str | None,
        student_id: str | None,
        course_category: str,
    ) -> list[Course]:
        """实验选课/未排课接口的共用实现。

        二者共享 ``XNXQDM/XH/KBLB`` 的请求体与 ``wdkb_sy`` 的 ``_WEU``，仅 API
        路径与 ``_extract_rows`` 的 key 不同。
        """
        if term is None:
            term = self._get_current_term(
                APP_IDS["studentWdksapApp"], "wdksap_dqxnxq"
            )
        if student_id is None:
            student_id = self.query_student_info().student_id

        self._ensure_weu(APP_IDS["wdkb_sy"])

        kblb = _COURSE_CATEGORY_TO_KBLB.get(course_category, "0")
        datas = self._post(API_PATHS[path_key], {
            "XNXQDM": term,
            "XH": student_id,
            "KBLB": kblb,
        })
        rows = _extract_rows(datas, row_key)
        return [_parse_course(r) for r in rows]

    @_with_lazy_reauth
    def query_class_periods(self) -> list[ClassPeriod]:
        """查询课表节次配置（每节课的起止时间）。

        返回教务系统全局的节次时刻表，与 :class:`Course` 的
        ``start_section``/``end_section`` 配套使用，可把节次序号映射到具体
        上下课时间。该接口不区分学期，是系统级元数据。

        Returns:
            节次列表（服务端默认按节次序号升序返回）。
        """
        self._ensure_weu(APP_IDS["wdkb"])
        datas = self._post(API_PATHS["jc"])
        rows = _extract_rows(datas, "jc")
        return [_parse_class_period(r) for r in rows]

    @_with_lazy_reauth
    def query_term_calendar(
        self,
        *,
        term: str | None = None,
    ) -> TermCalendar:
        """查询学期校历配置（学期起始日期、总周次、教学周次等）。

        Args:
            term: 学年学期，如 ``"2025-2026-2"``；为 ``None`` 则使用当前学期。

        Returns:
            :class:`TermCalendar`，描述该学期的周次结构。
        """
        self._ensure_weu(APP_IDS["wdkb"])

        if term is None:
            term = self._get_current_term(APP_IDS["studentWdksapApp"], "wdksap_dqxnxq")
        xn, xq = term.rsplit("-", 1)

        datas = self._post(API_PATHS["cxxljc"], {"XN": xn, "XQ": xq})
        rows = _extract_rows(datas, "cxxljc")
        if not rows:
            raise JWXTProtocolError("query_term_calendar returned empty result")
        return _parse_term_calendar(rows[0])

    @_with_lazy_reauth
    def query_current_week(
        self,
        *,
        term: str | None = None,
        date: str | None = None,
    ) -> CurrentWeek:
        """查询指定日期所属的教学周次与星期。

        Args:
            term: 学年学期，如 ``"2025-2026-2"``；为 ``None`` 则使用当前学期。
            date: 日期字符串（``YYYY-MM-DD``）；为 ``None`` 则使用今天。

        Returns:
            :class:`CurrentWeek`，含周次（``week``）与星期几（``weekday``）。
        """
        self._ensure_weu(APP_IDS["wdkb"])

        if term is None:
            term = self._get_current_term(APP_IDS["studentWdksapApp"], "wdksap_dqxnxq")
        if date is None:
            date = datetime.date.today().isoformat()
        xn, xq = term.rsplit("-", 1)

        datas = self._post(API_PATHS["dqzc"], {"XN": xn, "XQ": xq, "RQ": date})
        rows = _extract_rows(datas, "dqzc")
        if not rows:
            raise JWXTProtocolError("query_current_week returned empty result")
        return _parse_current_week(rows[0])

    @_with_lazy_reauth
    def query_courses_on_date(
        self,
        date: str | None = None,
        *,
        term: str | None = None,
    ) -> list[Course]:
        """查询指定日期当天有课的课程列表。

        组合 :meth:`query_current_week`（日期 → 教学周次/星期）与
        :meth:`query_schedule`（整学期课表），按 ``SKZC`` 周次位图与星期
        过滤。课程的起止时间可用 :meth:`query_class_periods` 联查。

        Args:
            date: 日期字符串（``YYYY-MM-DD``）；为 ``None`` 则使用今天。
            term: 学年学期；为 ``None`` 则使用当前学期。

        Returns:
            当天有课的课程列表。
        """
        cw = self.query_current_week(term=term, date=date)
        courses = self.query_schedule(term=term)
        return [
            c
            for c in courses
            if c.week_day == cw.weekday and _week_active(c.weeks_bitmap, cw.week)
        ]

    # ──────────────────────────────────────────────────────────────────── #
    # 补考办理
    # ──────────────────────────────────────────────────────────────────── #

    def _get_makeup_term(self) -> str:
        """查询补考报名的学年学期（系统参数 ``BKBMXNXQ``，与当前学期可能不同）。"""
        self._ensure_weu(APP_IDS["bkbl"])
        datas = self._post(API_PATHS["bkxtcs"], {"CSDM": "KW", "ZCSDM": "BKBMXNXQ"})
        rows = _extract_rows(datas, "cxxtcs")
        if not rows:
            raise JWXTProtocolError("makeup term query returned empty result")
        term = str(rows[0].get("CSZA") or "")
        if not term:
            raise JWXTProtocolError("makeup term query returned empty CSZA")
        return term

    @_with_lazy_reauth
    def query_makeup_exam_batches(
        self,
        *,
        term: str | None = None,
    ) -> list[MakeupExamBatch]:
        """查询补考考试批次（对应 ``cxbkkspc``）。

        Args:
            term: 学年学期；为 ``None`` 则使用系统参数配置的补考报名学期。

        Returns:
            批次列表（含报名起止时间与可报名/已报名课程数）。
        """
        if term is None:
            term = self._get_makeup_term()
        self._ensure_weu(APP_IDS["bkbl"])
        datas = self._post(API_PATHS["bkkspc"], {"XNXQDM": term})
        rows = _extract_rows(datas, "cxbkkspc")
        return [_parse_makeup_batch(r) for r in rows]

    @_with_lazy_reauth
    def query_makeup_exam_courses(
        self,
        *,
        term: str | None = None,
        batch_id: str | None = None,
        registered: bool = False,
        page_size: int = 100,
    ) -> list[MakeupExamCourse]:
        """查询补考报名明细（对应 ``cxbkbmmx``）。

        默认列出**可报名**课程（``SFKBM=1`` 且未报名）；``registered=True``
        时列出已报名课程。

        Args:
            term: 学年学期；为 ``None`` 则使用系统参数配置的补考报名学期。
            batch_id: 批次代码（``KSDM``）；为 ``None`` 则取当前批次的第一个。
            registered: ``True`` 查已报名，``False`` 查可报名。
            page_size: 每页条数。

        Returns:
            课程列表（含报名状态与报名起止时间）。
        """
        if term is None:
            term = self._get_makeup_term()
        if batch_id is None:
            batches = self.query_makeup_exam_batches(term=term)
            batch_id = batches[0].batch_id if batches else ""
        self._ensure_weu(APP_IDS["bkbl"])

        query: list[dict[str, str]] = [
            {"name": "XNXQDM", "value": term, "builder": "equal", "linkOpt": "and"},
        ]
        if batch_id:
            query.append({"name": "KSDM", "value": batch_id, "builder": "equal", "linkOpt": "and"})
        if registered:
            query.append({"name": "KSBMZTDM", "value": "02", "builder": "m_value_equal", "linkOpt": "and"})
        else:
            query.append({"name": "SFKBM", "value": "1", "builder": "equal", "linkOpt": "and"})
            query.append({"name": "KSBMZTDM", "value": "02", "builder": "notEqual", "linkOpt": "and"})

        datas = self._post(API_PATHS["bkbmmx"], {
            "querySetting": json.dumps(query, ensure_ascii=False),
            "pageSize": str(page_size),
            "pageNumber": "1",
        })
        rows = _extract_rows(datas, "cxbkbmmx")
        return [_parse_makeup_course(r) for r in rows]

    @_with_lazy_reauth
    def signup_makeup_exam(
        self,
        *,
        task_id: str,
        batch_id: str,
        student_id: str | None = None,
    ) -> None:
        """报名补考（对应 ``xgksrwxs``，写操作）。

        ``task_id`` 与 ``batch_id`` 取自 :meth:`query_makeup_exam_courses`
        返回的 :class:`MakeupExamCourse` 同名字段。

        Args:
            task_id: 考试任务 ID（``KSRWID``）。
            batch_id: 批次代码（``KSDM``）。
            student_id: 学号；为 ``None`` 则自动查询当前登录学生信息。

        Raises:
            JWXTBusinessError: 服务端业务拒绝（如不在报名时间范围内）。注意本接口
                外层信封恒为 ``code=0``，真实结果在 ``datas.xgksrwxs.extParams``：
                ``code == "1"`` 为成功，其余为拒绝（``msg`` 含原因）。
            JWXTProtocolError: 响应格式异常。
        """
        if student_id is None:
            student_id = self.query_student_info().student_id
        self._ensure_weu(APP_IDS["bkbl"])

        param = json.dumps(
            [{"XH": student_id, "KSRWID": task_id, "KSBMZTDM": "02", "KSDM": batch_id}],
            ensure_ascii=False,
        )
        url = _build_api_url(API_PATHS["xgksrwxs"])
        datas = self._post(API_PATHS["xgksrwxs"], {"param": param})

        node = datas.get("xgksrwxs")
        if not isinstance(node, dict) or not isinstance(node.get("extParams"), dict):
            raise JWXTProtocolError(f"missing xgksrwxs.extParams in response from {url}")
        ext = node["extParams"]
        if str(ext.get("code")) != "1":
            raise JWXTBusinessError(ext.get("code"), ext.get("msg"), url)

    # ──────────────────────────────────────────────────────────────────── #
    # 全校课表（kcbcx）
    # ──────────────────────────────────────────────────────────────────── #

    @_with_lazy_reauth
    def query_grade_years(self) -> list[CodeItem]:
        """查询年级代码表（全校课表筛选的字典数据）。"""
        self._ensure_weu(APP_IDS["kcbcx"])
        datas = self._post(API_PATHS["code_nj"], referer=KCBCX_INDEX_URL)
        return [_parse_code_item(r) for r in _extract_rows(datas, "code")]

    @_with_lazy_reauth
    def query_departments(self) -> list[CodeItem]:
        """查询院系代码表。"""
        self._ensure_weu(APP_IDS["kcbcx"])
        datas = self._post(API_PATHS["code_yxdm"], referer=KCBCX_INDEX_URL)
        return [_parse_code_item(r) for r in _extract_rows(datas, "code")]

    @_with_lazy_reauth
    def query_majors(self, department: str | None = None) -> list[MajorInfo]:
        """查询专业代码表。

        专业代码表为全量列表（服务端不过滤），院系级联在客户端完成。

        Args:
            department: 院系代码（``YXDM``）；为 ``None`` 则返回全部专业。
        """
        self._ensure_weu(APP_IDS["kcbcx"])
        datas = self._post(API_PATHS["code_zydm"], referer=KCBCX_INDEX_URL)
        majors = [_parse_major(r) for r in _extract_rows(datas, "code")]
        if department is not None:
            majors = [m for m in majors if m.department == str(department)]
        return majors

    @_with_lazy_reauth
    def query_class_list(
        self,
        *,
        term: str | None = None,
        grade: str | None = None,
        department: str | None = None,
        major: str | None = None,
        scheduled: bool | None = None,
        page_size: int = 1000,
    ) -> list[ClassInfo]:
        """查询全校班级列表（对应 ``bjcx``）。

        Args:
            term: 学年学期；为 ``None`` 则查询当前学期。
            grade: 年级代码（``NJ``，如 ``"2025"``），见 :meth:`query_grade_years`。
            department: 院系代码（``YXDM``），见 :meth:`query_departments`。
            major: 专业代码（``ZYDM``），见 :meth:`query_majors`。
            scheduled: 是否已排课；为 ``None`` 则不过滤。
            page_size: 每页条数（默认 1000，覆盖全校约 900 个班级）。

        Returns:
            班级列表（含年级/院系/专业代码，可用于 :meth:`query_class_schedule`）。
        """
        if term is None:
            term = self._get_current_term(APP_IDS["studentWdksapApp"], "wdksap_dqxnxq")
        self._ensure_weu(APP_IDS["kcbcx"])

        form = {
            "XNXQDM": term,
            "SFSY": "1",
            "*order": "-NJ,+YXPX,+ZYPX,+PX",
            "pageSize": str(page_size),
            "pageNumber": "1",
        }
        if grade is not None:
            form["NJ"] = str(grade)
        if department is not None:
            form["YXDM"] = str(department)
        if major is not None:
            form["ZYDM"] = str(major)
        if scheduled is not None:
            form["SFYPK"] = "1" if scheduled else "0"
        datas = self._post(API_PATHS["bjcx"], form, referer=KCBCX_INDEX_URL)
        return [_parse_class_info(r) for r in _extract_rows(datas, "bjcx")]

    def _query_bjkb(
        self,
        *,
        path_key: str,
        row_key: str,
        id_param: str,
        id_value: str,
        term: str | None,
        week: int | None,
        parser: Callable[[dict[str, Any]], Any],
    ) -> list[Any]:
        """班级/教室课表系列接口的共用实现。

        覆盖 ``querybjkb`` / ``querybjkbtk`` / ``querybjkbwpk`` / ``queryjaskb``
        / ``queryjaskbtk``：均为 ``requestParamStr`` 风格，请求体
        ``XNXQDM/<id_param>(/SKZC)``。
        """
        if term is None:
            term = self._get_current_term(APP_IDS["studentWdksapApp"], "wdksap_dqxnxq")
        self._ensure_weu(APP_IDS["kcbcx"])

        payload: dict[str, Any] = {"XNXQDM": term, id_param: id_value}
        if week is not None:
            payload["SKZC"] = week
        datas = self._post(
            API_PATHS[path_key],
            {"requestParamStr": json.dumps(payload, separators=(",", ":"))},
            referer=KCBCX_INDEX_URL,
        )
        return [parser(r) for r in _extract_rows(datas, row_key)]

    @_with_lazy_reauth
    def query_class_schedule(
        self,
        class_id: str,
        *,
        term: str | None = None,
    ) -> list[Course]:
        """查询指定行政班的课表（对应 ``querybjkb``）。

        Args:
            class_id: 班级代码（``BJDM``），见 :meth:`query_class_list`。
            term: 学年学期；为 ``None`` 则查询当前学期。

        Returns:
            该班的课程列表（与个人课表同构）。
        """
        return self._query_bjkb(
            path_key="kcbcx",
            row_key="querybjkb",
            id_param="BJDM",
            id_value=class_id,
            term=term,
            week=None,
            parser=_parse_course,
        )

    @_with_lazy_reauth
    def query_class_adjusted_courses(
        self,
        class_id: str,
        *,
        term: str | None = None,
        week: int | None = None,
    ) -> list[CourseAdjustment]:
        """查询指定行政班的调课记录（对应 ``querybjkbtk``）。

        当前学期服务端无数据，字段映射参照 ``Tkjg`` 模型盲写，
        原始字段可从 ``raw`` 获取。
        """
        return self._query_bjkb(
            path_key="kcbcx_tk",
            row_key="querybjkbtk",
            id_param="BJDM",
            id_value=class_id,
            term=term,
            week=week,
            parser=_parse_course_adjustment,
        )

    @_with_lazy_reauth
    def query_class_unscheduled_courses(
        self,
        class_id: str,
        *,
        term: str | None = None,
        week: int | None = None,
    ) -> list[UnscheduledCourse]:
        """查询指定行政班的未排课程（对应 ``querybjkbwpk``）。"""
        return self._query_bjkb(
            path_key="kcbcx_wpk",
            row_key="querybjkbwpk",
            id_param="BJDM",
            id_value=class_id,
            term=term,
            week=week,
            parser=_parse_unscheduled_course,
        )

    # ── 教室课表（jskcb） ──

    @_with_lazy_reauth
    def query_campuses(self) -> list[CodeItem]:
        """查询校区代码表。"""
        self._ensure_weu(APP_IDS["kcbcx"])
        datas = self._post(API_PATHS["code_xxxq"], referer=KCBCX_INDEX_URL)
        return [_parse_code_item(r) for r in _extract_rows(datas, "code")]

    @_with_lazy_reauth
    def query_teaching_buildings(self, campus: str | None = None) -> list[CodeItem]:
        """查询教学楼代码表。

        Args:
            campus: 校区代码（``XXXQDM``）；为 ``None`` 则返回全部教学楼。
                代码表行 ``otherFields.XXXQDM`` 存在时按它过滤，否则原样返回。
        """
        self._ensure_weu(APP_IDS["kcbcx"])
        datas = self._post(API_PATHS["code_jxldm"], referer=KCBCX_INDEX_URL)
        items = [_parse_code_item(r) for r in _extract_rows(datas, "code")]
        if campus is not None:
            items = [
                i
                for i in items
                if str((i.raw.get("otherFields") or {}).get("XXXQDM") or "") == str(campus)
            ]
        return items

    @_with_lazy_reauth
    def query_classrooms(
        self,
        *,
        term: str | None = None,
        name: str | None = None,
        campus: str | None = None,
        building: str | None = None,
        scheduled: bool | None = None,
        page_size: int = 500,
        page_number: int = 1,
    ) -> list[ClassroomInfo]:
        """查询全校教室列表（对应 ``jscx``）。

        Args:
            term: 学年学期；为 ``None`` 则查询当前学期。
            name: 教室名称关键字（模糊匹配，``JASMC``）。
            campus: 校区代码（``XXXQDM``），见 :meth:`query_campuses`。
            building: 教学楼代码（``JXLDM``），见 :meth:`query_teaching_buildings`。
            scheduled: 是否已排课；为 ``None`` 则不过滤。
            page_size: 每页条数。
            page_number: 页码（从 1 开始）。

        Returns:
            教室列表（含座位数、教室类型等）。
        """
        if term is None:
            term = self._get_current_term(APP_IDS["studentWdksapApp"], "wdksap_dqxnxq")
        self._ensure_weu(APP_IDS["kcbcx"])

        query: list[dict[str, str]] = []
        if name:
            query.append({"name": "JASMC", "builder": "include", "linkOpt": "AND", "value": name})
        if campus is not None:
            query.append({"name": "XXXQDM", "builder": "equal", "linkOpt": "AND", "value": str(campus)})
        if building is not None:
            query.append({"name": "JXLDM", "builder": "equal", "linkOpt": "AND", "value": str(building)})
        if scheduled is not None:
            query.append({"name": "SFYPK", "builder": "equal", "linkOpt": "AND", "value": "1" if scheduled else "0"})

        form = {
            "XNXQDM": term,
            "*order": "+JXLDM,+JASMC",
            "pageSize": str(page_size),
            "pageNumber": str(page_number),
        }
        if query:
            form["querySetting"] = json.dumps(query, ensure_ascii=False)
        datas = self._post(API_PATHS["jscx"], form, referer=KCBCX_INDEX_URL)
        return [_parse_classroom_info(r) for r in _extract_rows(datas, "jscx")]

    @_with_lazy_reauth
    def query_classroom_schedule(
        self,
        classroom_code: str,
        *,
        term: str | None = None,
        week: int | None = None,
    ) -> list[Course]:
        """查询指定教室的课表（对应 ``queryjaskb``）。

        Args:
            classroom_code: 教室代码（``JASDM``），见 :meth:`query_classrooms`。
            term: 学年学期；为 ``None`` 则查询当前学期。
            week: 教学周次（``SKZC``）；为 ``None`` 则返回整学期。

        Returns:
            占用该教室的课程列表。
        """
        return self._query_bjkb(
            path_key="jaskb",
            row_key="queryjaskb",
            id_param="JASDM",
            id_value=classroom_code,
            term=term,
            week=week,
            parser=_parse_course,
        )

    @_with_lazy_reauth
    def query_classroom_adjusted_courses(
        self,
        classroom_code: str,
        *,
        term: str | None = None,
        week: int | None = None,
    ) -> list[CourseAdjustment]:
        """查询指定教室的调课记录（对应 ``queryjaskbtk``）。"""
        return self._query_bjkb(
            path_key="jaskb_tk",
            row_key="queryjaskbtk",
            id_param="JASDM",
            id_value=classroom_code,
            term=term,
            week=week,
            parser=_parse_course_adjustment,
        )

    # ──────────────────────────────────────────────────────────────────── #
    # 考试安排
    # ──────────────────────────────────────────────────────────────────── #

    @_with_lazy_reauth
    def query_exams(
        self,
        *,
        term: str | None = None,
    ) -> list[Exam]:
        """查询我的考试安排。

        Args:
            term: 学年学期；为 ``None`` 则查询当前学期。

        Returns:
            考试安排列表。
        """
        self._ensure_weu(APP_IDS["studentWdksapApp"])

        if term is None:
            term = self._get_current_term(APP_IDS["studentWdksapApp"], "wdksap_dqxnxq")

        param: dict[str, Any] = {
            "XNXQDM": term,
            "*order": "-KSRQ,-KSSJMS",
        }
        datas = self._post(API_PATHS["wdksap"], {
            "requestParamStr": json.dumps(param, ensure_ascii=False),
        })
        rows = _extract_rows(datas, "cxxsksap")
        return [_parse_exam(r) for r in rows]

    # ──────────────────────────────────────────────────────────────────── #
    # 学生基本信息
    # ──────────────────────────────────────────────────────────────────── #

    @_with_lazy_reauth
    def query_student_info(self) -> StudentInfo:
        """查询当前登录学生的基本信息。

        Returns:
            :class:`StudentInfo`
        """
        self._ensure_weu(APP_IDS["xsjbxxgl"])

        data = {
            "querySetting": json.dumps([], ensure_ascii=False),
            "pageSize": "12",
            "pageNumber": "1",
        }
        datas = self._post(API_PATHS["xsjbxx"], data)
        rows = _extract_rows(datas, "cxxsjbxxlb")
        if not rows:
            raise JWXTProtocolError("query_student_info returned empty result")
        return _parse_student_info(rows[0])

    # ──────────────────────────────────────────────────────────────────── #
    # 培养方案
    # ──────────────────────────────────────────────────────────────────── #

    @_with_lazy_reauth
    def query_training_plan(
        self,
        *,
        page_size: int = 500,
        page_number: int = 1,
    ) -> list[TrainingPlan]:
        """查询个人培养方案课程列表。

        内部先查询 ``grpyfacx`` 获取培养方案代码 ``PYFADM``，
        再调用 ``kzkccx`` 获取课程明细。

        Args:
            page_size: 每页条数，默认 500。
            page_number: 页码。

        Returns:
            培养方案课程列表。
        """
        self._ensure_weu(APP_IDS["xsfacx"])

        # 第一步：获取个人培养方案代码
        datas = self._post(API_PATHS["pyfa"])
        rows = _extract_rows(datas, "grpyfacx")
        if not rows:
            raise JWXTProtocolError("query_training_plan: no training plan found")
        pyfadm = str(rows[0].get("PYFADM") or "")
        if not pyfadm:
            raise JWXTProtocolError("query_training_plan: PYFADM is empty")

        # 第二步：获取培养方案课程列表
        datas = self._post(API_PATHS["pyfa_courses"], {
            "PYFADM": pyfadm,
            "pageSize": str(page_size),
            "pageNumber": str(page_number),
        })
        course_rows = _extract_rows(datas, "kzkccx")
        return [_parse_training_plan(r) for r in course_rows]

    # ──────────────────────────────────────────────────────────────────── #
    # 学业完成查询
    # ──────────────────────────────────────────────────────────────────── #

    @_with_lazy_reauth
    def query_academic_completion(self) -> AcademicCompletion:
        """查询学业完成情况。

        Returns:
            :class:`AcademicCompletion`
        """
        self._ensure_weu(APP_IDS["xywccx"])
        return _parse_academic_completion(self._query_completion_row())

    @_with_lazy_reauth
    def query_academic_completion_time(self) -> str:
        """查询学业完成数据的上次计算时间。

        Returns:
            RFC3339 时间串（``YYYY-MM-DDTHH:MM:SS``）。
        """
        return self.query_academic_completion().last_calculated_at

    @_with_lazy_reauth
    def query_academic_completion_detail(self) -> list[AcademicCompletionGroup]:
        """查询学业完成课组明细（对应页面的「查看详情」）。

        Returns:
            课组完成情况列表，每个课组一行（要求/完成学分、完成门数、是否通过）。
        """
        self._ensure_weu(APP_IDS["xywccx"])

        row = self._query_completion_row()
        datas = self._post(API_PATHS["xywc_detail"], {
            "XH": str(row.get("XH") or ""),
            "PYFADM": str(row.get("PYFADM") or ""),
            "BYNJDM": str(row.get("BYNJDM") or "-"),
            "SCLBDM": str(row.get("SCLBDM") or "04"),
        })
        rows = _extract_rows(datas, "cxscfakz")
        return [_parse_completion_group(r) for r in rows]

    @_with_lazy_reauth
    def recalculate_academic_completion(
        self,
        *,
        wait: bool = True,
        timeout: float = 60.0,
        poll_interval: float = 2.0,
    ) -> AcademicCompletion | None:
        """请求重新计算学业完成度（对应 ``bysc.do``，写操作）。

        触发服务端重新生成学业完成数据。``wait=True``（默认）时轮询
        ``byscjd.do`` 进度直至计算完成，随后重新查询并返回最新的
        :class:`AcademicCompletion`；``wait=False`` 时仅触发计算并立即
        返回 ``None``，稍后可经 :meth:`query_academic_completion` 获取结果。

        Args:
            wait: 是否等待计算完成。
            timeout: 等待秒数上限。
            poll_interval: 进度轮询间隔秒数。

        Returns:
            ``wait=True`` 时为重算后的 :class:`AcademicCompletion`，否则 ``None``。

        Raises:
            JWXTBusinessError: 服务端拒绝计算请求。
            TimeoutError: ``wait=True`` 时在 ``timeout`` 秒内未完成计算。
        """
        self._ensure_weu(APP_IDS["xywccx"])

        row = self._query_completion_row()
        pyfadm = str(row.get("PYFADM") or "")
        student_id = str(row.get("XH") or "")
        if not pyfadm or not student_id:
            raise JWXTProtocolError(
                "recalculate_academic_completion: PYFADM/XH missing in completion row"
            )

        datas = self._post(API_PATHS["xywc_recalc"], {
            "PYFADM": pyfadm,
            "BYNJDM": str(row.get("BYNJDM") or "-"),
            "SCLBDM": str(row.get("SCLBDM") or "04"),
        })
        result = datas.get("bysc")
        if not isinstance(result, dict) or "code" not in result:
            raise JWXTProtocolError(
                "recalculate_academic_completion: malformed bysc response"
            )
        if str(result.get("code")) != "0":
            raise JWXTBusinessError(
                result.get("code"),
                result.get("msg"),
                _build_api_url(API_PATHS["xywc_recalc"]),
            )
        if not wait:
            return None

        deadline = time.monotonic() + timeout
        progress_key = f"BYSC_{student_id}"
        while True:
            datas = self._post(
                API_PATHS["xywc_recalc_progress"], {"ZXJDKEY": progress_key}
            )
            rows = _extract_rows(datas, "byscjd")
            if rows:
                total = int(rows[0].get("ZS") or 0)
                done = int(rows[0].get("YWCS") or 0)
                if total > 0 and done >= total:
                    break
            if time.monotonic() >= deadline:
                raise TimeoutError(f"学业完成度重新计算在 {timeout} 秒内未完成")
            time.sleep(poll_interval)
        return self.query_academic_completion()

    def _query_completion_row(self) -> dict[str, Any]:
        """取最新一条学业完成记录原始行（调用前需已 ``_ensure_weu``）。"""
        datas = self._post(API_PATHS["xywc"], {"SCLBDM": "04", "*order": "-CZSJ"})
        rows = _extract_rows(datas, "cxxsscfa")
        if not rows:
            raise JWXTProtocolError("query_academic_completion returned empty result")
        return rows[0]

    # ──────────────────────────────────────────────────────────────────── #
    # 学业预警
    # ──────────────────────────────────────────────────────────────────── #

    @_with_lazy_reauth
    def query_academic_warnings(self) -> list[AcademicWarning]:
        """查询学业预警结果。

        Returns:
            预警列表。
        """
        self._ensure_weu(APP_IDS["xyyj"])

        datas = self._post(API_PATHS["xyyj"])
        rows = _extract_rows(datas, "cxxsyjpcjg")
        return [_parse_academic_warning(r) for r in rows]

    # ──────────────────────────────────────────────────────────────────── #
    # 评教
    # ──────────────────────────────────────────────────────────────────── #

    @_with_lazy_reauth
    def query_evaluation_types(
        self,
        *,
        term: str | None = None,
    ) -> list[EvaluationType]:
        """查询评教类型及待评数量。

        Args:
            term: 学年学期代码，如 ``"2025-2026-2"``；为 ``None`` 则查询当前学期。

        Returns:
            评教类型列表，包含类型名称、代码及待评数量。
        """
        self._ensure_weu(APP_IDS["pjapp"])

        if term is None:
            term = self._get_current_term(
                APP_IDS["studentWdksapApp"], "wdksap_dqxnxq"
            )

        datas = self._post(API_PATHS["pjlx"], {"XNXQDM": term})
        rows = _extract_rows(datas, "getPjlx")
        return [_parse_evaluation_type(r) for r in rows]

    @_with_lazy_reauth
    def query_pending_evaluations(
        self,
        eval_type: str,
        *,
        term: str | None = None,
    ) -> list[EvaluationTask]:
        """查询指定类型的待评教任务列表。

        Args:
            eval_type: 评教类型代码，如 ``"01"``（学生评教）或 ``"07"``（随堂调查）。
            term: 学年学期代码；为 ``None`` 则查询当前学期。

        Returns:
            待评教任务列表。
        """
        self._ensure_weu(APP_IDS["pjapp"])

        if term is None:
            term = self._get_current_term(
                APP_IDS["studentWdksapApp"], "wdksap_dqxnxq"
            )

        query = [{
            "name": "XNXQDM",
            "builder": "m_value_equal",
            "linkOpt": "AND",
            "value": term,
        }]
        datas = self._post(API_PATHS["dpwj"], {
            "PJLXDM": eval_type,
            "querySetting": json.dumps(query, ensure_ascii=False),
        })
        rows = _extract_rows(datas, "getDpwj")
        return [_parse_evaluation_task(r) for r in rows]

    @_with_lazy_reauth
    def get_evaluation_detail(
        self,
        group_no: str,
        eval_type: str,
        *,
        sequence: int = 1,
    ) -> EvaluationDetail:
        """获取评教问卷详情。

        Args:
            group_no: 分组标识（``GROUPNO``）。
            eval_type: 评教类型代码。
            sequence: 评教次序，默认 1。

        Returns:
            :class:`EvaluationDetail`，包含题目列表及教师信息。
        """
        self._ensure_weu(APP_IDS["pjapp"])

        datas = self._post(API_PATHS["wjtxxx"], {
            "GROUPNO": group_no,
            "PJLXDM": eval_type,
            "XUH": str(sequence),
        })
        raw = datas.get("getWjtxxx")
        if not raw:
            raise JWXTProtocolError("get_evaluation_detail returned empty result")
        return _parse_evaluation_detail(raw)

    @_with_lazy_reauth
    def calculate_evaluation_score(
        self,
        group_no: str,
        wjid: str,
        eval_type: str,
        answers: list[EvaluationAnswer],
        *,
        teacher_relation_id: str = "",
        course_name: str = "",
        teacher_name: str = "",
        sequence: int = 1,
    ) -> dict[str, Any]:
        """计算评教答案得分（预检）。

        在正式提交前调用，可验证答案格式并获取预估得分。

        Args:
            group_no: 分组标识。
            wjid: 问卷ID。
            eval_type: 评教类型代码。
            answers: 答案列表。
            teacher_relation_id: 评教关系ID（``PJGXID``）。
            course_name: 课程名称。
            teacher_name: 教师姓名。
            sequence: 评教次序。

        Returns:
            服务端返回的得分信息字典。
        """
        del group_no, eval_type  # 当前服务端实现不需要这两个字段，签名保留向前兼容
        self._ensure_weu(APP_IDS["pjapp"])

        return self._post(
            API_PATHS["calculate_score"],
            _evaluation_form_data(
                wjid=wjid,
                answers=answers,
                teacher_relation_id=teacher_relation_id,
                course_name=course_name,
                teacher_name=teacher_name,
                sequence=sequence,
            ),
        )

    @_with_lazy_reauth
    def submit_evaluation(
        self,
        group_no: str,
        wjid: str,
        eval_type: str,
        answers: list[EvaluationAnswer],
        *,
        teacher_relation_id: str = "",
        course_name: str = "",
        teacher_name: str = "",
        sequence: int = 1,
    ) -> None:
        """提交评教答案。

        这是 SDK 中唯一的"写操作"接口，提交后不可修改。

        Args:
            group_no: 分组标识。
            wjid: 问卷ID。
            eval_type: 评教类型代码。
            answers: 答案列表。
            teacher_relation_id: 评教关系ID（``PJGXID``）。
            course_name: 课程名称。
            teacher_name: 教师姓名。
            sequence: 评教次序。

        Raises:
            JWXTBusinessError: 服务端拒绝（如已超出评教时间、答案不完整）。
            JWXTProtocolError: 响应格式异常。
        """
        del group_no, eval_type  # 当前服务端实现不需要这两个字段，签名保留向前兼容
        self._ensure_weu(APP_IDS["pjapp"])

        # _post 已确保 code == "0"；到达此处即视为提交成功
        self._post(
            API_PATHS["commit_answer"],
            _evaluation_form_data(
                wjid=wjid,
                answers=answers,
                teacher_relation_id=teacher_relation_id,
                course_name=course_name,
                teacher_name=teacher_name,
                sequence=sequence,
            ),
        )


# ──────────────────────────────────────────────────────────────────────── #
# 解析辅助函数
# ──────────────────────────────────────────────────────────────────────── #


def _parse_grade(raw: dict[str, Any]) -> Grade:
    zcj = raw.get("ZCJ")
    score = str(zcj) if zcj is not None else str(raw.get("XSZCJMC") or "")

    return Grade(
        course_name=str(raw.get("XSKCM") or raw.get("KCM") or ""),
        course_code=str(raw.get("XSKCH") or raw.get("KCH") or ""),
        class_id=str(raw.get("JXBID") or ""),
        score=score,
        grade_level=str(raw.get("XSZCJMC") or ""),
        grade_point=str(raw.get("XFJD") or ""),
        credit=str(raw.get("XF") or ""),
        hours=str(raw.get("XS") or ""),
        term=str(raw.get("XNXQDM") or ""),
        course_type=str(raw.get("KCXZDM_DISPLAY") or raw.get("KCXZDM") or ""),
        course_category=str(raw.get("KCLBDM_DISPLAY") or ""),
        exam_type=str(raw.get("KSLXDM_DISPLAY") or raw.get("KSLXDM") or ""),
        study_mode=str(raw.get("XDFSDM_DISPLAY") or ""),
        is_major=_to_bool(raw.get("SFZX")),
        is_retake=str(raw.get("CXCKDM_DISPLAY") or ""),
        grade_level_type=str(raw.get("XSDJCJLXDM_DISPLAY") or ""),
        department=str(raw.get("KKDWDM_DISPLAY") or ""),
        is_pass=_to_bool(raw.get("SFJG")),
        is_valid=_to_bool(raw.get("SFYX")),
        special_reason=str(raw.get("TSYYDM_DISPLAY") or ""),
        is_degree_course=_to_bool(raw.get("SFZGKC")),
        project_name=str(raw.get("TYXMDM_DISPLAY") or ""),
        usual_score=str(raw.get("PSCJ") if raw.get("PSCJ") is not None else ""),
        midterm_score=str(raw.get("QZCJ") if raw.get("QZCJ") is not None else ""),
        final_score=str(raw.get("QMCJ") if raw.get("QMCJ") is not None else ""),
        practice_score=str(raw.get("SJCJ") if raw.get("SJCJ") is not None else ""),
        exam_time=_to_iso_date(raw.get("KSSJ")),
        raw=raw,
    )


def _parse_gpa_stats(raw: dict[str, Any]) -> GPAStats:
    return GPAStats(
        plan_name=str(raw.get("PYFAMC") or ""),
        study_type=str(raw.get("FAXDLX_DISPLAY") or ""),
        required_credit_earned=str(raw.get("BXKHDXF") or ""),
        elective_credit_earned=str(raw.get("XXKHDXF") or ""),
        degree_credit_earned=str(raw.get("XWKHDXF") or ""),
        required_credit_failed=str(raw.get("BXKBJGXF") or ""),
        gpa_initial=str(raw.get("PPJDCX") or ""),
        gpa_highest=str(raw.get("PPJDZG") or ""),
        required_gpa_highest=str(raw.get("BXKPPJD") or ""),
        degree_gpa_initial=str(raw.get("XWKPJJDCX") or ""),
        degree_gpa_highest=str(raw.get("XWKPJJDZG") or ""),
        weighted_avg=str(raw.get("JQPJF") or ""),
        arithmetic_avg=str(raw.get("SSPJF") or ""),
        degree_weighted_avg=str(raw.get("XWKJQPJF") or ""),
        raw=raw,
    )


def _parse_grade_statistics(raw: dict[str, Any]) -> GradeStatistics:
    return GradeStatistics(
        scope=_TJLX_TO_SCOPE.get(str(raw.get("TJLX") or ""), ""),
        term=str(raw.get("XNXQDM") or ""),
        class_id=str(raw.get("JXBID") or ""),
        course_code=str(raw.get("KCH") or ""),
        highest_score=float(raw.get("ZGF") or 0),
        lowest_score=float(raw.get("ZDF") or 0),
        average_score=float(raw.get("PJF") or 0),
        raw=raw,
    )


def _parse_grade_distribution(raw: dict[str, Any]) -> GradeDistribution:
    return GradeDistribution(
        scope=_TJLX_TO_SCOPE.get(str(raw.get("TJLX") or ""), ""),
        term=str(raw.get("XNXQDM") or ""),
        class_id=str(raw.get("JXBID") or ""),
        course_code=str(raw.get("KCH") or ""),
        level_code=str(raw.get("DJDM") or ""),
        level_name=str(raw.get("DJDM_DISPLAY") or ""),
        count=int(raw.get("DJSL") or 0),
        raw=raw,
    )


def _parse_grade_ranking(raw: dict[str, Any]) -> GradeRanking:
    return GradeRanking(
        scope=_TJLX_TO_SCOPE.get(str(raw.get("TJLX") or ""), ""),
        term=str(raw.get("XNXQDM") or ""),
        student_id=str(raw.get("XH") or ""),
        class_id=str(raw.get("JXBID") or ""),
        course_code=str(raw.get("KCH") or ""),
        score=float(raw.get("PMF") or 0),
        rank=int(raw.get("PM") or 0),
        total=int(raw.get("ZRS") or 0),
        ranking_type=str(raw.get("PMLX") or ""),
        raw=raw,
    )


def _weeks_bitmap(val: Any) -> str:
    """``SKZC`` 的位图形态归一：仅当全为 ``0``/``1`` 字符时认作位图。

    部分接口（如 ``xswpkc``）的 ``SKZC`` 是 ``"15-17周"`` 这类文本，
    此时返回空串，避免把文本误当位图解析。
    """
    s = str(val or "")
    return s if s and set(s) <= {"0", "1"} else ""


def _week_active(bitmap: str, week: int) -> bool:
    """判断位图在第 ``week`` 周（1 起）是否有课。"""
    return 1 <= week <= len(bitmap) and bitmap[week - 1] == "1"


def _parse_course(raw: dict[str, Any]) -> Course:
    return Course(
        name=str(raw.get("KCM") or ""),
        code=str(raw.get("KCH") or ""),
        teacher=str(raw.get("SKJS") or raw.get("JSMC") or ""),
        classroom=str(raw.get("JASMC") or ""),
        week_day=int(raw.get("SKXQ") or raw.get("XQ") or 0),
        start_section=int(raw.get("KSJC") or 0),
        end_section=int(raw.get("JSJC") or 0),
        weeks=str(raw.get("ZCMC") or ""),
        weeks_bitmap=_weeks_bitmap(raw.get("SKZC")),
        class_id=str(raw.get("JXBID") or ""),
        schedule_id=str(raw.get("KBID") or ""),
        class_type=str(raw.get("JXBLX") or "1"),
        experiment_type_code=str(raw.get("SYXZDM") or ""),
        credit=str(raw.get("XF") or ""),
        course_type=str(raw.get("KCXZDM") or ""),
        raw=raw,
    )


def _parse_unscheduled_course(raw: dict[str, Any]) -> UnscheduledCourse:
    return UnscheduledCourse(
        name=str(raw.get("KCM") or ""),
        code=str(raw.get("KCH") or ""),
        teacher=str(raw.get("SKJS") or ""),
        credit=str(raw.get("XF") or ""),
        class_id=str(raw.get("JXBID") or ""),
        course_seq=str(raw.get("KXH") or ""),
        weeks_text=str(raw.get("SKZC") or ""),
        attending_classes=str(raw.get("SKBJ") or ""),
        raw=raw,
    )


def _parse_course_adjustment(raw: dict[str, Any]) -> CourseAdjustment:
    return CourseAdjustment(
        name=str(raw.get("KCM") or ""),
        class_id=str(raw.get("JXBID") or ""),
        old_week_day=int(raw.get("SKXQ") or 0),
        new_week_day=int(raw.get("XSKXQ") or 0),
        old_start_section=int(raw.get("KSJC") or 0),
        new_start_section=int(raw.get("XKSJC") or 0),
        old_end_section=int(raw.get("JSJC") or 0),
        new_end_section=int(raw.get("XJSJC") or 0),
        old_weeks=str(raw.get("ZCMC") or ""),
        new_weeks=str(raw.get("XZCMC") or ""),
        new_classroom=str(raw.get("XJASDM") or ""),
        apply_time=str(raw.get("SQSJ") or ""),
        raw=raw,
    )


def _parse_overall_adjustment(raw: dict[str, Any]) -> OverallAdjustment:
    return OverallAdjustment(
        batch_name=str(raw.get("PCMC") or ""),
        adjustment_type=str(raw.get("TKLXDM") or ""),
        time_range=str(raw.get("TKSJDDM") or ""),
        raw=raw,
    )


def _parse_code_item(raw: dict[str, Any]) -> CodeItem:
    return CodeItem(
        id=str(raw.get("id") or ""),
        name=str(raw.get("name") or ""),
        raw=raw,
    )


def _parse_major(raw: dict[str, Any]) -> MajorInfo:
    other = raw.get("otherFields")
    return MajorInfo(
        id=str(raw.get("id") or ""),
        name=str(raw.get("name") or ""),
        department=str(other.get("YXDM") or "") if isinstance(other, dict) else "",
        raw=raw,
    )


def _parse_class_info(raw: dict[str, Any]) -> ClassInfo:
    return ClassInfo(
        class_id=str(raw.get("BJDM") or ""),
        class_name=str(raw.get("BJMC") or ""),
        grade=str(raw.get("NJ") or ""),
        grade_display=str(raw.get("NJ_DISPLAY") or ""),
        department=str(raw.get("YXDM") or ""),
        department_display=str(raw.get("YXDM_DISPLAY") or ""),
        major=str(raw.get("ZYDM") or ""),
        major_display=str(raw.get("ZYDM_DISPLAY") or ""),
        is_scheduled=_to_bool(raw.get("SFYPK")),
        student_count=int(raw.get("SJRS") or 0),
        initial_count=int(raw.get("CSRS") or 0),
        raw=raw,
    )


def _parse_makeup_batch(raw: dict[str, Any]) -> MakeupExamBatch:
    return MakeupExamBatch(
        name=str(raw.get("KSMC") or ""),
        batch_id=str(raw.get("KSDM") or ""),
        term=str(raw.get("XNXQDM") or ""),
        signup_start=_to_iso_datetime(raw.get("BMKSSJ")),
        signup_end=_to_iso_datetime(raw.get("BMJSSJ")),
        available_count=int(raw.get("KBMCOUNT") or 0),
        registered_count=int(raw.get("YBMCOUNT") or 0),
        raw=raw,
    )


def _parse_makeup_course(raw: dict[str, Any]) -> MakeupExamCourse:
    return MakeupExamCourse(
        name=str(raw.get("KCM") or ""),
        code=str(raw.get("KCH") or ""),
        credit=str(raw.get("XF") or ""),
        hours=str(raw.get("XS") or ""),
        exam_seq=str(raw.get("KSXH") or ""),
        department=str(raw.get("KKDWDM_DISPLAY") or ""),
        status=str(raw.get("KSBMZTDM_DISPLAY") or ""),
        is_available=_to_bool(raw.get("SFKBM")),
        signup_start=_to_iso_datetime(raw.get("BMKSSJ")),
        signup_end=_to_iso_datetime(raw.get("BMJSSJ")),
        batch_id=str(raw.get("KSDM") or ""),
        task_id=str(raw.get("KSRWID") or ""),
        note=str(raw.get("BZ") or ""),
        raw=raw,
    )


def _parse_classroom_info(raw: dict[str, Any]) -> ClassroomInfo:    return ClassroomInfo(
        name=str(raw.get("JASMC") or ""),
        code=str(raw.get("JASDM") or ""),
        campus=str(raw.get("XXXQDM") or ""),
        campus_display=str(raw.get("XXXQDM_DISPLAY") or ""),
        building=str(raw.get("JXLDM") or ""),
        building_display=str(raw.get("JXLDM_DISPLAY") or ""),
        exam_seats=int(raw.get("KSZWS") or 0),
        class_seats=int(raw.get("SKZWS") or 0),
        type_display=str(raw.get("JASLXDM_DISPLAY") or ""),
        floor=int(raw.get("LC") or 0),
        is_scheduled=_to_bool(raw.get("SFYPK")),
        raw=raw,
    )


def _parse_class_period(raw: dict[str, Any]) -> ClassPeriod:
    return ClassPeriod(
        name=str(raw.get("MC") or ""),
        section=int(raw.get("DM") or raw.get("PX") or 0),
        start_time=str(raw.get("KSSJ") or ""),
        end_time=str(raw.get("JSSJ") or ""),
        is_in_use=_to_bool(raw.get("SFSY")),
        raw=raw,
    )


def _combine_term(raw: dict[str, Any]) -> str:
    """把响应中的 ``XN`` 与 ``XQ`` 合成 SDK 通用的 ``"YYYY-YYYY-N"`` 串。"""
    xn = str(raw.get("XN") or "")
    xq = str(raw.get("XQ") or "")
    return f"{xn}-{xq}" if xn and xq else (xn or xq)


def _parse_term_calendar(raw: dict[str, Any]) -> TermCalendar:
    start = str(raw.get("XQKSRQ") or "")
    return TermCalendar(
        term=_combine_term(raw),
        start_date=_to_iso_date(start.split()[0]) if start else "",
        total_weeks=int(raw.get("ZZC") or 0),
        teaching_weeks=int(raw.get("ZJXZC") or 0),
        is_in_use=_to_bool(raw.get("SFSY")),
        raw=raw,
    )


def _parse_current_week(raw: dict[str, Any]) -> CurrentWeek:
    rq = str(raw.get("RQ") or "")
    return CurrentWeek(
        week=int(raw.get("ZC") or 0),
        weekday=int(raw.get("XQJ") or 0),
        term=_combine_term(raw),
        date=_to_iso_date(rq.split()[0]) if rq else "",
        raw=raw,
    )


def _parse_exam(raw: dict[str, Any]) -> Exam:
    exam_time = str(raw.get("KSSJMS") or raw.get("KSSJ") or "")
    start_time, end_time = _exam_time_range(exam_time)
    return Exam(
        name=str(raw.get("KCM") or ""),
        exam_name=str(raw.get("KSMC") or ""),
        exam_date=_to_iso_date(raw.get("KSRQ")),
        exam_time=exam_time,
        exam_location=str(raw.get("JASMC") or ""),
        seat_number=str(raw.get("ZWH") or ""),
        course_code=str(raw.get("KCH") or ""),
        invigilator=str(raw.get("ZJJSXM") or ""),
        term=str(raw.get("XNXQDM") or ""),
        exam_start_time=start_time,
        exam_end_time=end_time,
        raw=raw,
    )


def _parse_student_info(raw: dict[str, Any]) -> StudentInfo:
    return StudentInfo(
        name=str(raw.get("XM") or ""),
        name_pinyin=str(raw.get("XMPY") or ""),
        student_id=str(raw.get("XH") or ""),
        gender=str(raw.get("XBDM_DISPLAY") or ""),
        nation=str(raw.get("MZDM_DISPLAY") or ""),
        nationality=str(raw.get("GJDQDM_DISPLAY") or ""),
        department=str(raw.get("YXDM_DISPLAY") or ""),
        major=str(raw.get("ZYDM_DISPLAY") or raw.get("RXZY_DISPLAY") or ""),
        class_name=str(raw.get("BJMC") or raw.get("RXBJ_DISPLAY") or ""),
        grade_level=str(raw.get("XZNJ_DISPLAY") or ""),
        enrollment_date=str(raw.get("RXNY") or ""),
        expected_graduation=str(raw.get("YJBYRQ") or ""),
        education_level=str(raw.get("PYCCDM_DISPLAY") or ""),
        campus=str(raw.get("XXXQDM_DISPLAY") or ""),
        student_status=str(raw.get("XJZTDM_DISPLAY") or ""),
        discipline=str(raw.get("XKMLDM_DISPLAY") or ""),
        study_duration=str(raw.get("XZ") or ""),
        foreign_language=str(raw.get("WYYZDM_DISPLAY") or ""),
        raw=raw,
    )


def _parse_training_plan(raw: dict[str, Any]) -> TrainingPlan:
    kcxzdm = str(raw.get("KCXZDM") or "")
    return TrainingPlan(
        course_name=str(raw.get("KCM") or ""),
        course_code=str(raw.get("KCH") or ""),
        credit=str(raw.get("XF") or ""),
        course_type=str(raw.get("KCXZDM") or ""),
        required=kcxzdm in ("01", "1", "必修"),
        term=str(raw.get("XNXQ") or raw.get("JHXNXQ") or ""),
        course_group=str(raw.get("KZM") or ""),
        raw=raw,
    )


def _parse_academic_completion(raw: dict[str, Any]) -> AcademicCompletion:
    return AcademicCompletion(
        plan_name=str(raw.get("PYFAMC") or ""),
        total_required=str(raw.get("YQXF") or ""),
        completed=str(raw.get("WCXF") or ""),
        elective=str(raw.get("XKXF") or ""),
        passed=_to_bool(raw.get("JSSFTG")),
        last_calculated_at=to_iso_datetime(raw.get("CZSJ")),
        raw=raw,
    )


def _parse_completion_group(raw: dict[str, Any]) -> AcademicCompletionGroup:
    return AcademicCompletionGroup(
        group_name=str(raw.get("KZM") or ""),
        group_code=str(raw.get("KZH") or ""),
        group_type=str(raw.get("KZLXDM") or ""),
        course_nature=str(raw.get("KCXZDM_DISPLAY") or ""),
        required_credits=str(raw.get("YQXF") or ""),
        completed_credits=str(raw.get("WCXF") or ""),
        completed_courses=int(raw.get("WCMS") or 0),
        passed=_to_bool(raw.get("SFTG")),
        raw=raw,
    )


def _parse_academic_warning(raw: dict[str, Any]) -> AcademicWarning:
    return AcademicWarning(
        warning_type=str(raw.get("SCJLMC") or ""),
        warning_level=str(raw.get("YJJB") or ""),
        description=str(raw.get("BZ") or ""),
        term=str(raw.get("SCPCMC") or ""),
        start_date=_to_iso_date(raw.get("YJKSSJ")),
        end_date=_to_iso_date(raw.get("YJJSSJ")),
        raw=raw,
    )


def _parse_evaluation_type(raw: dict[str, Any]) -> EvaluationType:
    return EvaluationType(
        name=str(raw.get("PJLXMC") or ""),
        code=str(raw.get("PJLXDM") or ""),
        count=int(raw.get("NUMBER") or 0),
        raw=raw,
    )


def _parse_evaluation_task(raw: dict[str, Any]) -> EvaluationTask:
    return EvaluationTask(
        wid=str(raw.get("WID") or ""),
        wjid=str(raw.get("WJID") or ""),
        name=str(raw.get("MC") or ""),
        course_name=str(raw.get("KCM") or ""),
        teacher_name=str(raw.get("XM") or raw.get("SKDX") or ""),
        teacher_id=str(raw.get("JSH") or ""),
        term=str(raw.get("XNXQDM") or ""),
        term_name=str(raw.get("XNXQMC") or ""),
        eval_type=str(raw.get("PJLXDM") or ""),
        eval_type_name=str(raw.get("PJLXMC") or ""),
        category=str(raw.get("PJLBDM") or ""),
        category_name=str(raw.get("PJLBMC") or ""),
        start_time=_to_iso_datetime(raw.get("KSSJ")),
        end_time=_to_iso_datetime(raw.get("JSSJ")),
        sequence=int(raw.get("XUH") or 1),
        class_name=str(raw.get("BJMC") or ""),
        group_no=str(raw.get("GROUPNO") or ""),
        raw=raw,
    )


def _parse_evaluation_detail(raw: dict[str, Any]) -> EvaluationDetail:
    questions = []
    for q_raw in raw.get("questionList", []):
        options = []
        for opt_raw in q_raw.get("questionOptions", []):
            options.append(QuestionOption(
                wid=str(opt_raw.get("WID") or ""),
                text=str(opt_raw.get("MC") or ""),
                score=float(opt_raw.get("FZ") or 0),
                score_ratio=float(opt_raw.get("FZBL") or 0),
                question_id=str(opt_raw.get("TMID") or ""),
                raw=opt_raw,
            ))
        options.sort(key=lambda o: o.raw.get("PX", 0))
        questions.append(Question(
            tmid=str(q_raw.get("TMID") or ""),
            wjid=str(q_raw.get("WJID") or ""),
            text=str(q_raw.get("MC") or ""),
            question_type=str(q_raw.get("TX") or ""),
            max_score=float(q_raw.get("ZF") or 0),
            order=int(q_raw.get("PX") or 0),
            options=options,
            raw=q_raw,
        ))
    questions.sort(key=lambda q: (q.raw.get("PX", 0), q.tmid))

    return EvaluationDetail(
        wjid=str(raw.get("WJID") or ""),
        name=str(raw.get("WJMC") or ""),
        deadline=str(raw.get("JZRQ") or ""),
        questions=questions,
        teachers=raw.get("teachers", []),
        raw=raw,
    )


def _build_answer_payload(answer: EvaluationAnswer, wjid: str) -> dict[str, Any]:
    """将 EvaluationAnswer 转换为服务端要求的 DA 格式。"""
    if answer.question_type == "02" or answer.text:
        return {
            "WJID": wjid,
            "TMID": answer.tmid,
            "TX": answer.question_type or "02",
            "DA": answer.text,
        }
    if len(answer.option_ids) == 1:
        return {
            "WJID": wjid,
            "TMID": answer.tmid,
            "TX": answer.question_type or "01",
            "DA": {"TMXXID": answer.option_ids[0], "FJXX": ""},
        }
    return {
        "WJID": wjid,
        "TMID": answer.tmid,
        "TX": answer.question_type or "07",
        "DA": [{"TMXXID": oid, "FJXX": ""} for oid in answer.option_ids],
    }


# 旁听信息（FJTXXX）的固定 stub —— 学生评教接口不消费这些字段，但服务端校验
# 必须存在；保留与抓包一致的取值。
_EVALUATION_FJTXXX_STUB: dict[str, Any] = {
    "SKRS": None, "TKFJ": None, "TKYJ": None, "TKSJ": None,
    "SJSKJS": None, "SDXSS": None, "CDZTS": None, "TKNR": None,
    "TKZC": "10", "TKXQ": "0", "TKKSJC": "1", "TKJSJC": "1",
    "WID": None,
}


def _evaluation_form_data(
    *,
    wjid: str,
    answers: list[EvaluationAnswer],
    teacher_relation_id: str,
    course_name: str,
    teacher_name: str,
    sequence: int,
) -> dict[str, str]:
    """评教 ``calculate_score`` / ``commit_answer`` 共用的表单体。

    两个接口的 ``requestParamStr`` 内容完全一致，仅 URL 不同。
    """
    da_list = [_build_answer_payload(a, wjid) for a in answers]
    payload = {
        "DF": None,
        "PJZT": "0",
        "DA": da_list,
        "PJGXID": teacher_relation_id,
        "KCM": course_name,
        "XM": teacher_name,
        "XUH": sequence,
        "FJTXXX": dict(_EVALUATION_FJTXXX_STUB),
        "WJID": wjid,
        "questionAnswers": json.dumps(da_list, ensure_ascii=False),
    }
    return {"requestParamStr": json.dumps([payload], ensure_ascii=False)}
