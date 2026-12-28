"""统一徽章词表（工作台第5批一致性，2026-12-28）。

全站状态徽章只用六种语气（tone），颜色由 style.css 的
.badge-tone-* / .status-* 定义（苹果风色板）；文案以各模型既有
标签为准（报价 QUOTE_STATUS_LABELS、商机阶段中文值），本模块只
负责 key -> tone 的唯一映射，模板宏 partials/_badges.html 与此处
保持同一词表，新增状态先加到这里再用，禁止页面自创颜色类。
"""

# tone -> 语义（颜色见 style.css 苹果风层 .badge-tone-*）
TONES = {
    "neutral": "草稿/未开始/已关闭等中性状态",
    "info": "进行中/已发送/待处理（苹果蓝）",
    "ok": "成功/成交/已接受/已完成（苹果绿）",
    "warn": "临期/待审/需注意（苹果橙）",
    "danger": "拒绝/丢单/逾期/失败（苹果红）",
    "accent": "强调/未读（实心苹果蓝）",
}

QUOTE_TONES = {
    "draft": "neutral",
    "sent": "info",
    "viewed": "info",
    "accepted": "ok",
    "rejected": "danger",
    "expired": "warn",
}

# 商机阶段（OpportunityStage 中文值）-> tone
STAGE_TONES = {
    "询盘": "neutral",
    "已确认": "info",
    "报价已发": "info",
    "样品已发": "warn",
    "谈判": "warn",
    "成交": "ok",
    "丢单": "danger",
}

# 获客候选状态 -> tone（与 acquisition 列表既有 status-pill 对齐）
CANDIDATE_TONES = {
    "pending": "warn",
    "approved": "ok",
    "imported": "info",
    "rejected": "danger",
    "duplicate": "neutral",
}

# 通用任务/待办状态
TASK_TONES = {
    "open": "info",
    "done": "ok",
    "overdue": "danger",
}

VOCAB = {
    "quote": QUOTE_TONES,
    "stage": STAGE_TONES,
    "candidate": CANDIDATE_TONES,
    "task": TASK_TONES,
}


def badge_tone(kind: str, key: str) -> str:
    """key 在词表内返回其 tone，未知状态一律 neutral（不自创色）。"""
    return VOCAB.get(kind, {}).get(str(key), "neutral")


def badge_class(kind: str, key: str) -> str:
    return f"badge badge-tone-{badge_tone(kind, key)}"
