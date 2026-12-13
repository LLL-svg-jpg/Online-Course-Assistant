"""共享的浏览器课件操作；只浏览现有阅读器，不构造学习记录。"""
import asyncio
import re
from urllib.parse import parse_qs,urlsplit

from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from .logger import Logger
from .zhihuishu_readers import read_pdf

logger = Logger()


async def play_media(frame):
    return await frame.locator('video:visible,audio').evaluate_all("""async ns=>{
        const v=ns[0];if(!v||v.error||v.ended||!v.paused||v.__coursemateManualHold)return false;
        try{await v.play();return !v.paused}catch{return false}
    }""")


async def media_status(media):
    return await media.evaluate_all("ns=>[ns[0]?.ended ?? false, ns[0]?.error?.code ?? 0]")


# 只恢复由本程序改变的媒体状态，用户在静音期间调过的音量优先。
MEDIA_MUTE = """(v,mute)=>{
    if(mute){
        v.__coursemateSound ??= [v.muted,v.volume];
        v.muted=true;
        v.volume=0;
    }else if(v.__coursemateSound){
        const [muted,volume]=v.__coursemateSound;
        if(v.muted && v.volume===0){v.volume=volume;v.muted=muted}
        delete v.__coursemateSound;
    }
}"""


async def set_media_mute(media,mute):
    await media.evaluate_all("""(nodes,mute)=>{
        window.__coursemateMute=mute;
        nodes.forEach(v=>("""+MEDIA_MUTE+""")(v,mute));
    }""",mute)


async def tune_media(frame,speed,mute):
    media=frame.locator('video,audio')
    await set_media_mute(media,mute)
    await media.evaluate_all("""(ns,speed)=>ns.forEach(v=>{
        if(Math.abs(v.playbackRate-speed)>.01)v.playbackRate=speed;
    })""",speed)


async def read_surface(frame,should_stop):
    if should_stop():return False
    if urlsplit(frame.url).path.startswith('/n/readsvr/book/mooc/') or await frame.locator('#Readweb .duxiuimg input.Jimg[type="image"]').count():
        return await read_duxiu_book(frame,should_stop)
    if await frame.locator('#wpsView:visible').count():
        return await read_wps_pdf(frame,should_stop)
    if await frame.locator('#panView').count():
        if await read_ananas_pdf(frame,should_stop):return True
        if should_stop():return False
        other=frame.locator('.otherOpenIcon:visible')
        if await other.count()!=1:return False
        await other.click(timeout=3000)
        read=await read_wps_pdf(frame,should_stop)
        if not read and not should_stop() and await frame.locator('#wpsView:visible').count():
            if await other.count()==1:await other.click(timeout=3000)
        return read
    if urlsplit(frame.url).path.startswith(('/ananas/modules/innerbook/','/ananas/modules/read/')):
        return await read_embedded_book(frame,should_stop)
    if await frame.locator('#viewerContainer .page[data-page-number],iframe').count():
        if await read_pdf(frame,should_stop):return True
    swiper=frame.locator('.swiper-container')
    if await swiper.count():
        slides=swiper.locator('.swiper-slide:not(.swiper-slide-duplicate)')
        count=await slides.count()
        if not count:return False
        current=0
        if count>1:
            indices=await slides.evaluate_all("nodes => nodes.flatMap((n,i) => n.classList.contains('swiper-slide-active') ? [i] : [])")
            if len(indices)!=1:return False
            current=indices[0]
        for index in range(current,count):
            if should_stop():return False
            active=slides.nth(index)
            if count>1 and 'swiper-slide-active' not in (await active.get_attribute('class') or '').split():
                return False
            if not await ready_images(active,should_stop):return False
            media=active.locator('audio,video')
            if await media.count():
                for _ in range(3*3600):
                    if should_stop():return False
                    ended,error=await media_status(media)
                    if error:
                        logger.warn(f'课件中的媒体无法播放（浏览器错误码 {error}）。')
                        return False
                    if ended:break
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
            if not await ready_images(frame.locator('#reader'),should_stop):return False
            for _ in range(seconds*4):
                if should_stop():return False
                await asyncio.sleep(.25)
            await asyncio.sleep(1)
        return True
    images=frame.locator('#img.imglook img,img#img.imglook,.doc-page img,.ql-editor img,.ans-cc img')
    if await images.count():
        seen=set()
        for _ in range(500):
            if should_stop():return False
            sources=tuple(await images.evaluate_all('ns=>ns.map(n=>n.currentSrc||n.src)'))
            if sources in seen:return False
            seen.add(sources)
            for image in await images.all():
                if not await image.is_visible():continue
                await image.scroll_into_view_if_needed(timeout=3000)
                if not await ready_image(image,should_stop):return False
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


