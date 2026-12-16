"""Polymas 教学空间两代学习目录，复用智慧树正常播放和文档流程。"""
from __future__ import annotations

import asyncio
import re
from urllib.parse import urlsplit

from ..logger import Logger
from ..zhihuishu_assessment import assessment_kind
from .base import Lesson, register
from .login import login_visible
from .zhihuishu import ZhihuishuAdapter, player_pointer
from .zhihuishu_smart import ZhihuishuSmartAdapter

logger = Logger()


@register
class ZhihuishuPolymasAdapter(ZhihuishuAdapter):
    name = '知道智慧树'
    detect_question = ZhihuishuSmartAdapter.detect_question
    process_question_popup = ZhihuishuSmartAdapter.process_question_popup
    close_question = ZhihuishuSmartAdapter.close_question

    def __init__(self):
        super().__init__()
        self.ui_playback = True
        self.confirm_catalog_progress = True
        self._v2 = False
        self._popup_warned = False
        self._popup_adapter = None

    @classmethod
    def match(cls, url):
        p = urlsplit(url)
        host = p.hostname or ''
        if not (host == 'polymas.com' or host.endswith('.polymas.com')) or assessment_kind(url):
            return False
        return bool(re.search(r'/tools-hike/studentStudyResource(?:/|$)', p.path)
                    or re.search(r'/stu/study/resource-detail(?:/|$)', p.path)
                    or re.fullmatch(r'/stu-hike/agent-course-hike/ai-course-center(?:/[^/?#]+)*', p.path)
                    or re.fullmatch(r'/stu-hike/agent-course-full/[^?#]+/stu/(?:course-home|study)/?', p.path))

    async def is_logged_in(self, page):
        p = urlsplit(page.url)
        if p.hostname and (p.hostname == 'polymas.com' or p.hostname.endswith('.polymas.com')):
            if await login_visible(page):
                return False
            return bool(await page.locator('.source-icon, .el-tree-node, .header-title-wrap, .questionContent, .q_main, .question-item .qeustion-content, .question-item .combination-content').count())
        return await super().is_logged_in(page)

    async def login(self, page, context, username, password):
        await page.goto(self.task_url, wait_until='domcontentloaded', timeout=45000)
        entry = re.compile(r'^(?:使用)?智慧树(?:账号)?登录$')
        await self._login_current(page, username, password, entry)

    async def open_course(self, page, url):
        await page.goto(url, wait_until='domcontentloaded', timeout=45000)
        self._v2 = '/agent-course-full/' in urlsplit(page.url).path or '/stu/study/resource-detail' in urlsplit(page.url).path
        if not re.search(r'/tools-hike/studentStudyResource|/stu/study/resource-detail', urlsplit(page.url).path):
            # 首页只进入页面提供的实际资源链接，不拼接带身份参数的地址。
            links = page.locator('a[href*="/tools-hike/studentStudyResource"], a[href*="/stu/study/resource-detail"]')
            if await links.count() != 1:
                logger.warn('教学空间课程入口已识别，请从课程内复制具体资源学习页地址。')
                return '打开失败'
            await links.click(timeout=3000)
        await page.locator('.source-icon, .el-tree-node').first.wait_for(state='attached', timeout=20000)
        names = await page.locator('.header-title-wrap:visible, .course-name:visible, .course-title:visible').all_inner_texts()
        title = next((' '.join(t.split()) for t in names if t.strip()), '')
        if not title:
            title = re.split(r'\s*[|_－]\s*', await page.title())[0].strip()
        if title in ('', '教学空间', '智慧树', 'AI智慧课程', '智慧树教学空间', '智慧树网'):
            logger.warn('教学空间已打开，尚未取得具体课名。')
            return '打开失败'
        self.course_url = page.url
        return title

    async def _show_catalog(self, page):
        if self._v2:
            drawer = page.locator('.drawer-panel')
            if await drawer.count() and not await drawer.is_visible():
                toggle = page.get_by_role('button', name=re.compile(r'^(章节目录|课程目录|章节列表|目录)$'))
                if await toggle.count() == 1:
                    await toggle.click(timeout=3000)
            headers = page.locator('.el-tree-node__expand-icon:not(.expanded):not(.is-leaf):visible')
            for _ in range(200):
                if not await headers.count():
                    break
                await headers.first.click(timeout=3000)

    async def _rows(self, page):
        if self._v2:
            return page.locator('.el-tree-node').filter(has=page.locator(':scope > .el-tree-node__content .file-name')).filter(
                has_not=page.locator(':scope > .el-tree-node__children .file-name'))
        return page.locator('xpath=//*[contains(concat(" ",normalize-space(@class)," ")," source-icon ")]/../..')

    async def list_lessons(self, page):
        await self._show_catalog(page)
        result = []
        for index, row in enumerate(await (await self._rows(page)).all()):
            name = ' '.join((await (row.locator('.file-name') if self._v2 else row).inner_text()).split())
            if not name:
                return []
            finished = await row.locator('label.success' if self._v2 else 'i.select').count() > 0
            result.append(Lesson(name, index, finished, 'polymas:'+str(index), 'knowledge'))
        return result

    async def active_lesson_key(self, page):
        rows = await self._rows(page)
        for index, row in enumerate(await rows.all()):
            active = await row.evaluate("n=>n.classList.contains('is-current')") if self._v2 else bool(await row.locator('.active-file').count())
            if active:
                return 'polymas:'+str(index)
        return ''

    async def enter_lesson(self, page, lesson):
        await self._show_catalog(page)
        rows = await self._rows(page)
        row = rows.nth(lesson.handle)
        name = ' '.join((await (row.locator('.file-name') if self._v2 else row).inner_text()).split())
        if name != lesson.title:
            return False
        if await self.active_lesson_key(page) != lesson.key:
            await page.locator('video').evaluate_all('ns=>ns.forEach(v=>v.pause())')
            previous = await page.locator('video').evaluate_all('ns=>ns.map(v=>({src:v.currentSrc,time:v.currentTime,ended:v.ended}))')
            await (row.locator('.file-name') if self._v2 else row).click(timeout=3000)
            for _ in range(100):
                if await self.active_lesson_key(page) == lesson.key:
                    state = await page.locator('video').evaluate_all('ns=>ns.map(v=>({src:v.currentSrc,time:v.currentTime,ended:v.ended}))')
                    if state != previous or not state:
                        break
                await asyncio.sleep(.1)
            else:
                return False
        await page.locator('video:visible, iframe:visible, .ppt-box:visible').first.wait_for(state='visible', timeout=15000)
        if await page.locator('video:visible').count():
            lesson.kind = 'video'
            return True
        if await page.locator('iframe:visible, .ppt-box:visible').count():
            lesson.kind = 'pdf'
            return True
        logger.warn(f'《{lesson.title}》未出现已识别的播放器或文档，保留供人工处理。')
        return False

    async def ensure_playing(self, page):
        if not await self.active_lesson_key(page) or await self.detect_question(page) or await self.detect_captcha(page):
            return False
        video = page.locator('video:visible').first
        if not await video.count() or not await video.evaluate('v=>v.paused&&!v.ended&&v.readyState>=2&&!v.__coursemateManualHold'):
            return False
        for selector in ('.vjs-big-play-button:visible', '.vjs-play-control:visible', '#playButton:visible'):
            button = page.locator(selector)
            if await button.count() == 1:
                await player_pointer(page, button)
                return True
        return False

    async def get_progress(self, page):
        return await page.locator('video:visible').evaluate_all("ns=>ns[0]?.duration>0?Math.floor(ns[0].currentTime/ns[0].duration*100)+'%':''")

    async def lesson_finished(self, page, lesson):
        return await self.confirm_lesson_completion(page, lesson)

    async def study_unit(self, page, lesson, clock, config, provider, cache, should_stop):
        from ..runner import study_lesson

        if should_stop() or not await self.enter_lesson(page, lesson):
            return 'unconfirmed'
        return await study_lesson(page, self, lesson, clock, config, should_stop)

    async def confirm_lesson_completion(self, page, lesson):
        return any(l.key == lesson.key and l.finished for l in await self.list_lessons(page))

    async def read_document(self, page, lesson, should_stop):
        from ..zhihuishu_readers import read_pdf
        if not await read_pdf(page, should_stop):
            return False
        for _ in range(100):
            if should_stop():
                return False
            if await self.confirm_lesson_completion(page, lesson):
                return True
            await asyncio.sleep(.1)
        return False

    async def prepare_page(self, page):
        notices = page.locator('.el-dialog:visible').filter(has_text=re.compile(r'温馨提示|学习提示'))
        close = notices.get_by_role('button', name=re.compile(r'^(知道了|我知道了|好的)$'))
        if await close.count() == 1:
            await close.click(timeout=3000)

