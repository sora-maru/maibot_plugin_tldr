"""匿名探测公开样例的路由与正文抽取，不调用模型或发送消息。"""
from __future__ import annotations

import argparse
import asyncio
import math
import sys
import time
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import TldrConfig
from tldr_core.errors import TldrError
from tldr_core.extractors import ExtractionRequest
from tldr_core.pipeline import TldrPipeline


SAMPLES = {
    "wechat": "https://mp.weixin.qq.com/s/3i-bOEtM78xKSku5ndqp7Q",
    "bilibili": "https://www.bilibili.com/video/BV1GJ411x7h7",
    "tieba": "https://tieba.baidu.com/p/8651017931",
    "weibo": "https://m.weibo.cn/detail/P5kWdcfDe",
    "nga": "https://bbs.nga.cn/read.php?tid=48184672",
    "xiaoheihe": "https://www.xiaoheihe.cn/app/bbs/link/201399520",
    "github": "https://github.com/python/cpython",
}


async def probe(pipeline: TldrPipeline, name: str) -> int:
    route = pipeline._route(SAMPLES[name], "")
    if route.source_type.value != name:
        raise ValueError("样例路由不匹配")
    content = await pipeline._extractor(route).extract(None, ExtractionRequest(target=route.target))
    if content.source_type != route.source_type or not content.text.strip():
        raise ValueError("正文或来源无效")
    return len(content.text)


async def check(names: list[str], timeout: float) -> int:
    attempt_timeout = max(2, min(8, math.floor(timeout / 3)))
    pipeline = TldrPipeline(TldrConfig(network={"retry_count": 2, "timeout_seconds": attempt_timeout}))
    failures = 0
    print("平台         结果    用时     详情")
    for name in names:
        start = time.monotonic()
        try:
            size = await asyncio.wait_for(probe(pipeline, name), timeout=timeout)
        except asyncio.TimeoutError:
            detail = "超时"
        except TldrError as error:
            detail = f"{error.code.value} / {error.stage or '-'} / {error.status_code or '-'}"
        except Exception as error:
            detail = type(error).__name__
        else:
            print(f"{name:<12} 通过 {time.monotonic() - start:6.2f}s  正文 {size} 字", flush=True)
            continue
        failures += 1
        print(f"{name:<12} 失败 {time.monotonic() - start:6.2f}s  {detail}", flush=True)
    print(f"共 {len(names)} 项，通过 {len(names) - failures} 项，失败 {failures} 项。")
    return int(bool(failures))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", default=",".join(SAMPLES), help="平台名，多个用英文逗号分隔")
    parser.add_argument("--timeout", type=float, default=20, help="每个平台的总超时秒数（默认 20）")
    args = parser.parse_args(argv)
    names = list(dict.fromkeys(item.strip().lower() for item in args.only.split(",")))
    if not all(name in SAMPLES for name in names):
        parser.error("可选平台：" + ",".join(SAMPLES))
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("超时秒数必须为正数")
    return asyncio.run(check(names, args.timeout))


if __name__ == "__main__":
    raise SystemExit(main())