async def ready_image(image,should_stop):
    # decode() 会一直等未结束的请求，轮询加载状态才能响应停止。
    for _ in range(150):
        if should_stop():return False
        complete,width=await image.evaluate('n=>[n.complete,n.naturalWidth]')
        if complete:return width>0
        await asyncio.sleep(.1)
    return False


async def ready_images(root,should_stop):
    for image in await root.locator('img').all():
        if not await image.is_visible():continue
        if not await ready_image(image,should_stop):return False
    return True


async def read_ananas_pdf(frame,should_stop):
    handle=await frame.locator('#panView').element_handle()
    document=await handle.content_frame()
    await handle.dispose()
    if document is None:return False
    await document.wait_for_load_state('domcontentloaded',timeout=10000)
    pages=document.locator('li[id^="anchor"] img,img[src*="/thumb/"]')
    # 图片在阅读器内部懒加载，等待正文，不能把外层工具栏图标当作课件。
    for _ in range(100):
        if should_stop():return False
        if await pages.count():break
        await asyncio.sleep(.1)
    else:return False
    index=0
    while True:
        if should_stop():return False
        count=await pages.count()
        if index>=count:return index>0
        image=pages.nth(index)
        if not await image.is_visible():return False
        await image.evaluate("n=>n.scrollIntoView({block:'start',inline:'nearest'})")
        if not await ready_image(image,should_stop):return False
        await asyncio.sleep(.5)
        await image.evaluate("n=>n.scrollIntoView({block:'end',inline:'nearest'})")
        await asyncio.sleep(.5)
        index+=1


async def read_wps_pdf(frame,should_stop):
    document=frame
    try:
        for selector in ('#wpsView','#office-iframe'):
            node=document.locator(selector)
            if not await wait_reader_visible(node,should_stop):return False
            handle=await node.element_handle(timeout=10000)
            document=await handle.content_frame()
            await handle.dispose()
            if document is None:return False
        number=document.locator('.goto-page-input input.kd-input-inner-align-center')
        if not await wait_reader_visible(number,should_stop):return False
        match=re.fullmatch(r'(\d+)/(\d+)',await number.input_value())
        if not match:return False
        current,total=map(int,match.groups())
        if not 1<=current<=total:return False
        if should_stop():return False
        if current!=1:
            await document.locator('.pageRedirection button:has(i.kd-icon-arrow_left_double)').click(timeout=3000)
        for page_number in range(1,total+1):
            if should_stop():return False
            page=document.locator(f'.page-content-container[data-id="{page_number-1}"]')
            if not await wait_reader_visible(page,should_stop):return False
            for position in ('start','end'):
                await page.evaluate('(n,position)=>n.scrollIntoView({block:position})',position)
                for _ in range(100):
                    if should_stop():return False
                    loaded=await page.locator('canvas.pdf-tile:visible').evaluate_all("ns=>ns.length>0&&ns.every(n=>n.width>0&&n.height>0&&n.classList.contains('img-loaded')&&n.classList.contains('loaded'))")
                    if await number.input_value()==f'{page_number}/{total}' and loaded:break
                    await asyncio.sleep(.1)
                else:return False
                await asyncio.sleep(.5)
            if page_number<total:
                nxt=document.locator('.pageRedirection button:has(i.kd-icon-arrow_right_l_two)')
                if not await nxt.is_enabled():return False
                await nxt.click(timeout=3000)
        return not should_stop()
    except PlaywrightTimeoutError:return False


