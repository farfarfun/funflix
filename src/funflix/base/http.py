"""HTTP 请求的公共约定。

采集器和探针打的都是别人的网页与私有接口，请求头得像个真浏览器。
User-Agent 曾经在五个文件里各抄了一份 —— 等哪天这个版本号旧到被风控盯上，
那就是五处一起改，漏一处就只有那一个源在莫名其妙地失败。
"""

from __future__ import annotations

import random

#: 现代桌面浏览器 User-Agent 池，探针和采集器按请求随机轮换，降低固定指纹被风控的概率。
UA_POOL: tuple[str, ...] = (
    (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
    ),
    (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
    ),
    (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36"
    ),
    (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36 Edg/133.0.0.0"
    ),
    (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/18.3 Safari/605.1.15"
    ),
)

#: 统一的默认浏览器 User-Agent（保持向后兼容）。
DEFAULT_UA = UA_POOL[0]


def random_ua() -> str:
    """从现代浏览器池里随机取一条 User-Agent。"""
    return random.choice(UA_POOL)


def json_headers(referer: str) -> dict[str, str]:
    """打 JSON 私有接口用的请求头。

    `Referer` 必须给对：这些接口大多会校验来源页，缺了会被直接拒掉，
    而拒掉的响应看起来跟"分享失效"很像 —— 正是最该避免的误判。
    """
    return {
        "User-Agent": random_ua(),
        "Content-Type": "application/json",
        "Referer": referer,
    }
