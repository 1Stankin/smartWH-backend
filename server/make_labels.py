"""Печатает этикетки товаров (EAN-13 + QR) и QR-коды ячеек в labels.html."""
from __future__ import annotations

import base64
import json
import pathlib
import re

import barcode
import qrcode
import qrcode.image.svg
from barcode.writer import SVGWriter

BASE = pathlib.Path(__file__).resolve().parent
SEED = BASE / "seed.json"
OUT = BASE / "labels.html"

XML_HEAD = re.compile(r"<\?xml[^>]*\?>|<!DOCTYPE[^>]*>", re.IGNORECASE)


def clean(svg: str) -> str:
    return XML_HEAD.sub("", svg).strip()


def ean_svg(code: str) -> str:
    writer = SVGWriter()
    ean = barcode.get("ean13", code, writer=writer)
    raw = ean.render(
        writer_options={
            "module_height": 12.0,
            "font_size": 7,
            "text_distance": 2.5,
            "quiet_zone": 2.0,
            "background": "white",
            "foreground": "black",
        }
    )
    return clean(raw.decode("utf-8"))


def qr_svg(data: str) -> str:
    image = qrcode.make(data, image_factory=qrcode.image.svg.SvgPathImage)
    result = image.to_string()
    text = result.decode("utf-8") if isinstance(result, bytes) else result
    return clean(text)


def build_html(products: list[dict], cells: list[dict]) -> str:
    product_cards = []
    for product in products:
        product_cards.append(
            f"""<div class="label">
  <div class="name">{product['name']}</div>
  <div class="sku">{product['sku']}</div>
  <div class="codes">
    <div class="ean">{ean_svg(product['barcode'])}</div>
    <div class="qr">{qr_svg(product['barcode'])}</div>
  </div>
  <div class="code">{product['barcode']}</div>
</div>"""
        )

    cell_cards = []
    for cell in cells:
        cell_cards.append(
            f"""<div class="cell">
  <div class="qr">{qr_svg(cell['address'])}</div>
  <div class="addr">{cell['address']}</div>
</div>"""
        )

    return f"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<title>Этикетки WMS HIH 2026</title>
<style>
  * {{ box-sizing: border-box; }}
  body {{ font-family: "Segoe UI", Arial, sans-serif; margin: 24px; background: #fff; color: #111; }}
  h1 {{ font-size: 20px; margin: 0 0 6px; }}
  h2 {{ font-size: 15px; margin: 28px 0 12px; color: #444; text-transform: uppercase; letter-spacing: .04em; }}
  .hint {{ font-size: 12px; color: #666; margin-bottom: 18px; }}
  .grid {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; }}
  .label {{ border: 1px dashed #999; border-radius: 6px; padding: 10px; text-align: center;
            display: flex; flex-direction: column; align-items: center; gap: 6px; }}
  .name {{ font-size: 13px; font-weight: 600; line-height: 1.2; min-height: 32px;
           display: flex; align-items: center; }}
  .sku {{ font-size: 11px; color: #666; }}
  .codes {{ display: flex; align-items: center; gap: 8px; }}
  .ean svg {{ height: 54px; width: auto; }}
  .qr svg {{ height: 54px; width: 54px; }}
  .code {{ font-family: Consolas, monospace; font-size: 11px; letter-spacing: .08em; }}
  .cells {{ display: grid; grid-template-columns: repeat(6, 1fr); gap: 8px; }}
  .cell {{ border: 1px dashed #999; border-radius: 6px; padding: 8px; text-align: center; }}
  .cell .qr svg {{ height: 60px; width: 60px; }}
  .addr {{ font-size: 12px; font-weight: 600; margin-top: 4px; }}
  @media print {{
    body {{ margin: 8mm; }}
    h1, .hint {{ display: none; }}
    h2 {{ margin-top: 0; }}
    .grid {{ page-break-after: always; }}
  }}
</style>
</head>
<body>
<h1>Этикетки склада</h1>
<div class="hint">Печать: Ctrl+P, масштаб 100%, поля минимальные. Штрихкод — EAN-13, QR дублирует тот же код.</div>

<h2>Товары — {len(products)}</h2>
<div class="grid">
{''.join(product_cards)}
</div>

<h2>Ячейки — {len(cells)}</h2>
<div class="cells">
{''.join(cell_cards)}
</div>
</body>
</html>
"""


def main() -> None:
    data = json.loads(SEED.read_text(encoding="utf-8"))
    html = build_html(data["products"], data["cells"])
    OUT.write_text(html, encoding="utf-8")
    size = OUT.stat().st_size / 1024
    print(f"labels.html: {len(data['products'])} товаров, {len(data['cells'])} ячеек, {size:.0f} КБ")


if __name__ == "__main__":
    main()
