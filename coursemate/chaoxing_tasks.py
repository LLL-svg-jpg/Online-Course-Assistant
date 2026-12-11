"""学习通章节内按任务容器逐项学习，不以任意一个任务完成代替整章完成。"""
import asyncio
import json
import re
from urllib.parse import urlsplit

from playwright.async_api import Error, TimeoutError as PlaywrightTimeoutError

from .learning_resources import media_status,read_surface,read_book_preview,ready_images
from .logger import Logger

logger=Logger()
POINTS_CARDS = '#recommend-knowledge li.list:visible, #knowledgeList li.list:visible'


def points_list_url(url):
    parsed = urlsplit(url)
    host = parsed.hostname or ''
    return (host == 'chaoxing.com' or host.endswith('.chaoxing.com')) and parsed.path.rstrip('/') in (
        '/plaza', '/plaza/knowledge-all',
    )


def reading_url(url):
    parsed=urlsplit(url);host=parsed.hostname or ''
    if host=='noteyd.chaoxing.com' and re.fullmatch(r'/pc/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}/?',parsed.path):return True
    return (host=='chaoxing.com' or host.endswith('.chaoxing.com')) and bool(
        re.fullmatch(r'/(?:(?:mooc-ans/)?(?:zt)?nodedetailcontroller/visitnodedetail|(?:mooc-ans/)?course/\d+\.html|mooc-ans/zt/portal(?:/[^/]+)?)/?',parsed.path))


async def read_course(adapter,page,clock,config,should_stop):
    if should_stop():return 'unconfirmed'
    if points_list_url(page.url):
        return await read_points_list(adapter, page, clock, config, should_stop)
    note=urlsplit(page.url).hostname=='noteyd.chaoxing.com'
    if not note and not urlsplit(page.url).path.rstrip('/').endswith('nodedetailcontroller/visitnodedetail'):
        first=page.locator('.course_section .chapterText:visible').first
        if not await first.count():first=page.locator('a[href*="nodedetailcontroller/visitnodedetail"]:visible').first
        if not await first.count():return 'unconfirmed'
        await first.click(timeout=3000)
        await page.wait_for_url('**/*nodedetailcontroller/visitnodedetail**',timeout=15000)
    seen=set()
    while reading_url(page.url) and page.url not in seen:
        seen.add(page.url)
        content=page.locator('#rftNoteContent' if note else '#contentDescriptionBox .ans-cc, #contentDescriptionBox:not(:has(.ans-cc))')
        if not await content.count() or not await content.evaluate_all(
            "nodes => nodes.some(n => n.innerText.trim() || n.querySelector('img, audio, video'))"
        ):
            return 'unconfirmed'
        for _ in range(500):
            if should_stop():return 'unconfirmed'
            if config.limit_max_minutes and clock.reached(config.limit_max_minutes):return 'limit'
            await page.evaluate('window.scrollBy(0,window.innerHeight*.8)')
            await asyncio.sleep(1)
            if await page.evaluate('window.scrollY+window.innerHeight>=document.documentElement.scrollHeight-2'):break
        else:return 'unconfirmed'
        if not await ready_images(content,lambda:should_stop() or clock.reached(config.limit_max_minutes)):
            if clock.reached(config.limit_max_minutes):return 'limit'
            logger.warn('专题正文图片尚未完整加载，保留当前页。')
            return 'unconfirmed'
        nxt=page.locator('.nodeItem.r i:visible')
        if not await nxt.count():
            adapter._read_done=True
            logger.info('已浏览笔记正文；不代表课程任务点或积分确认。' if note else '已浏览到此阅读序列末页；积分和阅读时长以平台后续统计为准。')
            return 'finished'
        if should_stop():return 'unconfirmed'
        previous=page.url
        await nxt.click(timeout=3000)
        await page.wait_for_url(lambda url:url!=previous,timeout=15000)
        await page.wait_for_load_state('domcontentloaded')
    return 'unconfirmed'


