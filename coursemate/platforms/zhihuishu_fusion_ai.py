"""融合课程 aiStudy：目录知识点及其必学资源，完成状态以网站为准。"""
from __future__ import annotations

import asyncio
import re
from urllib.parse import parse_qs, urlparse

from playwright.async_api import Error as PlaywrightError

from ..logger import Logger
from .base import Lesson, register
from .zhihuishu import ZhihuishuAdapter, player_pointer
from .zhihuishu_smart import ZhihuishuSmartAdapter

logger = Logger()
NODES = '.rightTreeWarp .chapterList-box li.video:not(.forbidClick)'
RESOURCES = '.resource-warp .resources-list .resources-item'
TITLE_API = 'https://studyservice-api.zhihuishu.com/gateway/t/v1/learning/queryCourse'
NODE_API = 'https://share-course-map-service.zhihuishu.com/gateway/t/node/queryNodeDescription'


@register
class ZhihuishuFusionAIAdapter(ZhihuishuAdapter):
    name = '知道智慧树（融合知识点课程）'
    detect_question = ZhihuishuSmartAdapter.detect_question
    process_question_popup = ZhihuishuSmartAdapter.process_question_popup
    close_question = ZhihuishuSmartAdapter.close_question

    def __init__(self):
        super().__init__()
        self.ui_playback = True
        self.confirm_catalog_progress = True
        self._media_running = False
        self._unit_key = ''
        self._resource_id = ''
        self._expected_resources = None
        self._popup_warned = False
        self._popup_adapter = None

    @classmethod
    def match(cls, url):
        parsed = urlparse(url)
        return (parsed.hostname or '').lower() == 'fusioncourseh5.zhihuishu.com' \
            and parsed.path.rstrip('/').lower() == '/stustudy/aistudy'

    async def open_course(self, page, url):
        if not self.match(url) or not parse_qs(urlparse(url).query).get('recruitAndCourseId'):
            logger.warn('融合知识点课程需要含招课参数的具体学习地址。')
            return '打开失败'
        title = asyncio.get_running_loop().create_future()

        async def read_title(response):
            if response.url.split('?', 1)[0] != TITLE_API:
                return
            try:
                data = await response.json()
                name = data.get('data', {}).get('courseInfo', {}).get('name')
                if str(data.get('code')) == '0' and isinstance(name, str) and name.strip() and not title.done():
                    title.set_result(name.strip())
            except (PlaywrightError, ValueError, AttributeError):
                pass

        page.on('response', read_title)
        try:
            response = await page.goto(url, wait_until='domcontentloaded', timeout=45000)
            if not await self.is_logged_in(page):
                return '未登录'
            if response and response.status >= 400:
                return '打开失败'
            await page.locator(NODES).first.wait_for(state='attached', timeout=20000)
            name = await asyncio.wait_for(title, timeout=15)
            self.course_url = page.url
            return name
        except (PlaywrightError, asyncio.TimeoutError):
            logger.warn('融合知识点课程的真实课名或目录未就绪，未使用知识点名代替课程名。')
            return '打开失败'
        finally:
            page.remove_listener('response', read_title)
            if not title.done():
                title.cancel()

    async def prepare_page(self, page):
        await super().prepare_page(page)
        notice = page.locator('.read-learn:visible .btn.primary').filter(has_text=re.compile(r'^我知道了$'))
        if await notice.count() == 1:
            await player_pointer(page, notice)

    async def list_lessons(self, page):
        rows = await page.locator(NODES).evaluate_all(r"""nodes => nodes.map(n => {
            const number=n.querySelector('.cataloguediv-l .hour')?.textContent.trim();
            const name=n.querySelector('.cataloguediv-c > .catalogue_title')?.textContent.trim();
            const progress=n.querySelector('.resource-text')?.textContent.match(/(\d+)\s*\/\s*(\d+)/);
            return {number, name, total:progress ? +progress[2] : 0,
                finished:!!n.querySelector('.isFinish'), quiz:!!n.querySelector('.freeExam')};
        })""")
        if any(not r['number'] or not r['name'] for r in rows) or len({r['number'] for r in rows}) != len(rows):
            logger.warn('融合知识点目录编号或名称不完整，等待页面重绘。')
            return []
        return [Lesson(r['number']+' '+r['name'], r, r['finished'] and not r['quiz'],
                       'node:'+r['number'], 'knowledge') for r in rows]

    def _row(self, page, lesson):
        return page.locator(NODES).filter(has=page.locator('.cataloguediv-l .hour').filter(
            has_text=re.compile(r'^\s*'+re.escape(lesson.handle['number'])+r'\s*$')))

    async def active_lesson_key(self, page):
        number = await page.locator(NODES+'.activeNode .cataloguediv-l .hour').all_inner_texts()
        return 'node:'+number[0].strip() if len(number) == 1 else ''

    async def enter_lesson(self, page, lesson):
        self._expected_resources = None
        row = self._row(page, lesson)
        if await row.count() != 1 or (await row.locator('.cataloguediv-c > .catalogue_title').inner_text()).strip() != lesson.handle['name']:
            return False
        if await self.active_lesson_key(page) != lesson.key:
            async with page.expect_response(lambda r: r.url.split('?', 1)[0] == NODE_API, timeout=15000) as pending:
                await row.locator('.cataloguediv-c > .catalogue_title').click(timeout=3000)
            data = await (await pending.value).json()
            if not isinstance(data, dict) or str(data.get('code')) != '200':
                return False
            payload = data.get('data')
            resources = payload.get('nodeRespResourceVos') if isinstance(payload, dict) else None
            if not isinstance(resources, list) or any(not isinstance(r, dict) for r in resources):
                return False
            required = [r for r in resources if str(r.get('resourcesSyncType')) == '1']
            if any(not r.get('resourcesFileId') for r in required):
                return False
            self._expected_resources = sorted(str(r['resourcesFileId']) for r in required)
        await page.locator('.courseMsg-box .kg-name').filter(
            has_text=re.compile(r'^\s*'+re.escape(lesson.handle['name'])+r'\s*$')).wait_for(state='visible', timeout=10000)
        return await self.active_lesson_key(page) == lesson.key

    async def lesson_finished(self, page, lesson):
        return any(r.key == lesson.key and r.finished for r in await self.list_lessons(page))

    async def get_progress(self, page):
        return await page.locator(NODES+'.activeNode .resource-text').inner_text() \
            if await page.locator(NODES+'.activeNode .resource-text').count() == 1 else ''

    async def ensure_playing(self, page):
        async with self._playback_lock:
            if (not self._media_running or not await self._same_resource(page)
                    or await self.detect_question(page) or await self.detect_captcha(page)):
                return False
            video = page.locator('#container video').first
            if not await video.count() or not await video.evaluate('v=>v.paused && !v.ended && v.readyState>=2 && !v.__coursemateManualHold'):
                return False
            for selector in ('#playButton .bigPlayButton', '#playButton', '#container .vjs-play-control'):
                control = page.locator(selector)
                if await control.count() == 1 and await control.is_visible():
                    await player_pointer(page, control, container=page.locator('#container'))
                    return True
            return False

    async def tune_playback(self, page, speed, mute):
        if self._media_running and await self._same_resource(page):
            if mute:
                await page.locator('#container video').evaluate_all('ns=>ns.forEach(v=>{v.muted=true;v.volume=0;})')
            await super().tune_playback(page, speed, mute)

    async def read_document(self, page, lesson, should_stop):
        ppt = page.locator('.preview-warp .ppt-preview-container:visible')
        if await ppt.count() == 1:
            thumbs = ppt.locator('.div-img-container')
            await thumbs.first.wait_for(state='visible', timeout=15000)
            pages = await thumbs.locator('.page-show').all_inner_texts()
            if not pages:
                return False
            for index, number in enumerate(pages):
                if should_stop() or not await self._same_resource(page):
                    return False
                await thumbs.nth(index).click(timeout=3000)
                await page.wait_for_function("n=>document.querySelector('.preview-warp .page-current')?.textContent.trim()===n", arg=number.strip(), timeout=5000)
                content = ppt.locator('canvas:visible, img.old-img:visible').first
                await content.wait_for(state='visible', timeout=10000)
                if not await content.evaluate("e=>e.tagName==='CANVAS' ? e.width>0&&e.height>0 : e.complete&&e.naturalWidth>0"):
                    return False
                step = ppt.locator('.little-btn.next-step-btn[title="下一步"]')
                if await step.is_visible():
                    for _ in range(100):
                        if should_stop() or not await self._same_resource(page):
                            return False
                        messages = await page.locator('.el-message').evaluate_all('ns=>ns.map(n=>n.id)')
                        await step.click(timeout=3000)
                        await asyncio.sleep(.5)
                        current = (await ppt.locator('.page-current').inner_text()).strip()
                        if current != number.strip():
                            break
                        fresh = await page.locator('.el-message:visible').evaluate_all('ns=>ns.map(n=>({id:n.id,text:n.textContent}))')
                        if number.strip() == (await ppt.locator('.page-total').inner_text()).strip() \
                                and any(n['id'] not in messages and '已经是最后一页' in n['text'] for n in fresh):
                            break
                    else:
                        return False
                await asyncio.sleep(1)
            return not should_stop() and await self._same_resource(page)
        image = page.locator('.preview-warp .images-wrap img')
        if await image.count() == 1:
            await image.wait_for(state='visible', timeout=10000)
            await page.wait_for_function("()=>{const i=document.querySelector('.preview-warp .images-wrap img');return i&&i.complete&&i.naturalWidth>0}", timeout=10000)
            return not should_stop() and await self._same_resource(page) and await image.evaluate('e=>e.complete&&e.naturalWidth>0')
        from ..zhihuishu_readers import read_pdf

        return await read_pdf(page, should_stop)

    async def _same_resource(self, page):
        if not self._resource_id:
            return True
        ids = await page.locator(RESOURCES+'.active .basic-info-video-card-container').evaluate_all(
            'ns=>ns.map(n=>n.getAttribute("data"))')
        return await self.active_lesson_key(page) == self._unit_key and ids == [self._resource_id]

    async def study_unit(self, page, lesson, clock, config, provider, cache, should_stop):
        def stopped():
            return should_stop() or clock.reached(config.limit_max_minutes) or page.url != self.course_url

        try:
            if stopped() or not await self.enter_lesson(page, lesson):
                return 'unconfirmed'
            self._unit_key = lesson.key
            if lesson.handle['total'] == 0:
                logger.warn('此知识点没有可确认的必学资源，测评与选学资源保留供人工处理。')
                return 'unconfirmed'
            tabs = page.locator('.resource-warp .resource-tab .tab-item').filter(has_text=re.compile(r'^必学资源$'))
            if await tabs.count() != 1:
                return 'unconfirmed'
            await tabs.click(timeout=3000)
            await page.locator(RESOURCES).first.wait_for(state='visible', timeout=10000)
            if self._expected_resources is not None:
                await page.wait_for_function("ids=>JSON.stringify([...document.querySelectorAll('.resource-warp .resources-item .basic-info-video-card-container')].map(n=>n.getAttribute('data')).sort())===JSON.stringify(ids)", arg=self._expected_resources, timeout=10000)
            cards = await page.locator(RESOURCES).evaluate_all("""ns=>ns.map(n=>({
                id:n.querySelector('.basic-info-video-card-container')?.getAttribute('data'),
                name:n.querySelector('.file-name')?.textContent.trim(),
                video:!!n.querySelector('.file-type.file-video')
            }))""")
            if len(cards) != lesson.handle['total'] or any(not r['id'] or not r['name'] for r in cards) \
                    or len({r['id'] for r in cards}) != len(cards):
                return 'unconfirmed'
            for resource in cards:
                if stopped() or await self.active_lesson_key(page) != lesson.key:
                    return 'unconfirmed'
                card = page.locator(RESOURCES)
                # data 来自正常渲染的资源ID，作为参数匹配，避免插入 CSS 字符串。
                ids = await card.locator('.basic-info-video-card-container').evaluate_all('ns=>ns.map(n=>n.getAttribute("data"))')
                if ids.count(resource['id']) != 1:
                    return 'unconfirmed'
                card = card.nth(ids.index(resource['id']))
                if ((await card.locator('.file-name').inner_text()).strip() != resource['name']
                        or await card.locator('.basic-info-video-card-container').get_attribute('data') != resource['id']):
                    return 'unconfirmed'
                if await card.locator('.isFinsh').count():
                    continue
                await card.click(timeout=3000)
                await page.wait_for_function("id=>[...document.querySelectorAll('.resources-item.active .basic-info-video-card-container')].some(n=>n.getAttribute('data')===id)",arg=resource['id'],timeout=10000)
                self._resource_id = resource['id']
                if resource['video']:
                    video = page.locator('#container video').first
                    await video.wait_for(state='visible', timeout=15000)
                    self._media_running = True
                    last, stalled = -1, 0
                    try:
                        while not stopped():
                            if await self.active_lesson_key(page) != lesson.key:
                                break
                            if not await self._same_resource(page):
                                return 'unconfirmed'
                            state = await video.evaluate('v=>({time:v.currentTime,ended:v.ended})')
                            if state['ended']:
                                break
                            if not await self.detect_question(page) and not await self.detect_captcha(page):
                                stalled = stalled+1 if state['time'] == last else 0
                                last = state['time']
                                if stalled >= 60:
                                    return 'unconfirmed'
                                await self.ensure_playing(page)
                            await asyncio.sleep(1)
                    finally:
                        self._media_running = False
                elif not await self.read_document(page, Lesson(resource['name'], None), stopped):
                    return 'unconfirmed'
                for _ in range(20):
                    if stopped():
                        return 'unconfirmed'
                    if await self.active_lesson_key(page) != lesson.key:
                        return 'finished' if await self.lesson_finished(page, lesson) else 'unconfirmed'
                    if not await self._same_resource(page):
                        return 'unconfirmed'
                    if await card.locator('.isFinsh').count():
                        break
                    await asyncio.sleep(.5)
                else:
                    logger.warn('必学资源尚未取得网站已完成标记，保留当前页。')
                    return 'unconfirmed'
            if not await self.lesson_finished(page, lesson):
                from ..zhihuishu_assessment import open_practice

                improve = page.locator('.right-section .btn:visible, .to-improve:visible, .improve-btn:visible, .mastery-btn:visible').filter(
                    has_text=re.compile(r'提升掌握度|去提升'))
                if await improve.count() != 1 or not await open_practice(
                        page, improve, config, provider, cache if config.answer_cache else None, should_stop):
                    return 'unconfirmed'
                await self._row(page, lesson).wait_for(state='visible', timeout=15000)
                if not await self.lesson_finished(page, lesson):
                    return 'unconfirmed'
            return 'finished'
        except PlaywrightError as exc:
            logger.warn('融合知识点资源处理未确认：'+Logger.summarize(exc))
            return 'unconfirmed'
        finally:
            self._media_running = False
            self._unit_key = ''
            self._resource_id = ''
