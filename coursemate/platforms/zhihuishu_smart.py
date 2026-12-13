"""智慧树校内知识学习页：真实课名、知识目录和必学资源。"""
from __future__ import annotations

import asyncio
import json
import re
from urllib.parse import urlparse

from playwright.async_api import Error as PlaywrightError

from ..logger import Logger
from ..learning_resources import set_media_mute
from .base import Lesson, register
from .zhihuishu import ZhihuishuAdapter, player_pointer

logger = Logger()
HOSTS = ("smartcoursestudent.zhihuishu.com", "ai-smart-course-student-pro.zhihuishu.com")
MAP_INFO = "https://kg-ai-run.zhihuishu.com/run/gateway/t/common/course/get-course-mapUid"
CARDS = ".knowledge-content .item-content[knowledgeid]"
SIDEBAR = ".section-item-collapse-info"
RESOURCE = ".basic-info-video-card-container"


@register
class ZhihuishuSmartAdapter(ZhihuishuAdapter):
    name = "知道智慧树（校内智慧课程）"
    confirm_catalog_progress = True

    def __init__(self):
        super().__init__()
        self.ui_playback = True
        self._catalog = []
        self._catalog_url = ""
        self._course_ids = ()
        self._active_unit = ""
        self._active_url = ""
        self._finished_units = set()
        self._media_running = False
        self._popup_warned = False
        self._popup_adapter = None

    @classmethod
    def match(cls, url):
        parsed = urlparse(url)
        return (parsed.hostname or "").lower() in HOSTS and bool(re.fullmatch(
            r"/(?:singleCourse/(?:knowledgeStudy|classStudy)/[^/]+/[^/]+|learnPage/[^/]+/[^/]+/[^/]+)/?", parsed.path))

    async def open_course(self, page, url):
        path = urlparse(url).path.rstrip("/")
        overview = re.fullmatch(r"/singleCourse/([^/]+)/([^/]+)/([^/]+)", path)
        point = re.fullmatch(r"/learnPage/([^/]+)/([^/]+)/([^/]+)", path)
        if not overview and not point:
            logger.error("请填写校内智慧课程的具体知识学习、课堂或知识点学习地址。")
            return "打开失败"
        self._catalog.clear()
        self._finished_units.clear()
        self._active_unit = ""
        self._active_url = ""
        self._media_running = False
        self._course_ids = (overview[2], overview[3]) if overview else (point[1], point[3])
        title = asyncio.get_running_loop().create_future()

        async def read_title(response):
            if response.url.split("?", 1)[0] != MAP_INFO:
                return
            try:
                data = await response.json()
                name = data.get("data", {}).get("mapName")
                if str(data.get("code")) in ("0", "200") and isinstance(name, str) and name.strip() and not title.done():
                    title.set_result(name.strip())
            except (PlaywrightError, ValueError, AttributeError):
                pass

        page.on("response", read_title)
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            if not await self.is_logged_in(page):
                return "未登录"
            await page.locator(".single-title, .learn-page-main, .learn-page-container").first.wait_for(
                state="visible", timeout=20000)
            names = await page.locator(".single-title:visible").all_inner_texts()
            name = next((" ".join(n.split()) for n in names if n.strip()), "")
            if not name:
                try:
                    name = await asyncio.wait_for(asyncio.shield(title), timeout=15)
                except asyncio.TimeoutError:
                    logger.error("校内课程内容已打开，但尚未取得具体课名；未用平台名称代替。")
                    return "打开失败"
            self._catalog_url = page.url
            if overview and overview[1] not in ("knowledgeStudy", "classStudy"):
                logger.error(f"已识别《{name}》，当前为项目、实验或其它专项模块，请使用知识学习地址；未按视频代交。")
                return "打开失败"
            await self._read_catalog(page, bool(point), overview is not None and overview[1] == "classStudy")
            return name
        except (PlaywrightError, RuntimeError) as exc:
            logger.warn(f"校内智慧课程尚未读到完整内容：{Logger.summarize(exc)}")
            return "打开失败"
        finally:
            page.remove_listener("response", read_title)
            if not title.done():
                title.cancel()

    async def _read_catalog(self, page, point, classroom):
        if classroom:
            await page.locator(".classstudy").wait_for(state="visible", timeout=15000)
            rows = page.locator(".classstudy .goto, .classstudy .time-info")
            for index, text in enumerate(await rows.all_inner_texts()):
                self._catalog.append(dict(title=" ".join(text.split()), mode="classroom", index=index,
                                          key="classroom:" + str(index)))
            return
        if point:
            # 知识模块/单元是可折叠目录，展开后读取所有知识点，不能只读当前可见分组。
            await self._expand_sidebar(page)
            rows = page.locator(SIDEBAR)
            await rows.first.wait_for(state="visible", timeout=15000)
            for index, text in enumerate(await rows.locator(".section-item-collapse-title .title-text").all_inner_texts()):
                self._catalog.append(dict(title=" ".join(text.split()), mode="sidebar", index=index,
                                          key="point:" + str(index)))
            return
        chapter = '.knowledge-top-img[src*="b84195989b184e00a1a4baaf316a5da1"]'
        await page.locator(CARDS + ", " + chapter).first.wait_for(state="visible", timeout=15000)
        if not await page.locator(CARDS).count():
            # 官方章节模式的这个按钮返回知识卡片模式，不依赖隐藏的 Vue 状态。
            await page.locator(chapter).click(timeout=3000)
        await page.locator(CARDS).first.wait_for(state="visible", timeout=15000)
        snapshot = await page.locator(CARDS).evaluate_all("""nodes => nodes.map(n => ({
            id:n.getAttribute('knowledgeid'),title:n.querySelector('.item-title')?.textContent.trim()
        }))""")
        seen = set()
        for item in snapshot:
            if not item['id'] or not item['title']:
                raise RuntimeError("校内知识点目录正在重绘，未取得完整名称和编号")
            if item['id'] not in seen:
                seen.add(item['id'])
                self._catalog.append(dict(item, mode="card", key="point:" + item['id']))

    async def _expand_sidebar(self, page):
        closed = page.locator(".left-section .el-collapse-item__header[aria-expanded='false']")
        # 子单元可能在父模块展开后才挂载，不能只取一次初始 header 列表。
        for _ in range(200):
            if not await closed.count():
                return
            header = await closed.first.element_handle()
            await header.click(timeout=3000)
            await page.wait_for_function("e=>!e.isConnected || e.getAttribute('aria-expanded')==='true'",
                                         arg=header, timeout=3000)
        raise RuntimeError("知识目录层级过多，未把部分目录当成完整课程")

    async def list_lessons(self, page):
        return [Lesson(u['title'], u, u['key'] in self._finished_units, u['key'], "knowledge")
                for u in self._catalog]

    async def prepare_page(self, page):
        # 只读通知可由用户正常关闭；这里不接受协议、订阅、加入课程或操作实时课堂。
        return None

    async def enter_lesson(self, page, lesson):
        self._media_running = False
        unit = lesson.handle
        if unit['mode'] == "classroom":
            return False
        if page.url != self._catalog_url:
            await page.goto(self._catalog_url, wait_until="domcontentloaded", timeout=45000)
        if unit['mode'] == "card":
            # 编号是目录 DOM 的原生属性，先按编号定位，再核对标题，防止同名节点串课。
            card = page.locator(CARDS + '[knowledgeid=' + json.dumps(unit['id']) + ']:visible').first
            if " ".join((await card.locator('.item-title').inner_text()).split()) != " ".join(unit['title'].split()):
                return False
        else:
            await self._expand_sidebar(page)
            card = page.locator(SIDEBAR).nth(unit['index'])
            if " ".join((await card.locator('.section-item-collapse-title .title-text').inner_text()).split()) != unit['title']:
                return False
        await card.click(timeout=3000)
        await page.wait_for_url(re.compile(r"/learnPage/"), timeout=15000)
        match = re.fullmatch(r"/learnPage/([^/]+)/([^/]+)/([^/]+)/?", urlparse(page.url).path)
        if not match or (match[1], match[3]) != self._course_ids:
            return False
        await page.locator('.point-title-text').filter(
            has_text=re.compile(r"^\s*" + re.escape(unit['title']) + r"\s*$")).wait_for(state='visible', timeout=15000)
        await page.locator(".resources-detail-card").wait_for(state="visible", timeout=15000)
        self._active_unit = lesson.key
        self._active_url = page.url
        return True

    async def active_lesson_key(self, page):
        return self._active_unit if page.url == self._active_url else ""

    async def lesson_finished(self, page, lesson):
        return lesson.key in self._finished_units

    async def confirm_lesson_completion(self, page, lesson):
        return lesson.key in self._finished_units

    async def process_lesson_knowledge(self, page, lesson, provider, should_stop, **kwargs):
        return True

    async def detect_question(self, page):
        from .zhihuishu_study import POPUP

        visible = await page.locator(".ai-class-exercise-dialog:visible, #playTopic-dialog:visible, " + POPUP).count() > 0
        if not visible:
            self._popup_warned = False
        return visible

    async def process_question_popup(self, page, config, provider, cache):
        from .zhihuishu_study import POPUP, ZhihuishuStudyAdapter

        if await page.locator(POPUP).count():
            if self._popup_adapter is None:
                self._popup_adapter = ZhihuishuStudyAdapter()
            await self._popup_adapter.process_question_popup(page, config, provider, cache)
            return
        if await page.locator('.ai-class-exercise-dialog .ques-list .item').count():
            from ..zhihuishu_mooc import process_popup

            await process_popup(page, self, config, provider, cache)
            return
        if await page.locator('#playTopic-dialog:visible .topic-item').count():
            from ..workers import solve_one_question

            for question in await ZhihuishuAdapter.extract_questions(self, page):
                await solve_one_question(page, self, config, question, provider, cache)
            return
        if not self._popup_warned:
            logger.warn("检测到校内练习弹窗；题型和提交回执尚未核实，保留供人工处理。")
            self._popup_warned = True

    async def close_question(self, page):
        completed = page.locator('.ai-class-exercise-dialog:visible .el-dialog__footer .is-finish')
        if await completed.count() and getattr(page, '_coursemate_popup_failed', None) is None:
            close = page.locator('.ai-class-exercise-dialog:visible .header-icon')
            if await close.count() == 1:
                await close.click(timeout=2000)
            return
        if self._popup_adapter is not None:
            await self._popup_adapter.close_question(page)
        if await page.locator('#playTopic-dialog:visible .topic-item').count():
            await ZhihuishuAdapter.close_question(self, page)

    async def ensure_playing(self, page):
        if not self._media_running or not await self.active_lesson_key(page) or await self.detect_question(page):
            return False
        video = page.locator(".preview-content video:visible").first
        if not await video.count() or not await video.evaluate("v => v.paused && !v.ended && v.readyState >= 2"):
            return False
        control = page.locator(".preview-content #playButton, .preview-content .vjs-play-control").first
        if not await control.count():
            return False
        await player_pointer(page, control, container=page.locator(".preview-content").first)
        return True

    async def tune_playback(self, page, speed, mute):
        if self._media_running:
            await set_media_mute(page.locator(".preview-content video:visible"), mute)

    async def get_progress(self, page):
        return await page.locator(".preview-content video:visible").evaluate_all("""ns => {
            const v=ns[0];return v && v.duration>0 && Number.isFinite(v.duration)
                ? Math.floor(v.currentTime/v.duration*100)+'%' : '';
        }""")

    async def study_unit(self, page, lesson, clock, config, provider, cache, should_stop):
        if should_stop():
            return "unconfirmed"
        if lesson.handle['mode'] == "classroom":
            logger.warn("课名及专项入口已识别；实时课堂、项目与实验需要正常人工交互，未将其当作视频完成。")
            return "unconfirmed"
        if not await self.enter_lesson(page, lesson):
            return "unconfirmed"
        sections = page.locator(".resources-detail-card .resources-section").filter(
            has=page.locator('.resources-detail-title').filter(has_text=re.compile(r"^\s*(必学资源|学习资源)\s*$")))
        if await sections.count() != 1:
            logger.warn("尚未确认必学资源区，未把选学资源或空壳页面当作课程完成。")
            return "unconfirmed"
        cards = sections.locator(RESOURCE)
        names = await cards.locator('.video-title').all_inner_texts()
        if not names and not await sections.get_by_text("暂无必学资源", exact=True).count():
            return "unconfirmed"
        try:
            for index, name in enumerate(names):
                if should_stop():
                    return "unconfirmed"
                if clock.reached(config.limit_max_minutes):
                    return "limit"
                card = cards.nth(index)
                if (await card.locator('.video-title').inner_text()) != name:
                    return "unconfirmed"
                if await card.locator('.finished-icon').filter(has_text="已完成").count():
                    continue
                # 外链、仿真、互动等没有普通内联阅读器，保留现场，不构造学习回执。
                await card.click(timeout=3000)
                await page.wait_for_function("e=>e.classList.contains('active')", arg=await card.element_handle(), timeout=10000)
                self._media_running = True
                await page.locator('.preview-content').wait_for(state="visible", timeout=15000)
                video = page.locator('.preview-content video:visible').first
                if await video.count():
                    # 卡片高亮后仍可能短暂保留上一段已结束的视频，等待本段媒体可播放再读 ended。
                    await page.wait_for_function("""() => {
                        const v=document.querySelector('.preview-content video');
                        return v && v.readyState>=2 && !v.ended;
                    }""", timeout=10000)
                    moved = asyncio.get_running_loop().time()
                    position = -1
                    while not await card.locator('.finished-icon').filter(has_text="已完成").count():
                        if should_stop() or not await self.active_lesson_key(page):
                            return "unconfirmed"
                        if clock.reached(config.limit_max_minutes):
                            return "limit"
                        if await video.evaluate('v=>v.ended'):
                            break
                        await self.ensure_playing(page)
                        current = await video.evaluate('v=>v.currentTime')
                        if current > position + .01:
                            position, moved = current, asyncio.get_running_loop().time()
                        if asyncio.get_running_loop().time() - moved > 120:
                            return "unconfirmed"
                        await asyncio.sleep(.5)
                elif not await self.read_document(page, lesson, lambda: should_stop() or clock.reached(config.limit_max_minutes)):
                    if clock.reached(config.limit_max_minutes):
                        return "limit"
                    logger.warn(f"《{name}》未确认普通阅读器，保留页面待处理。")
                    return "unconfirmed"
                self._media_running = False
                try:
                    await card.locator('.finished-icon').filter(has_text="已完成").wait_for(state='visible', timeout=10000)
                except PlaywrightError:
                    return "unconfirmed"
            # 校内掌握度另走 studentexamcom 的正常练习页，不能套公开 MOOC 判题流程。
            pending = page.locator('.right-section .btn, .to-improve').filter(has_text=re.compile(r"提升掌握度|去提升"))
            if await pending.count() and await pending.first.is_visible():
                from ..zhihuishu_assessment import open_practice

                if not await open_practice(page, pending.first, config, provider,
                                           cache if config.answer_cache else None, should_stop):
                    return "unconfirmed"
            self._finished_units.add(lesson.key)
            return "finished"
        except PlaywrightError as exc:
            logger.warn(f"校内必学资源未确认完成，保留页面：{Logger.summarize(exc)}")
            return "unconfirmed"
        finally:
            self._media_running = False

    async def read_document(self, page, lesson, should_stop):
        ppt = page.locator('.preview-content .ppt-box:visible')
        if await ppt.count():
            pages = ppt.locator('.div-img-container')
            await pages.first.wait_for(state='visible', timeout=10000)
            numbers = [int(t.strip()) for t in await pages.locator('.page-show').all_inner_texts()]
            if not numbers:
                return False
            for index, number in enumerate(numbers):
                if should_stop():
                    return False
                await pages.nth(index).click(timeout=3000)
                await page.wait_for_function("n => document.querySelector('.preview-content .ppt-box .page-current')?.textContent.trim() === String(n)",
                                             arg=number, timeout=5000)
                image = ppt.locator('img.old-img')
                if await image.count() and not await image.evaluate('i=>i.complete && i.naturalWidth>0'):
                    return False
                canvas = ppt.locator('canvas').first
                if not await image.count() and (not await canvas.count() or not await canvas.evaluate('c=>c.width>0 && c.height>0')):
                    return False
                step = ppt.locator('.next-step-btn[title="下一步"]')
                if not await step.count() or not await step.is_visible():
                    continue
                total = int((await ppt.locator('.page-total').inner_text()).strip())
                for _ in range(100):
                    if should_stop():
                        return False
                    messages = await page.locator('.el-message').evaluate_all('ns=>ns.map(n=>n.id)')
                    await step.click(timeout=3000)
                    await asyncio.sleep(.3)
                    current = int((await ppt.locator('.page-current').inner_text()).strip())
                    if current == number + 1:
                        break
                    if current != number:
                        return False
                    notices = await page.locator('.el-message:visible').evaluate_all('ns=>ns.map(n=>({id:n.id,text:n.textContent}))')
                    if number == total and any(n['id'] not in messages and '最后一页' in n['text'] for n in notices):
                        break
                else:
                    return False
            return True
        images = page.locator('.preview-content .image-preview img, .preview-content .book-content .canvas-wrapper img')
        if await images.count():
            for image in await images.all():
                if should_stop():
                    return False
                await image.scroll_into_view_if_needed(timeout=3000)
                if not await image.evaluate('i=>i.complete && i.naturalWidth>0'):
                    return False
                await asyncio.sleep(1)
            return True
        from ..zhihuishu_readers import read_pdf

        return await read_pdf(page, should_stop)
