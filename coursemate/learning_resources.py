"""共享的浏览器课件操作；只浏览现有阅读器，不构造学习记录。"""
import asyncio
from urllib.parse import parse_qs,urlsplit

from .zhihuishu_readers import read_pdf


async def play_media(frame):
    return await frame.locator('video:visible,audio').evaluate_all("""async ns=>{
        const v=ns[0];if(!v||v.ended||!v.paused||v.__coursemateManualHold)return false;
        try{await v.play();return !v.paused}catch{return false}
    }""")


async def tune_media(frame,speed,mute):
    await frame.locator('video,audio').evaluate_all("""(ns,[speed,mute])=>ns.forEach(v=>{
        if(Math.abs(v.playbackRate-speed)>.01)v.playbackRate=speed;
        if(mute){v.muted=true;v.volume=0}
    })""",[speed,mute])


async def read_surface(frame,should_stop):
    if should_stop():return False
    if await frame.locator('#viewerContainer .page[data-page-number],iframe').count():
        if await read_pdf(frame,should_stop):return True
    swiper=frame.locator('.swiper-container')
    if await swiper.count():
        slides=swiper.locator('.swiper-slide:not(.swiper-slide-duplicate)')
        count=await slides.count()
        if not count:return False
        for index in range(count):
            if should_stop():return False
            active=slides.nth(index)
            if count>1 and 'swiper-slide-active' not in (await active.get_attribute('class') or '').split():
                return False
            if not await ready_images(active):return False
            media=active.locator('audio,video')
            if await media.count():
                for _ in range(3*3600):
                    if should_stop():return False
                    if await media.first.evaluate('v=>v.ended'):break
                    await play_media(active)
                    await asyncio.sleep(1)
                else:return False
            await asyncio.sleep(.75)
            if index+1<count:
                nxt=swiper.locator('.swiper-button-next:not(.swiper-button-disabled)')
                if await nxt.count()!=1:return False
                await nxt.click(timeout=3000)
                await slides.nth(index+1).locator('xpath=self::*[contains(@class,"swiper-slide-active")]').wait_for(state='attached',timeout=10000)
        return True
    select=frame.locator('#pagejump select,select#pagejump')
    if await select.count()==1:
        values=await select.locator('option').evaluate_all('ns=>ns.filter(n=>!n.disabled&&n.value).map(n=>n.value)')
        if not values:return False
        url=urlsplit(frame.url)
        timing=parse_qs(url.query).get('timing',['60'])[0] if url.path.startswith('/readsvr/book/mooc') else '0'
        if not timing.isdigit():return False
        seconds=int(timing)
        if seconds and await select.input_value()!=values[0]:
            for _ in range(seconds*4):
                if should_stop():return False
                await asyncio.sleep(.25)
        for value in values:
            if should_stop():return False
            if not seconds or await select.input_value()!=value:
                await select.select_option(value,timeout=3000)
            if await select.input_value()!=value:return False
            await frame.locator('#reader').wait_for(state='visible',timeout=10000)
            if not await ready_images(frame.locator('#reader')):return False
            for _ in range(seconds*4):
                if should_stop():return False
                await asyncio.sleep(.25)
            await asyncio.sleep(1)
        return True
    images=frame.locator('#img.imglook img,img#img.imglook,.doc-page img,.ql-editor img')
    if await images.count():
        seen=set()
        for _ in range(500):
            if should_stop():return False
            sources=tuple(await images.evaluate_all('ns=>ns.map(n=>n.currentSrc||n.src)'))
            if sources in seen:return False
            seen.add(sources)
            for image in await images.all():
                await image.scroll_into_view_if_needed(timeout=3000)
                await image.evaluate('n=>n.decode()')
                if not await image.evaluate('n=>n.complete&&n.naturalWidth>0'):return False
                await asyncio.sleep(.75)
            nxt=frame.locator('.readerPager .next:visible,.page-next:visible,.nextPage:visible,[title="下一页"]:visible')
            if not await nxt.count() or not await nxt.first.is_enabled() or 'disabled' in (await nxt.first.get_attribute('class') or ''):
                return True
            await nxt.first.click(timeout=3000)
            for _ in range(100):
                newer=tuple(await images.evaluate_all('ns=>ns.map(n=>n.currentSrc||n.src)'))
                if newer!=sources:break
                if should_stop():return False
                await asyncio.sleep(.1)
            else:return False
        return False
    text=frame.locator('.ql-editor:visible')
    if await text.count() and (await text.inner_text()).strip():
        await text.scroll_into_view_if_needed(timeout=3000)
        await text.evaluate('n=>n.scrollTop=n.scrollHeight')
        await asyncio.sleep(1)
        return not should_stop()
    return False


async def ready_images(root):
    for image in await root.locator('img').all():
        await image.evaluate('n=>n.decode()')
        if not await image.evaluate('n=>n.complete&&n.naturalWidth>0'):return False
    return True
