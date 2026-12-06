"""图片转录：多模态模型读图 → 可计算文本，并把原图落盘成 artifact。

对应 TS 的 `src/vision/extract.ts`。保留原图是硬要求（错题本优先显示截图）。
"""

from __future__ import annotations

import base64
import hashlib
import re
import time
from pathlib import Path

DATA_URL_RE = re.compile(r"^data:image/(png|jpe?g|webp|gif);base64,([A-Za-z0-9+/=]+)$")

EXTRACT_PROMPT = """你是把题目图片转成"可计算文本"的转录员。只转录，绝对不要解题。

输出要求：
1. 按原顺序完整抄录图片中的文字，不要概括、不要省略。
2. 所有数学/物理公式必须用 LaTeX 写出，行内用 $...$，独立成行用 $$...$$。
   上下标、矢量、积分号、矩阵都要还原，不要保留图片形式。
3. 图（光路图、受力分析图、电路图、波形图、几何示意图、坐标轴）用如下格式标注：
   【图：详细描述】
   描述必须包含四件事：
   (a) 图中有哪些对象（几次透/反射、哪几个点、哪几个元件）
   (b) 几何关系与角度、长度标注的值与单位
   (c) 坐标轴、正方向、参考面、入射/出射方向
   (d) 哪些量是已知的、哪些量待求
4. 如果图片是表格，转成 Markdown 表格。
5. 若图片模糊导致某处无法辨认，用 【不确定：xxx】 标出，不要猜。
6. 不要输出任何解题思路、答案或评价。

现在开始转录。"""


def parse_data_url(data_url: str) -> tuple[str, bytes]:
    m = DATA_URL_RE.match(data_url.strip())
    if not m:
        raise ValueError("图片格式不支持，请用 png / jpg / webp")
    mime = "image/jpeg" if m.group(1) == "jpg" else f"image/{m.group(1)}"
    buf = base64.b64decode(m.group(2))
    if not buf:
        raise ValueError("图片为空")
    if len(buf) > 8 * 1024 * 1024:
        raise ValueError("图片超过 8MB，请压缩后重试")
    return mime, buf


def uploads_dir(store) -> Path:
    return Path(store.path).parent / "uploads"


def save_image_artifact(store, data_url: str, kind: str = "mistake") -> int:
    mime, buf = parse_data_url(data_url)
    d = uploads_dir(store)
    d.mkdir(parents=True, exist_ok=True)
    sha = hashlib.sha256(buf).hexdigest()
    ext = "jpg" if mime == "image/jpeg" else mime.split("/")[1]
    name = f"{kind}-{sha[:12]}.{ext}"
    full = d / name
    if not full.exists():
        full.write_bytes(buf)
    row = store.one("SELECT id FROM artifact WHERE sha256 = ? LIMIT 1", (sha,))
    if row:
        return int(row["id"])
    return store.x(
        "INSERT INTO artifact (kind, filename, path, sha256, bytes, parsed) VALUES (?,?,?,?,?,1)",
        ("image", name, str(full), sha, len(buf)),
    )


def extract_image(client, store, data_url: str, kind: str = "question") -> dict:
    t0 = time.time()
    artifact_id = save_image_artifact(store, data_url, kind)
    cfg = client.config("vision")
    text = client.chat(
        "vision",
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": EXTRACT_PROMPT},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            }
        ],
        max_tokens=3000,
        temperature=0,
    ).strip()
    if not text:
        raise ValueError("识别结果为空，换一张更清晰的图试试")
    store.event(
        "image_extract",
        ref_type="artifact",
        ref_id=artifact_id,
        payload={"kind": kind, "chars": len(text), "ms": int((time.time() - t0) * 1000)},
    )
    return {
        "text": text,
        "model": cfg.model,
        "ms": int((time.time() - t0) * 1000),
        "artifactId": artifact_id,
    }
