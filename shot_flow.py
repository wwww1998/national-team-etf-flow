# -*- coding: utf-8 -*-
"""
把走势图页面(etf-flow-broad.html)按 3 倍像素截成高清 PNG, 供每日定时产出图片。

用法: python shot_flow.py [源html] [输出png]
依赖: pip install playwright && python -m playwright install chromium
"""
import os
import sys

OUT_DIR = os.path.dirname(os.path.abspath(__file__))
SRC = sys.argv[1] if len(sys.argv) > 1 else os.path.join(OUT_DIR, "etf-flow-broad.html")
DST = sys.argv[2] if len(sys.argv) > 2 else os.path.join(OUT_DIR, "flow-chart-broad.png")
SCALE = 3  # 3 倍像素密度(高清)


def main():
    from playwright.sync_api import sync_playwright

    url = "file:///" + os.path.abspath(SRC).replace("\\", "/")
    with sync_playwright() as p:
        # 优先用 playwright 自带 chromium; 本机没装则退回系统 Edge / Chrome
        browser = None
        for kw in ({}, {"channel": "msedge"}, {"channel": "chrome"}):
            try:
                browser = p.chromium.launch(**kw)
                break
            except Exception:
                continue
        if browser is None:
            raise SystemExit("未找到可用浏览器: 请先运行 python -m playwright install chromium")
        page = browser.new_page(viewport={"width": 940, "height": 1200},
                                device_scale_factor=SCALE)
        page.goto(url, wait_until="load")
        page.wait_for_selector("svg#cv")
        page.wait_for_timeout(800)      # 等 JS 按数据重绘完成
        # 只截实际内容(去掉页面底部空白)
        box = page.evaluate("""() => {
            const w = document.querySelector('.wrap');
            const r = w.getBoundingClientRect();
            return {w: Math.ceil(r.right), h: Math.ceil(r.bottom)};
        }""")
        page.screenshot(path=DST, clip={"x": 0, "y": 0,
                                        "width": box["w"], "height": box["h"]})
        browser.close()
    print("已生成 %s (%.2f MB)" % (DST, os.path.getsize(DST) / 1048576.0), flush=True)


if __name__ == "__main__":
    main()
