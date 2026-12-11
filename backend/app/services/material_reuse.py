"""生成前素材复用检查（V1.1）：向 material-hub 查询是否可以复用已有素材。

设计原则是 fail-open：任何异常（未配置 / 超时 / 连不上 / 响应不合法）都只记 warning，
返回 None，让调用方继续走原来的 provider 生成流程，绝不因为复用服务不可用而阻塞出图。

协议：POST {MATERIAL_HUB_URL}/api/v1/reuse/check
      body {"prompt": ..., "kind": ..., "min_score": 0.35}
      hit=true 时读取 asset_url / image_url / video_url 与 score。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import httpx

from app.config import settings

logger = logging.getLogger("app.material_reuse")

#: 素材相似度阈值：低于该分数视为不复用（与设计文档一致）
REUSE_MIN_SCORE = 0.35
REUSE_CHECK_PATH = "/api/v1/reuse/check"


@dataclass
class ReuseHit:
    """复用命中的素材信息。"""

    asset_url: str
    score: float


def _as_float(value: object) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def _extract_hit(payload: object) -> ReuseHit | None:
    """兼容直出与 {"data": {...}} 两种响应结构，提取命中素材。"""
    if not isinstance(payload, dict):
        return None
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    if not isinstance(data, dict) or not data.get("hit"):
        return None
    material = data.get("material") if isinstance(data.get("material"), dict) else data
    url = str(
        material.get("asset_url")
        or material.get("image_url")
        or material.get("video_url")
        or ""
    ).strip()
    if not url:
        logger.warning("素材复用服务返回 hit 但缺少素材地址，按未命中处理")
        return None
    return ReuseHit(asset_url=url, score=_as_float(material.get("score")))


def check_reuse(*, prompt: str, kind: str) -> ReuseHit | None:
    """查询素材复用；未启用 / 未命中 / 异常统一返回 None（fail-open）。"""
    base_url = (settings.material_hub_url or "").strip().rstrip("/")
    if not base_url:
        return None
    timeout = max(0.05, settings.material_hub_timeout_ms / 1000)
    try:
        with httpx.Client(timeout=timeout) as client:
            response = client.post(
                f"{base_url}{REUSE_CHECK_PATH}",
                json={"prompt": prompt, "kind": kind, "min_score": REUSE_MIN_SCORE},
            )
            response.raise_for_status()
            payload = response.json()
    except Exception as exc:  # noqa: BLE001 - 复用检查不允许影响主流程
        logger.warning("素材复用检查失败，降级为直接生成：%s", exc)
        return None
    hit = _extract_hit(payload)
    if hit is None:
        logger.info("素材复用未命中：kind=%s", kind)
        return None
    logger.info("素材复用命中：score=%.3f url=%s", hit.score, hit.asset_url)
    return hit
