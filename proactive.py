#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""主动消息的纯逻辑（不依赖 AstrBot 运行时，方便单测）。

分工：
  · ``build_judge_prompt`` / ``parse_judge``：让模型看一眼「上下文 / 场景 / 时间」，
    回答这次要不要开口、开口是什么类型、要点是什么；
  · ``build_motive``：把那次判断变成一句**动机**（第一人称的心里话）；
  · ``INERT_TEXT``：真正注入会话的那条"用户消息"，必须一眼看出不是用户发言。

为什么要分两层：直接把动机当用户消息发出去，模型会把它当成"对方在说话"去回答
（实测过：注入「怎么还不回我消息」，它回「我去吃饭了呀」）。
"""
from __future__ import annotations

import datetime as _dt
import re

#: 注入会话的占位消息：明确说明本轮没有用户发言
INERT_TEXT = ("【系统注记】本轮没有用户发言。这是机器人主动开口的回合，"
              "请不要把这句当成用户说的话。")

#: 动机提示的标记（插件在 on_llm_request 里据此去重）
MOTIVE_MARK = "【主动开口】"

#: 场景判断可选的行为 / 开口类型
ACTS = ("speak", "wait", "skip")
KINDS = ("greet", "care", "followup", "share", "tease", "miss")

WEEKDAY_CN = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


# ---------------------------------------------------------------- 时间工具

def in_awake(now: _dt.datetime, start: int = 8, end: int = 23) -> bool:
    """是否在"允许开口"的时段内（左闭右开）。"""
    return int(start) <= now.hour < int(end)


def hours_between(then, now) -> float:
    """两个时间点相差多少小时（``then`` 为空返回一个很大值，表示"从没发生过"）。"""
    if not then:
        return 1e6
    try:
        return max(0.0, (now - then).total_seconds() / 3600.0)
    except Exception:
        return 1e6


def _slot(hour: int) -> str:
    if hour < 6:
        return "凌晨"
    if hour < 11:
        return "早上"
    if hour < 14:
        return "中午"
    if hour < 18:
        return "下午"
    if hour < 23:
        return "晚上"
    return "深夜"


def _dur_cn(hours: float) -> str:
    """「都…了」句里用的时长（不带"前"）。"""
    h = float(hours or 0)
    if h >= 1e5:
        return "好久"
    if h < 0.5:
        return "一会儿"
    if h < 6:
        return "%d 个小时" % int(round(h))
    if h < 24:
        return "大半天"
    if h < 48:
        return "一天多"
    return "%d 天" % int(round(h / 24))


def _gap_cn(hours: float) -> str:
    h = float(hours or 0)
    if h >= 1e5:
        return "还没有记录"
    if h < 0.5:
        return "刚刚"
    if h < 1:
        return "刚才"
    if h < 6:
        return "%d 小时前" % int(round(h))
    if h < 12:
        return "今天早些时候"
    if h < 30:
        return "昨天"
    return "%d 天前" % int(round(h / 24))


# ---------------------------------------------------------------- 场景判断

SYSTEM_PROMPT = (
    "你是一个判断器，只输出一行 JSON，不要解释、不要客套。"
    "判断标准：时间合理、对方大概率在、有话可接才开口；"
    "对方刚说过话、明显在忙、深夜、或你无话可接就等。"
)


def build_judge_prompt(now: _dt.datetime, *, his_last: str = "", her_last: str = "",
                       quiet_h: float = 0.0, since_p_h: float = 0.0,
                       count: int = 0, cap: int = 2, active_hours=None,
                       action: str = "", replied: bool = False,
                       last_scene: dict | None = None) -> str:
    """拼"该不该开口"的判断提示词（只给事实，不给结论）。"""
    hours = "、".join(str(int(h)) for h in (active_hours or [])) or "（没有记录）"
    _ls = last_scene if isinstance(last_scene, dict) else {}
    scene_line = (
        "%s（%s）%s" % (_ls.get("act") or "—", _ls.get("why") or "—",
                       ("  @" + str(_ls.get("at"))) if _ls.get("at") else "")
        if _ls else "（没有记录）"
    )
    return f"""现在是 {now.strftime('%Y-%m-%d %H:%M')}（{WEEKDAY_CN[now.weekday()]}，{_slot(now.hour)}）。

事实：
- 对方最后说的一句：「{str(his_last or '（今天还没说话）')[:120]}」
- 距那句：{_gap_cn(quiet_h)}
- 你上次主动开口：「{str(her_last or '（还没主动说过）')[:80]}」；对方{'回了' if replied else '没有回'}
- 距上次主动：{since_p_h:.1f} 小时；今天已主动 {count}/{cap} 条
- 对方平时活跃的小时：{hours}
- 你手上正在做的事：{action or '没在忙'}
- 上次判断：{scene_line}