async def wait_reader_visible(node,should_stop):
    for _ in range(100):
        if should_stop():return False
        if await node.is_visible():return True
        await asyncio.sleep(.1)
    return False


async def read_duxiu_book(frame,should_stop):
    query=parse_qs(urlsplit(frame.url).query)
    timing=query.get('timing',['0'])[0]
    if query.get('view')!=['4'] or not timing.isdigit():return False
    seconds=int(timing)
    select=frame.locator('select#pagejump')
    page_input=frame.locator('#goPageInput')
    sections=await select.locator('option').evaluate_all('ns=>ns.filter(n=>!n.disabled).map(n=>n.value)')
    images=frame.locator('#Readweb .duxiuimg input.Jimg[type="image"]')
    for _ in range(150):
        if should_stop():return False
        records=await images.evaluate_all('ns=>ns.map((n,i)=>({index:i,name:n.getAttribute("jpgname"),z:Number(n.closest(".duxiuimg").style.zIndex)}))')
        if records:break
        await asyncio.sleep(.1)
    else:return False
    prefixes=('cov','bok','leg','fow','!','','att','cov')
    positions={}
    for section in sections:
        if not section.isdigit() or int(section)>=len(prefixes):return False
        part=int(section);prefix=prefixes[part]
        for record in records:
            match=re.fullmatch(re.escape(prefix)+r'(\d+)',record['name'] or '')
            if match:
                number=int(match[1])
                if record['z']==part*1000+number:positions[(part,number)]=record['index']
    if not positions:return False
    last=max(positions)
    seen=set()
    while True:
        if should_stop():return False
        section=await select.input_value();number=await page_input.input_value()
        if not section.isdigit() or not number.isdigit():return False
        position=(int(section),int(number))
        if position not in positions or position in seen:return False
        image=images.nth(positions[position])
        await image.scroll_into_view_if_needed(timeout=3000)
        panel=image.locator('xpath=ancestor::*[contains(concat(" ",normalize-space(@class)," ")," duxiuimg ")][1]')
        for _ in range(150):
            if should_stop():return False
            src=await image.get_attribute('src') or ''
            if src and not urlsplit(src).path.endswith('/images/dot.gif') and not await panel.locator('.J_Msg:visible').count():break
            await asyncio.sleep(.1)
        else:return False
        for _ in range(seconds*4):
            if should_stop():return False
            await asyncio.sleep(.25)
        await asyncio.sleep(.75)
        seen.add(position)
        if position==last:return True
        await frame.locator('#memu2').click(timeout=3000)
        for _ in range(100):
            if should_stop():return False
            if (await select.input_value(),await page_input.input_value())!=(section,number):break
            await asyncio.sleep(.1)
        else:return False


async def read_embedded_book(frame,should_stop):
    for _ in range(100):
        if should_stop():return False
        for node in await frame.locator('iframe[name="bookifame"],iframe#frame_content').all():
            handle=await node.element_handle()
            child=await handle.content_frame()
            await handle.dispose()
            if child is not None and await child.locator('#reader,#pagejump,.swiper-container,#viewerContainer .page[data-page-number]').count():
                return await read_surface(child,should_stop)
        await asyncio.sleep(.1)
    return False


async def read_book_preview(frame,should_stop):
    if should_stop():return False
    iframe=frame.locator('iframe[name="bookifame"]')
    if await iframe.count()!=1:return False
    src=await iframe.evaluate('n=>n.src')
    url=urlsplit(src)
    if url.scheme not in ('http','https') or url.hostname not in ('resapi.chaoxing.com','readsvr-fanya.sslibrary.com'):return False
    preview=await frame.page.context.new_page()
    try:
        await preview.goto(src,wait_until='domcontentloaded',timeout=15000)
    except PlaywrightTimeoutError:return False
    await preview.bring_to_front()
    read=await read_surface(preview.main_frame,should_stop)
    if read:await preview.close()
    return read