async def read_points_list(adapter, page, clock, config, should_stop):
    names = page.locator(POINTS_CARDS).locator('.book-name:visible')
    seen = set()
    for _ in range(50):
        await names.first.wait_for(timeout=15000)
        titles = tuple(await names.all_inner_texts())
        key = (page.url, titles)
        if key in seen:
            return 'unconfirmed'
        seen.add(key)
        for index, title in enumerate(titles):
            if should_stop():
                return 'unconfirmed'
            if clock.reached(config.limit_max_minutes):
                return 'limit'
            if tuple(await names.all_inner_texts()) != titles:
                return 'unconfirmed'
            name = names.nth(index)
            if await name.locator('xpath=ancestor::li[1]').locator('.finished').count():
                continue
            pages_before = set(page.context.pages)
            await name.click(timeout=3000)
            for _ in range(150):
                if should_stop():
                    return 'unconfirmed'
                tabs = [page] + [tab for tab in page.context.pages if tab not in pages_before]
                detail = next((tab for tab in tabs if reading_url(tab.url)), None)
                if detail is not None:
                    break
                await asyncio.sleep(.1)
            else:
                logger.warn(f'积分课《{title}》未打开可识别的阅读页。')
                return 'unconfirmed'
            await detail.wait_for_load_state('domcontentloaded', timeout=15000)
            result = await read_course(adapter, detail, clock, config, should_stop)
            adapter._read_done = False
            if result != 'finished':
                return result
            if detail is page:
                for _ in range(500):
                    if should_stop():
                        return 'unconfirmed'
                    if page.url == key[0]:
                        break
                    previous = page.url
                    await page.go_back(wait_until='domcontentloaded', timeout=15000)
                    if page.url == previous:
                        return 'unconfirmed'
                else:
                    return 'unconfirmed'
                await names.first.wait_for(timeout=15000)
            else:
                await detail.close()
        nxt = page.locator('.arrow:visible:not(.disabled):not([aria-disabled="true"])').filter(has_text=re.compile(r'^\s*下一页\s*$'))
        count = await nxt.count()
        if count > 1:
            return 'unconfirmed'
        if not count or not await nxt.is_enabled():
            adapter._read_done = True
            return 'finished'
        await nxt.click(timeout=3000)
        for _ in range(150):
            if should_stop():
                return 'unconfirmed'
            current = tuple(await names.all_inner_texts())
            if current and (page.url, current) != key:
                break
            await asyncio.sleep(.1)
        else:
            return 'unconfirmed'
    return 'unconfirmed'


async def study_chapter(adapter,page,lesson,clock,config,provider,cache,should_stop):
    for attempt in range(3):
        if getattr(adapter,'_manual_lesson_key',''):return 'switched'
        task=asyncio.create_task(_study_chapter(adapter,page,lesson,clock,config,provider,cache,should_stop))
        try:
            while not task.done():
                if getattr(adapter,'_manual_lesson_key',''):return 'switched'
                await asyncio.wait({task},timeout=.1)
            if getattr(adapter,'_manual_lesson_key',''):return 'switched'
            return await task
        except Error as exc:
            if getattr(adapter,'_manual_lesson_key',''):return 'switched'
            if not frame_changed(exc):raise
            logger.debug(f'学习通页面已重建，重新读取任务：{Logger.summarize(exc)}')
            if should_stop():return 'unconfirmed'
            if attempt<2:
                await asyncio.sleep(.2)
                current=next((item for item in await adapter.list_lessons(page) if item.key==lesson.key),None)
                if current is None:return 'unconfirmed'
                lesson=current
        finally:
            if not task.done():task.cancel()
            await asyncio.gather(task,return_exceptions=True)
    logger.warn('学习通任务页连续重建，尚未确认完成，保留页面。')
    return 'unconfirmed'