请判断此刻该不该主动发消息：
- act="speak" 现在开口合适 / "wait" 晚点再说 / "skip" 这次不必开口
- kind：speak 时说明类型（greet 打招呼 / care 关心对方刚说的事 / followup 接上一个话题 / share 说自己在干什么 / tease 逗一下 / miss 想对方）
- why：一句话理由（≤20 字）
- hint：speak 时一句话讲清"要说什么"（≤30 字，是意思不是台词）

只输出 JSON：{{"act":"speak|wait|skip","kind":"greet|care|followup|share|tease|miss","why":"…","hint":"…"}}"""


def parse_judge(raw: str) -> dict:
    """从模型输出里抠出判断结果；不成形就返回 {}（调用方按"不开口"处理）。"""
    t = str(raw or "")
    if not t.strip():
        return {}
    m = re.search(r"\{[^{}]*\}", t, re.S)
    blob = m.group(0) if m else t
    out = {}
    for key in ("act", "kind", "why", "hint"):
        mm = re.search(r'"%s"\s*:\s*"([^"]*)"' % key, blob)
        if mm:
            out[key] = mm.group(1).strip()
    act = str(out.get("act", "")).lower()
    if act not in ACTS:
        return out
    out["act"] = act
    kind = str(out.get("kind", "")).lower()
    out["kind"] = kind if kind in KINDS else ("care" if act == "speak" else "")
    out["why"] = out.get("why", "")[:40]
    out["hint"] = out.get("hint", "")[:60]
    return out


# ---------------------------------------------------------------- 动机文案

_WHY_PRIVATE = {
    "miss": (
        "怎么还不回我消息……都{dur}了。",
        "{gap}就没动静了，在忙什么呀。",
        "有点想找它说句话。",
    ),
    "care": (
        "它{gap}说「{his}」，不知道后来怎么样了。",
        "刚才那句「{his}」好像挺为难的，问一句吧。",
    ),
    "followup": (
        "「{his}」这个话头还开着，接一句吧。",
        "上次说到「{his}」，它没往下说，有点在意。",
    ),
    "share": ("{action}，想跟它说一声。", "手边这事有点意思，它大概会想知道。"),
    "tease": ("它肯定又在忙别的，逗它一下好了。", "闲着也是闲着，戳它一下看看。"),
    "greet": ("这个点了，问一句在干嘛好了。", "先开个口，别让这一天就这么过去。"),
}
_WHY_GROUP = {
    "followup": ("群里刚说到「{topic}」，我好像能接一句。", "「{topic}」这个话头还开着，说一句吧。"),
    "care": ("「{topic}」这事听着有点麻烦，问一句。",),
    "share": ("手边这事有点意思，说给他们听听。",),
    "tease": ("「{topic}」这也太好笑了，笑一句。",),
    "greet": ("群里安静下来了，随便说一句。", "他们都在，我不吭声好像有点怪。"),
    "miss": ("群里这会儿没人说话，先起个头。",),
}
_WHY_DEFAULT = ("想跟大家说句话。", "随便说一句，别让话头断在这儿。")


def build_motive(kind: str, *, now: _dt.datetime, quiet_h: float = 0.0,
                 his_last: str = "", action: str = "", is_group: bool = False,
                 topic: str = "", salt: int = 0) -> str:
    """生成一句"它此刻为什么想开口"的心里话（第一人称，不是给模型的说明书）。"""
    kind = (kind or "").lower()
    gap = _gap_cn(quiet_h)
    if is_group:
        topic_s = str(topic or his_last or "").strip()[:24]
        pool = _WHY_GROUP.get(kind) if topic_s else _WHY_GROUP.get("greet")
        pool = pool or _WHY_GROUP.get("greet") or _WHY_DEFAULT
    else:
        pool = _WHY_PRIVATE.get(kind) or _WHY_DEFAULT
    raw = pool[int(salt or 0) % len(pool)]
    try:
        line = raw.format(gap=gap, dur=_dur_cn(quiet_h),
                          his=(str(his_last or "").strip()[:24] or "那句话"),
                          action=(str(action or "").strip()[:12] or "发呆"),
                          topic=(str(topic or his_last or "").strip()[:24] or "刚才那事"))
    except Exception:
        line = raw
    return "（%s）" % line.rstrip("。")


def build_motive_hint(motive: str) -> str:
    """包成给模型看的临时提示（强调：这不是用户发言）。"""
    return (MOTIVE_MARK + "现在不是对方在说话——它最后一句之后一直没有新消息。"
            "你自己想开口，动机是：%s\n按这个动机**主动说一句**：不要把它当成对方在问你、"
            "不要回答这句话、不要反问「你怎么了/你刚说什么」这类。" % (str(motive or "").strip() or "（没有记录）"))


# ---------------------------------------------------------------- 杂项

def parse_umo(umo: str):
    """``platform:type:session`` → (platform, type, session)；不成形返回空串。"""
    parts = str(umo or "").split(":", 2)
    return tuple(parts) if len(parts) == 3 else ("", "", "")


def is_group_umo(umo: str) -> bool:
    return ":GroupMessage:" in str(umo or "")
