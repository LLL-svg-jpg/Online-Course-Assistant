"""复用浏览器内现有 PDF.js 阅读器，不打包额外 Office/PDF 引擎。"""
import asyncio
import re


async def read_pdf(page, should_stop):
    if not await page.locator('iframe').count() and not await page.locator('#viewerContainer').count():
        return False
    frames = page.frames if hasattr(page,'frames') else [page]+page.child_frames
    for frame in frames:
        await frame.wait_for_load_state('domcontentloaded', timeout=10000)
        pages = frame.locator('#viewerContainer .page[data-page-number]')
        if not await pages.count():
            continue
        total = frame.locator('#numPages')
        text = (await total.inner_text()).strip().lstrip('/').strip() if await total.count() else ''
        number = re.search(r'\d+', text)
        expected = int(number[0]) if number else await pages.count()
        for number in range(1, expected + 1):
            if should_stop():
                return False
            row = frame.locator(f'#viewerContainer .page[data-page-number="{number}"]')
            await row.scroll_into_view_if_needed(timeout=3000)
            canvas = row.locator('canvas').first
            await canvas.wait_for(state='visible', timeout=10000)
            if not await canvas.evaluate('n=>n.width>0&&n.height>0'):
                return False
            await asyncio.sleep(.5)
        return not should_stop()
    return False
