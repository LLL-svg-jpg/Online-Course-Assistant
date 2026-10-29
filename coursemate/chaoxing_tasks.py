"""学习通章节内按任务容器逐项学习，不以任意一个任务完成代替整章完成。"""
import asyncio
import json
import re
from urllib.parse import urlsplit

from .learning_resources import play_media,read_surface
from .logger import Logger

logger=Logger()


def reading_url(url):
    parsed=urlsplit(url);host=parsed.hostname or ''
    return (host=='chaoxing.com' or host.endswith('.chaoxing.com')) and bool(
        re.fullmatch(r'/(?:ztnodedetailcontroller/visitnodedetail|(?:mooc-ans/)?course/\d+\.html|mooc-ans/zt/portal)/?',parsed.path))


async def read_course(adapter,page,clock,config,should_stop):
    if should_stop():return 'unconfirmed'
    if urlsplit(page.url).path.rstrip('/')!='/ztnodedetailcontroller/visitnodedetail':
        first=page.locator('.course_section .chapterText:visible').first
        if not await first.count():return 'unconfirmed'
        await first.click(timeout=3000)
        await page.wait_for_url('**/ztnodedetailcontroller/visitnodedetail**',timeout=15000)
    seen=set()
    while reading_url(page.url) and page.url not in seen:
        seen.add(page.url)
        if not (await page.locator('body').inner_text()).strip():return 'unconfirmed'
        for _ in range(500):
            if should_stop():return 'unconfirmed'
            if config.limit_max_minutes and clock.reached(config.limit_max_minutes):return 'limit'
            await page.evaluate('window.scrollBy(0,window.innerHeight*.8)')
            await asyncio.sleep(1)
            if await page.evaluate('window.scrollY+window.innerHeight>=document.documentElement.scrollHeight-2'):break
        else:return 'unconfirmed'
        nxt=page.locator('.nodeItem.r i:visible')
        if not await nxt.count():
            adapter._read_done=True
            logger.info('已浏览到此阅读序列末页；积分和阅读时长以平台后续统计为准。')
            return 'finished'
        if should_stop():return 'unconfirmed'
        previous=page.url
        await nxt.click(timeout=3000)
        await page.wait_for_url(lambda url:url!=previous,timeout=15000)
        await page.wait_for_load_state('domcontentloaded')
    return 'unconfirmed'


async def study_chapter(adapter,page,lesson,clock,config,provider,cache,should_stop):
    from .course_work import run_work

    if should_stop():return 'unconfirmed'
    if not lesson.key or await adapter.active_lesson_key(page)!=lesson.key:
        await lesson.handle.click(timeout=5000)
    await adapter.prepare_page(page)
    for _ in range(150):
        tasks=await chapter_tasks(page)
        if tasks or await adapter.detect_chapter_test(page):break
        if should_stop():return 'unconfirmed'
        await asyncio.sleep(.1)
    else:return 'unconfirmed'
    if not tasks:
        if not config.answer_enabled:return 'unconfirmed'
        if not await run_work(page,config,provider,cache if config.answer_cache else None,should_stop,clock=clock):return 'unconfirmed'
        return 'finished' if await adapter.chapter_completed(page,lesson) else 'unconfirmed'
    tabs=page.locator('#prev_tab li:visible,.prev_ul li:visible')
    tab_count=await tabs.count()
    # 每个卡片页都有独立iframe集合，切换后重读，避免只处理“视频”标签。
    for tab_index in range(max(1,tab_count)):
        if should_stop():return 'unconfirmed'
        if tab_count and 'active' not in (await tabs.nth(tab_index).get_attribute('class') or '').split():
            before=[t['id'] for t in await chapter_tasks(page)]
            await tabs.nth(tab_index).click(timeout=3000)
            for _ in range(150):
                if should_stop():return 'unconfirmed'
                current=await chapter_tasks(page)
                if current and [t['id'] for t in current]!=before or await adapter.detect_chapter_test(page):break
                await asyncio.sleep(.1)
            else:return 'unconfirmed'
        tasks=await chapter_tasks(page)
        if not tasks and await adapter.detect_chapter_test(page):
            if not config.answer_enabled:return 'unconfirmed'
            if not await run_work(page,config,provider,cache if config.answer_cache else None,should_stop,clock=clock):return 'unconfirmed'
            continue
        for task in tasks:
            if should_stop():return 'unconfirmed'
            if config.limit_max_minutes and clock.reached(config.limit_max_minutes):return 'limit'
            if await task['box'].evaluate("n=>n.classList.contains('ans-job-finished')"):continue
            adapter._resource_frame=task['frame'];adapter._resource_box=task['box']
            try:
                frame=task['frame']
                if await frame.locator('.TiMu:visible,.questionLi:visible').count():
                    if not config.answer_enabled or not await run_work(frame,config,provider,cache if config.answer_cache else None,should_stop,clock=clock):return 'unconfirmed'
                elif await frame.locator('.swiper-container').count():
                    if not await read_surface(frame,lambda:should_stop() or clock.reached(config.limit_max_minutes)):return 'limit' if clock.reached(config.limit_max_minutes) else 'unconfirmed'
                elif await frame.locator('video,audio').count():
                    for _ in range(3*3600):
                        if should_stop():return 'unconfirmed'
                        if config.limit_max_minutes and clock.reached(config.limit_max_minutes):return 'limit'
                        if await task['box'].evaluate("n=>n.classList.contains('ans-job-finished')"):break
                        if await frame.locator('video,audio').first.evaluate('v=>v.ended'):break
                        if not await adapter.detect_question(page) and not await adapter.detect_captcha(page):
                            await play_media(frame)
                        await asyncio.sleep(.5)
                    else:return 'unconfirmed'
                elif not await read_surface(frame,lambda:should_stop() or clock.reached(config.limit_max_minutes)):
                    if clock.reached(config.limit_max_minutes):return 'limit'
                    logger.warn('此学习通任务尚未出现已识别的普通阅读器，保留页面。')
                    return 'unconfirmed'
                for _ in range(150):
                    if should_stop():return 'unconfirmed'
                    if await task['box'].evaluate("n=>n.classList.contains('ans-job-finished')"):break
                    await asyncio.sleep(.1)
                else:
                    logger.warn('学习通资源已展示，但对应任务点尚未确认完成，保留页面。')
                    return 'unconfirmed'
            finally:
                adapter._resource_frame=None;adapter._resource_box=None
    return 'finished' if await adapter.chapter_completed(page,lesson) else 'unconfirmed'


async def chapter_tasks(page):
    tasks=[];seen=set()
    for frame in page.frames:
        if not await frame.locator('video,audio,#img.imglook,.swiper-container,#reader,.TiMu,.questionLi').count():continue
        current=frame
        while current.parent_frame is not None:
            handle=await current.frame_element()
            raw=await handle.get_attribute('data')
            data=json.loads(raw) if raw else {}
            job=data.get('jobid') or data.get('_jobid')
            parent=current.parent_frame
            if job:
                # 正常页面的任务ID绑定在iframe data，定位其最近的任务容器。
                box_handle=await handle.evaluate_handle("n=>n.closest('.ans-attach-ct')")
                box=box_handle.as_element()
                if box is not None and str(job) not in seen:
                    seen.add(str(job));tasks.append(dict(frame=frame,box=box,id=str(job)))
                break
            current=parent
    return tasks