async def _study_chapter(adapter,page,lesson,clock,config,provider,cache,should_stop):
    from .course_work import run_work

    if should_stop():return 'unconfirmed'
    if not lesson.key or await adapter.active_lesson_key(page)!=lesson.key:
        target=lesson.handle.locator('.posCatalog_name[onclick],.catalog_name[onclick]')
        target=target if await target.count()==1 else lesson.handle
        handle=await target.element_handle(timeout=5000)
        catalog=await handle.owner_frame()
        await handle.dispose()
        await catalog.evaluate('key=>window.coursemateExpectedChapterClick=key',lesson.key)
        try:await target.click(timeout=5000)
        finally:
            try:await catalog.evaluate("window.coursemateExpectedChapterClick=''")
            except Error as exc:
                if not frame_changed(exc):raise
    await adapter.prepare_page(page)
    for _ in range(150):
        if should_stop():return 'unconfirmed'
        active=await adapter.active_lesson_key(page)
        if lesson.key and active and active!=lesson.key:
            await asyncio.sleep(.1)
            continue
        tasks=await chapter_tasks(page)
        if tasks or await adapter.detect_chapter_test(page) or await non_task_tab(page):break
        if should_stop():return 'unconfirmed'
        await asyncio.sleep(.1)
    else:
        if lesson.key and active and active!=lesson.key:
            logger.warn('目录点击后尚未切换到目标章节，保留当前页面。')
        return 'unconfirmed'
    tabs=page.locator('#prev_tab li:visible,.prev_ul li:visible')
    tab_count=await tabs.count()
    if not tasks and not tab_count and await adapter.detect_chapter_test(page):
        if not config.answer_enabled:return 'unconfirmed'
        if not await run_work(page,config,provider,cache if config.answer_cache else None,should_stop,clock=clock):return 'unconfirmed'
        return 'finished' if await wait_chapter_complete(adapter,page,lesson,should_stop) else 'unconfirmed'
    # 每个卡片页都有独立iframe集合，切换后重读，避免只处理“视频”标签。
    for tab_index in range(max(1,tab_count)):
        if should_stop():return 'unconfirmed'
        if tab_count and 'active' not in (await tabs.nth(tab_index).get_attribute('class') or '').split():
            before=[t['id'] for t in await chapter_tasks(page)]
            content=await card_signature(page)
            await tabs.nth(tab_index).click(timeout=3000)
            for _ in range(150):
                if should_stop():return 'unconfirmed'
                current=await chapter_tasks(page)
                active='active' in (await tabs.nth(tab_index).get_attribute('class') or '').split()
                if active and (current and [t['id'] for t in current]!=before or await adapter.detect_chapter_test(page)
                        or await card_signature(page)!=content and await non_task_tab(page)):break
                await asyncio.sleep(.1)
            else:return 'unconfirmed'
        tasks=await chapter_tasks(page)
        if not tasks and await adapter.detect_chapter_test(page):
            if not config.answer_enabled:return 'unconfirmed'
            if not await run_work(page,config,provider,cache if config.answer_cache else None,should_stop,clock=clock):return 'unconfirmed'
            continue
        if not tasks:
            if not await non_task_tab(page):return 'unconfirmed'
        for task in tasks:
            if should_stop():return 'unconfirmed'
            if config.limit_max_minutes and clock.reached(config.limit_max_minutes):return 'limit'
            if await task['box'].evaluate("n=>n.classList.contains('ans-job-finished')"):continue
            adapter._resource_frame=task['frame'];adapter._resource_box=task['box']
            try:
                frame=task['frame']
                if urlsplit(frame.url).path.startswith('/ananas/modules/work/') or await frame.locator('.TiMu:visible,.questionLi:visible').count():
                    if not config.answer_enabled or not await run_work(frame,config,provider,cache if config.answer_cache else None,should_stop,clock=clock):return 'unconfirmed'
                elif urlsplit(frame.url).path in ('/ananas/modules/read/indexV2.html','/mooc-ans/coursedata/readjobv2/show'):
                    result=await read_reading_task(adapter,frame,clock,config,should_stop)
                    if result!='finished':
                        if result=='unconfirmed' and not task['required'] and not should_stop():
                            logger.warn('辅助阅读资料尚未确认浏览完成，继续检查其他任务。')
                            continue
                        return result
                elif await frame.locator('.liveHref').count():
                    result=await watch_live(adapter,frame,task['box'],clock,config,should_stop)
                    if result!='finished':return result
                elif urlsplit(frame.url).path=='/ananas/modules/video/index-video-pc.html':
                    result=await watch_media_popup(adapter,frame,task['box'],frame.locator('#render[title="视频预览"]'),clock,config,should_stop)
                    if result!='finished':return result
                elif await frame.locator('.swiper-container').count():
                    if not await read_surface(frame,lambda:should_stop() or clock.reached(config.limit_max_minutes)):return 'limit' if clock.reached(config.limit_max_minutes) else 'unconfirmed'
                elif await frame.locator('video,audio').count():
                    media=frame.locator('video,audio')
                    for _ in range(3*3600):
                        if should_stop():return 'unconfirmed'
                        if config.limit_max_minutes and clock.reached(config.limit_max_minutes):return 'limit'
                        if await task['box'].evaluate("n=>n.classList.contains('ans-job-finished')"):break
                        ended,error=await media_status(media)
                        if error:
                            logger.warn(f'学习通媒体无法播放（浏览器错误码 {error}），本节待处理。')
                            return 'unconfirmed'
                        if ended:break
                        if not await adapter.detect_question(page) and not await adapter.detect_captcha(page):
                            await adapter.ensure_playing(page)
                        await asyncio.sleep(.5)
                    else:return 'unconfirmed'
                elif not await read_surface(frame,lambda:should_stop() or clock.reached(config.limit_max_minutes)):
                    if clock.reached(config.limit_max_minutes):return 'limit'
                    if not task['required']:
                        if urlsplit(frame.url).path.startswith('/ananas/modules/innerbook/'):
                            read=await read_book_preview(frame,lambda:should_stop() or clock.reached(config.limit_max_minutes))
                            if clock.reached(config.limit_max_minutes):return 'limit'
                            if read:continue
                        logger.warn('辅助资料正文尚未加载，未确认阅读完成，继续检查必要任务。')
                        continue
                    logger.warn('此学习通任务正文未完整加载，或尚未识别其阅读器，保留页面。')
                    return 'unconfirmed'
                if not task['required']:continue
                for _ in range(150):
                    if should_stop():return 'unconfirmed'
                    if await task['box'].evaluate("n=>n.classList.contains('ans-job-finished')"):break
                    await asyncio.sleep(.1)
                else:
                    logger.warn('学习通资源已展示，但对应任务点尚未确认完成，保留页面。')
                    return 'unconfirmed'
            finally:
                adapter._resource_frame=None;adapter._resource_box=None
        for frame in page.frames:
            if urlsplit(frame.url).path=='/ananas/modules/zt/vote/index-pc-new.html':
                logger.info('已识别问卷调查，保留平台状态，请在平台人工查看或填写。')
            if await frame.locator('.ans-cc img').count() and not await read_surface(frame,lambda:should_stop() or clock.reached(config.limit_max_minutes)):
                return 'limit' if clock.reached(config.limit_max_minutes) else 'unconfirmed'
    return 'finished' if await wait_chapter_complete(adapter,page,lesson,should_stop) else 'unconfirmed'


