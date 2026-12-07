"""Shared turn-coordination vocabulary: review lifetime, audit enums and the error type.

The coordinator mixins import these from here so none of them needs
``hakimi.bridge.turn_coordinator`` at import time; that module re-exports them.
"""


# Internal reflections are bounded background work, never a 10-minute primary
# turn.  The native agent additionally uses a <=180s generate timeout.
INTERNAL_REVIEW_TTL_SECONDS = 190
_AUDIT_OUTCOMES = frozenset({"replied", "no_reply", "expired", "fallback_timeout",
                            "fallback_failed", "fallback_error", "review_failed", "written", "superseded", "other"})
_AUDIT_WAKE_MODES = frozenset({"即时唤醒(被@/私聊)", "随机时间窗窥屏",
                              "低频尝试参与", "冷场主动抛话题", "上下文积累判断", "相关话题续聊", "被@后监听窗口",
                              "个人记忆反思"})
_AUDIT_TAKEOVERS = frozenset({"primary_grace_expired", "primary_timeout", "primary_stalled",
                             "primary_hard_timeout", "operator_mode_dsh", "group_hourly_limit",
                             "reported:other",
                             *("reported:" + reason for reason in
                               ("quota", "auth", "model_error", "unavailable", "prompt_render_error",
                                "vertex_budget", "gateway_unavailable"))})


class CoordinatorError(RuntimeError):
    pass
