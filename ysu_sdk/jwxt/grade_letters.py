"""燕山大学课程考核成绩与等级制对应表及平均绩点分档换算。

来源：燕山大学教务处《燕山大学本科生学业成绩评定说明》（2024-09-01）
https://jwc.ysu.edu.cn/info/1024/3709.htm
"""

from __future__ import annotations

import re
from typing import Literal

type GradeLetter = Literal[
    "A+", "A", "A-", "B+", "B", "B-", "C+", "C", "C-", "D+", "D", "F", "F-"
]

_TERM_RE = re.compile(r"^(\d{4})-\d{4}-(\d)$")
_LETTER_RE = re.compile(r"^[A-Za-z][+-]?$")

# 2022 年春季学期以前
TABLE_BEFORE_2022: tuple[tuple[int, GradeLetter], ...] = (
    (96, "A+"),
    (90, "A"),
    (85, "B+"),
    (80, "B"),
    (75, "C+"),
    (70, "C"),
    (65, "D+"),
    (60, "D"),
    (40, "F"),
    (0, "F-"),
)

# 2022 年春季学期 ~ 2024 年春季学期
TABLE_2022_TO_2024: tuple[tuple[int, GradeLetter], ...] = (
    (96, "A+"),
    (90, "A"),
    (86, "B+"),
    (82, "B"),
    (78, "B-"),
    (74, "C+"),
    (70, "C"),
    (65, "C-"),
    (60, "D"),
    (40, "F"),
    (0, "F-"),
)

# 2024 年秋季学期及以后
TABLE_SINCE_2024: tuple[tuple[int, GradeLetter], ...] = (
    (97, "A+"),
    (93, "A"),
    (89, "A-"),
    (85, "B+"),
    (81, "B"),
    (77, "B-"),
    (73, "C+"),
    (69, "C"),
    (65, "C-"),
    (60, "D"),
    (40, "F"),
    (0, "F-"),
)

# 2024 版成绩评定的平均绩点分档（A+ = 4.5，满绩 4.5）
YSU_GPA_BANDS: tuple[tuple[float, GradeLetter], ...] = (
    (4.5, "A+"),
    (4.3, "A"),
    (4.0, "A-"),
    (3.8, "B+"),
    (3.4, "B"),
    (3.0, "B-"),
    (2.6, "C+"),
    (2.2, "C"),
    (1.8, "C-"),
    (1.2, "D"),
    (0.0, "F"),
)

_DIRECT_GRADE_LETTERS: dict[str, GradeLetter] = {
    "A+": "A+",
    "A": "A",
    "A-": "A-",
    "B+": "B+",
    "B": "B",
    "B-": "B-",
    "C+": "C+",
    "C": "C",
    "C-": "C-",
    "D+": "D+",
    "D": "D",
    "F": "F",
    "F-": "F-",
    "优秀": "A",
    "良好": "B",
    "中等": "C",
    "及格": "D",
    "及格以上": "D",
    "不及格": "F",
    "合格": "C",
    "通过": "C",
    "不合格": "F",
    "不通过": "F",
}


def _table_for(semester: str | None) -> tuple[tuple[int, GradeLetter], ...]:
    if not semester:
        return TABLE_SINCE_2024
    m = _TERM_RE.match(semester)
    if not m:
        return TABLE_SINCE_2024
    year = int(m.group(1))
    term = int(m.group(2))
    if year >= 2024:
        return TABLE_SINCE_2024
    if (year == 2021 and term == 2) or year in (2022, 2023):
        return TABLE_2022_TO_2024
    return TABLE_BEFORE_2022


def letter_of_score(score: float, semester: str | None = None) -> GradeLetter:
    """将百分制分数按学期对应政策换算为等级制字母。"""
    for minimum, letter in _table_for(semester):
        if score >= minimum:
            return letter
    return "F-"


def letter_of_grade_level(grade_level: str | None) -> GradeLetter | None:
    """将五级制/二级制中文等级（或已是合法字母）映射为标准等级字母。"""
    if not grade_level:
        return None
    text = grade_level.strip()
    if not text:
        return None
    normalized = text.upper() if _LETTER_RE.match(text) else text
    return _DIRECT_GRADE_LETTERS.get(normalized)


def letter_of_gpa(gpa: float) -> GradeLetter:
    """将平均绩点（4.5 制）映射为对应等级字母。"""
    for minimum, letter in YSU_GPA_BANDS:
        if gpa >= minimum:
            return letter
    return "F"