async def read_reading_task(adapter,frame,clock,config,should_stop):
    reader=None
    for _ in range(150):
        if should_stop():return 'unconfirmed'
        for current in [frame]+frame.child_frames:
            if await current.locator('.readScanList .readInfo').count():
                reader=current
                break
        if reader is not None:break
        await asyncio.sleep(.1)
    if reader is None:
        logger.warn('学习通阅读卡片尚未加载，保留页面。')
        return 'unconfirmed'
    cards=reader.locator('.readScanList .readInfo')
    for index in range(await cards.count()):
        if should_stop():return 'unconfirmed'
        if config.limit_max_minutes and clock.reached(config.limit_max_minutes):return 'limit'
        try:
            async with frame.page.expect_popup(timeout=15000) as opened:
                await cards.nth(index).click(timeout=3000)
            child=await opened.value
            await child.wait_for_load_state('domcontentloaded',timeout=15000)
        except PlaywrightTimeoutError:
            logger.warn('点击去阅读后尚未打开正文，保留页面。')
            return 'unconfirmed'
        if not reading_url(child.url):
            logger.warn('已打开阅读入口，但不是已适配的专题正文，保留新页面。')
            return 'unconfirmed'
        result=await read_course(adapter,child,clock,config,should_stop)
        if result!='finished':return result
        await child.close()
    return 'finished'


async def watch_live(adapter,frame,box,clock,config,should_stop):
    status=(await frame.locator('.liveStatus').inner_text()).strip()
    if not re.search('直播中|回放',status) or '无回放' in status:
        logger.warn(f'当前直播状态为“{status}”，尚无可观看内容，保留页面。')
        return 'unconfirmed'
    return await watch_media_popup(adapter,frame,box,frame.locator('.liveHref'),clock,config,should_stop)


async def watch_media_popup(adapter,frame,box,control,clock,config,should_stop):
    if should_stop():return 'unconfirmed'
    try:
        async with frame.page.expect_popup(timeout=15000) as opened:
            await control.click(timeout=3000)
        child=await opened.value
        await child.wait_for_load_state('domcontentloaded',timeout=15000)
    except PlaywrightTimeoutError:
        logger.warn('点击视频卡片后尚未打开播放器，保留页面。')
        return 'unconfirmed'
    video=None
    for _ in range(150):
        if should_stop():return 'unconfirmed'
        for current in child.frames:
            if await current.locator('video:visible').count():
                video=current
                break
        if video is not None:break
        await asyncio.sleep(.1)
    if video is None:
        logger.warn('视频新页面尚未出现已识别的播放器，保留新页面。')
        return 'unconfirmed'
    adapter._resource_frame=video
    try:
        await child.bring_to_front()
        await adapter.tune_playback(child,config.speed,config.mute)
        for _ in range(3*3600):
            if should_stop():return 'unconfirmed'
            if config.limit_max_minutes and clock.reached(config.limit_max_minutes):return 'limit'
            ended,error=await media_status(video.locator('video:visible'))
            if await box.evaluate("n=>n.classList.contains('ans-job-finished')") or ended:
                adapter._resource_frame=frame
                await child.close()
                return 'finished'
            if error:
                logger.warn(f'学习通视频无法播放（浏览器错误码 {error}），本节待处理。')
                return 'unconfirmed'
            await adapter.ensure_playing(child)
            await asyncio.sleep(1)
    finally:
        adapter._resource_frame=frame
    logger.warn('视频尚未确认播放完成，保留新页面。')
    return 'unconfirmed'


