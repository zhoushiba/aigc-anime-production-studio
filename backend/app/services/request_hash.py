"""生成请求哈希（V1.1）：没有显式幂等键时，用请求内容生成稳定的幂等键。

公式固定为 sha256(kind|prompt|negative_prompt|seed|model|size)，便于跨进程 / 跨实例复现：
同一个请求重复提交时命中同一条 generation_requests 记录，直接返回原任务。

注意：seed 未显式指定时按 0 参与哈希（真实 seed 才随机），否则「同一请求」永远无法去重；
params 仅 size 参与哈希（与设计文档公式保持一致），其余参数变化不会命中幂等。
"""

from __future__ import annotations

import hashlib
from typing import Any


def build_request_hash(
    *,
    kind: str,
    prompt: str,
    negative_prompt: str = "",
    seed: int | None = None,
    model: str = "",
    size: Any = None,
) -> str:
    """按固定公式生成 64 位十六进制请求哈希。"""
    raw = "|".join(
        [
            str(kind or "").strip().lower(),
            str(prompt or "").strip(),
            str(negative_prompt or "").strip(),
            str(int(seed or 0)),
            str(model or "").strip().lower(),
            str(size or "").strip(),
        ]
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()