async def chapter_tasks(page):
    for attempt in range(3):
        try:return await _chapter_tasks(page)
        except Error as exc:
            if not frame_changed(exc) or attempt==2:raise
            await asyncio.sleep(.1)


async def _chapter_tasks(page):
    tasks=[];seen=set()
    for frame in page.frames:
        if not await frame.locator('video,audio,#img.imglook,.swiper-container,#reader,#panView,iframe[name="bookifame"],iframe#frame_content,#render[title="视频预览"],.liveHref,.TiMu,.questionLi').count():continue
        current=frame
        while current.parent_frame is not None:
            handle=await current.frame_element()
            raw=await handle.get_attribute('data')
            data=json.loads(raw) if raw else {}
            parent=current.parent_frame
            if raw:
                box=parent.locator('iframe[data='+json.dumps(raw,ensure_ascii=False)+']').locator(
                    'xpath=ancestor::*[contains(concat(" ",normalize-space(@class)," ")," ans-attach-ct ")][1]')
                if await box.count()==1:
                    job=await task_identifier(handle,data,box)
                    required=bool(job)
                    if not job and urlsplit(frame.url).path.startswith(('/ananas/modules/innerbook/','/ananas/modules/pdf/','/ananas/modules/read/','/ananas/modules/video/','/ananas/modules/audio/')):
                        job='aux:'+raw
                    if job:
                        if job not in seen:
                            seen.add(job);tasks.append(dict(frame=frame,box=box,id=job,required=required))
                        break
            current=parent
    return tasks


async def task_identifier(node,data,box):
    job=await node.get_attribute('jobid')
    if job:return job
    marker=data.get('jobid')
    if marker and not isinstance(marker,bool):return str(marker)
    if marker or await box.locator('.ans-job-icon').count():return str(data.get('_jobid') or '')
    return ''


def frame_changed(exc):
    return any(text in str(exc).lower() for text in (
        'frame was detached','frame has been detached','execution context was destroyed','cannot find context with specified id',
        'element is not attached','not attached to the dom'))


async def wait_chapter_complete(adapter,page,lesson,should_stop):
    deadline=asyncio.get_running_loop().time()+10
    for _ in range(100):
        if should_stop():return False
        remaining=deadline-asyncio.get_running_loop().time()
        if remaining<=0:break
        try:
            if await asyncio.wait_for(adapter.chapter_completed(page,lesson),remaining):return True
        except asyncio.TimeoutError:break
        await asyncio.sleep(.1)
    logger.warn('已处理章节内容，但平台目录尚未确认完成，保留页面。')
    return False


async def card_signature(page):
    return [(frame,frame.url,await frame.locator('#cards,.ans-cc').all_text_contents()) for frame in page.frames]


async def non_task_tab(page):
    for frame in page.frames:
        if urlsplit(frame.url).path=='/ananas/modules/zt/vote/index-pc-new.html' and await frame.locator('#render').count():return True
        if urlsplit(frame.url).path=='/ananas/modules/video/index-video-pc.html':continue
        if urlsplit(frame.url).path=='/ananas/dialog/ballchart' and await frame.locator('#echarts_keywordchart canvas:visible').count():return True
        if await frame.locator('.ans-cc img').count():return True
        if await frame.locator('.ans-attach-ct,video,audio[src]:not([src=""]),canvas,object,embed,.TiMu,.questionLi').count():continue
        content=frame.locator('.ans-cc:visible,#cards:visible,.ql-editor:visible')
        if not await content.count() and frame.parent_frame is not None and not await frame.locator('iframe,img,input:not([type="hidden"]),button').count():
            content=frame.locator('body')
        if await content.count() and (await content.first.inner_text()).strip():return True
    return False
