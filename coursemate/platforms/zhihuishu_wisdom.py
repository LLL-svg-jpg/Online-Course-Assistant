"""智慧树知识图谱公开资源页：按知识点浏览课件，练习以提交回执为准。"""
from __future__ import annotations

import asyncio
import base64
import json
import re
from urllib.parse import urlparse

from playwright.async_api import Error as PlaywrightError

from ..answer.ai import match_option
from ..answer.base import AnswerResult, Option, Question, visual_identity
from ..logger import Logger
from ..learning_resources import set_media_mute
from ..zhihuishu_knowledge import KnowledgeFeedback
from .base import Lesson, register
from .zhihuishu import ZhihuishuAdapter, player_pointer

logger = Logger()
HOSTS = ("wisdomh5.zhihuishu.com", "smartcourse.zhihuishu.com")
NODES = ".knowledge-title.is-clickable, .knowledge-item.is-clickable .knowledge-item-title .title"
MODULES = ".resource-left-nav__wrapper .nav-item"
DRAWER = ".drawer-preview.open"
QUIZ = DRAWER + " .question-preview"
SUBMIT_API = "https://kg-knowledge-graph.zhihuishu.com/knowledgegraph/gateway/t/question/submit-node-question-answer"


@register
class ZhihuishuWisdomAdapter(ZhihuishuAdapter):
    name = "知道智慧树（知识图谱课程）"

    def __init__(self):
        super().__init__()
        self.ui_playback = True
        self._units = []
        self._viewed = set()
        self._active_unit = ""
        self._media_running = False
        self._unit_busy = False
        self._resources_url = ""
        self._map_uid = ""
        self._practice_feedback = None

    @classmethod
    def match(cls, url):
        return (urlparse(url).hostname or "").lower() in HOSTS

    async def open_course(self, page, url):
        self._units.clear()
        self._viewed.clear()
        self._active_unit = ""
        parsed = urlparse(url)
        course = re.fullmatch(r"/course/[^/]+/(\d+)/?", parsed.path)
        node = re.fullmatch(r"/mapSourceFullScreen/(\d+)/(\d+)(?:/\d+)?/?", parsed.path)
        if not course and not node:
            logger.error("此地址不是具体知识图谱课程或知识点页面，请从课程详情进入后复制地址。")
            return "打开失败"
        self._map_uid = course[1] if course else node[2]
        await page.goto(url, wait_until="domcontentloaded", timeout=45000)
        if not await self.is_logged_in(page):
            return "未登录"
        if course:
            await page.locator("#navBar").wait_for(state="visible", timeout=20000)
            title = await page.locator(".course-title, .course-name").evaluate_all(
                "nodes => nodes.map(n => n.textContent.trim()).find(Boolean) || ''")
            if "/course/resources/" not in page.url:
                await page.locator("#navBar").get_by_text("教学资源", exact=True).click(timeout=3000)
            await page.locator(".teaching-resources").wait_for(state="visible", timeout=20000)
            await self._wait_resources(page)
            self._resources_url = page.url
        else:
            await page.locator("#knowledgeRes, #testQuestion, .info-basic-content").first.wait_for(
                state="visible", timeout=20000)
            await page.locator('.directory-content .directory-item').first.wait_for(
                state="attached", timeout=20000)
            title = await page.title()
            name = await page.locator('.header-name').inner_text(timeout=10000)
            self._units = [dict(module="", index=0, title=name.strip(), url=page.url, key="node:" + node[1])]
            self._resources_url = ""
        if not title or title.strip() in ("智慧树", "知识图谱协同构建"):
            logger.error("课程内容已打开，但未读到具体课名，未以平台名称代替。")
            return "打开失败"
        logger.info("当前为知识图谱公开资源预览；浏览和练习回执不等同校内班级进度、掌握度或学分。")
        return title.strip()

    async def prepare_page(self, page):
        # 公开页不确认加入课程、退课、订阅或协议；未知遮挡保留给用户。
        return None

    async def _wait_resources(self, page):
        theme = page.locator('.teaching-resources .btn-item').filter(has_text='主题模式')
        if await theme.is_visible() and 'is-btn-act' not in (await theme.get_attribute('class') or ''):
            await theme.click(timeout=3000)
        await page.locator(MODULES).first.wait_for(state="visible", timeout=20000)

    async def _select_module(self, page, name):
        await page.locator(MODULES).filter(has_text=re.compile(r"^\s*" + re.escape(name) + r"\s*$")) \
            .click(timeout=3000)
        await page.wait_for_function(
            "name => document.querySelector('.module-title')?.textContent.trim() === name",
            arg=name, timeout=15000)
        await page.locator(NODES).first.wait_for(state="visible", timeout=15000)

    async def list_lessons(self, page):
        if not self._units and self._resources_url:
            modules = await page.locator(MODULES).all_inner_texts()
            for name in modules:
                name = name.strip()
                await self._select_module(page, name)
                names = await page.locator(NODES).all_inner_texts()
                for index, title in enumerate(names):
                    title = " ".join(title.split())
                    if title:
                        self._units.append(dict(module=name, index=index, title=title,
                                                key=f"unit:{len(self._units)}"))
            logger.info(f"知识图谱目录：{len(modules)} 个模块、{len(self._units)} 个可打开的知识点/单元。")
        return [Lesson(u['title'], u, u['key'] in self._viewed, u['key'], "knowledge") for u in self._units]

    async def enter_lesson(self, page, lesson):
        self._media_running = False
        unit = lesson.handle
        if self._resources_url:
            if page.url != self._resources_url:
                await page.goto(self._resources_url, wait_until="domcontentloaded", timeout=45000)
                await self._wait_resources(page)
            await self._select_module(page, unit['module'])
            node = page.locator(NODES).nth(unit['index'])
            if " ".join((await node.inner_text()).split()) != unit['title']:
                logger.warn("知识点目录已变化，未点击原位置的其它内容。")
                return False
            async with page.expect_popup(timeout=10000) as opened:
                await node.click(timeout=3000)
            popup = await opened.value
            try:
                await popup.wait_for_url("**/mapSourceFullScreen/**", timeout=10000)
                url = popup.url
                parsed = urlparse(url)
                match = re.fullmatch(r"/mapSourceFullScreen/(\d+)/(\d+)(?:/\d+)?/?", parsed.path)
                if parsed.hostname not in HOSTS or not match or match[2] != self._map_uid:
                    return False
                unit['url'] = url
            finally:
                await popup.close()
            # 保持同一个学习页，使暂停、验证和停止仍由现有后台协程统一协调。
            await page.goto(unit['url'], wait_until="domcontentloaded", timeout=45000)
        elif page.url != unit['url']:
            await page.goto(unit['url'], wait_until="domcontentloaded", timeout=45000)
        await page.locator("#knowledgeRes, #testQuestion, .info-basic-content").first.wait_for(
            state="visible", timeout=20000)
        # 右侧目录在资源和题目加载之后生成；仅看到外壳会把仍在加载的节点当成空页面。
        await page.locator('.directory-content .directory-item').first.wait_for(
            state="attached", timeout=20000)
        self._active_unit = lesson.key
        return True

    async def active_lesson_key(self, page):
        return self._active_unit if "/mapSourceFullScreen/" in page.url else ""

    async def ensure_playing(self, page):
        if not self._media_running or await super().detect_question(page):
            return False
        video = page.locator(DRAWER + " .source-video-content:visible video").first
        if not await video.count() or not await video.evaluate("v => v.paused && !v.ended && v.readyState >= 2"):
            return False
        await player_pointer(page, page.locator(DRAWER + " .vjs-play-control"),
                             container=page.locator(DRAWER + " .video-js"))
        return True

    async def tune_playback(self, page, speed, mute):
        if not self._media_running:
            return
        video = page.locator(DRAWER + " .source-video-content:visible video").first
        if not await video.count():
            return
        # 静音不更改播放进度或平台计时；倍速只选择播放器公开提供的档位。
        await set_media_mute(video, mute)
        option = page.locator(DRAWER + f' .speedList .speedTab[rate="{speed:g}"]')
        if not await option.count() or abs(await video.evaluate("v => v.playbackRate") - speed) < .01:
            return
        box = page.locator(DRAWER + " .speedBox")
        await player_pointer(page, box, hover=True, container=page.locator(DRAWER + " .video-js"))
        await player_pointer(page, option, reveal=box, container=page.locator(DRAWER + " .video-js"))

    async def detect_question(self, page):
        return False if self._unit_busy else await super().detect_question(page)

    async def get_progress(self, page):
        return await page.locator(DRAWER + " video").evaluate_all("""nodes => {
            const v = nodes.find(v => v.getClientRects().length);
            return v && Number.isFinite(v.duration) && v.duration > 0
                ? `${Math.floor(v.currentTime / v.duration * 100)}%` : '';
        }""")

    async def lesson_finished(self, page, lesson):
        return lesson.key in self._viewed

    async def _close_preview(self, page):
        drawer = page.locator(DRAWER)
        if await drawer.count():
            await drawer.locator(".close-btn").click(timeout=3000)
            await drawer.wait_for(state="hidden", timeout=3000)
            await page.locator('.el-overlay.is-drawer:has(.drawer-preview)').wait_for(
                state="hidden", timeout=3000)

    async def read_document(self, page, lesson, should_stop):
        ppt = page.locator(DRAWER + " .ppt-box:visible")
        if await ppt.count():
            thumbnails = ppt.locator(".div-img-container")
            await thumbnails.first.wait_for(state="visible", timeout=15000)
            relevant = ppt.locator(".div-img-container.hightLight")
            pages = relevant if await relevant.count() else thumbnails
            expected = [int(x.strip()) for x in await pages.locator('.page-show').all_inner_texts()]
            if not expected:
                return False
            for index, number in enumerate(expected):
                if should_stop():
                    return False
                await pages.nth(index).click(timeout=3000)
                await page.wait_for_function("n => document.querySelector('.drawer-preview.open .ppt-box .page-current')?.textContent.trim() === String(n)",
                                             arg=number, timeout=5000)
                canvas = ppt.locator('canvas').first
                if await canvas.count():
                    await canvas.wait_for(state="visible", timeout=10000)
                    if not await canvas.evaluate('e => e.width > 0 && e.height > 0'):
                        return False
                else:
                    image = ppt.locator('img.old-img')
                    await image.wait_for(state='visible', timeout=10000)
                    if not await image.evaluate('e => e.complete && e.naturalWidth > 0'):
                        return False
                await asyncio.sleep(1)
                step = ppt.locator('.next-step-btn[title="下一步"]')
                if await step.is_visible():
                    total = int((await ppt.locator('.page-total').inner_text()).strip())
                    # 动态PPT的缩略图会回到动画起点，必须逐步展示到下一页/末页提示。
                    # 只使用网站按钮；无法确认结束时保留课件，不把重复点击算作已读。
                    for _ in range(100):
                        if should_stop():
                            return False
                        warnings = await page.locator('.el-message').evaluate_all('ns => ns.map(n=>n.id)')
                        await step.click(timeout=3000)
                        await asyncio.sleep(.5)
                        current = int((await ppt.locator('.page-current').inner_text()).strip())
                        if current == number + 1:
                            break
                        if current != number:
                            return False
                        new_messages = await page.locator('.el-message:visible').evaluate_all(
                            'ns => ns.map(n=>({id:n.id,text:n.textContent}))')
                        if number == total and any(m['id'] not in warnings and '已经是最后一页' in m['text'] for m in new_messages):
                            break
                    else:
                        logger.warn("PPT 分步动画未能确认结束，保留课件供人工检查。")
                        return False
                logger.progress(f"{lesson.title[:20]} 浏览页:", str(number))
            return not should_stop()
        ebook = page.locator(DRAWER + " .ebookContent:visible .canvas-wrapper")
        if await ebook.count():
            for index in range(await ebook.count()):
                if should_stop():
                    return False
                row = ebook.nth(index)
                await row.scroll_into_view_if_needed(timeout=3000)
                await row.locator("img").first.wait_for(state="visible", timeout=5000)
                await page.wait_for_function("id => { const i = document.getElementById(id)?.querySelector('img'); return i && i.complete && i.naturalWidth > 0; }",
                                             arg=await row.get_attribute('id'), timeout=10000)
                await asyncio.sleep(1)
            return not should_stop()
        frame_element = page.locator(DRAWER + " .source-doc-content:visible iframe")
        if await frame_element.count():
            frame = await (await frame_element.element_handle()).content_frame()
            if frame is not None:
                # PDF.js 页面按需渲染，逐页滚动并确认画布，不能仅用文档加载事件记完成。
                pages = frame.locator(".pdfViewer .page")
                await pages.first.wait_for(state="attached", timeout=15000)
                total = await pages.count()
                for index in range(total):
                    if should_stop():
                        return False
                    row = pages.nth(index)
                    await row.scroll_into_view_if_needed(timeout=5000)
                    await row.locator('canvas').first.wait_for(state="visible", timeout=10000)
                    await asyncio.sleep(1)
                return total > 0 and not should_stop()
        image = page.locator(DRAWER + " .source-img-content:visible img, " + DRAWER + " .diagram-box:visible .diagram-image")
        if await image.count():
            await image.first.wait_for(state="visible", timeout=10000)
            return bool(await image.first.evaluate("e => e.complete && e.naturalWidth > 0"))
        logger.warn("此课件的阅读器尚未识别，保留页面供人工处理；未记为已读。")
        return False

    async def _watch_resource(self, page, lesson, should_stop, config):
        video = page.locator(DRAWER + " .source-video-content:visible video").first
        if await page.locator(DRAWER + " .ablePlayerError:visible").count():
            logger.warn("平台报告视频文件不可用，未记为播放完成。")
            return False
        await video.wait_for(state="visible", timeout=15000)
        self._media_running = True
        stalled = 0
        previous = -1
        try:
            while not should_stop():
                if await self.detect_captcha(page):
                    await asyncio.sleep(.5)
                    continue
                if await super().detect_question(page):
                    logger.warn("预览视频出现了独立弹题，已暂停推进，保留题目供人工确认。")
                    return False
                state = await video.evaluate("v => ({time:v.currentTime, duration:v.duration, ended:v.ended})")
                if state['ended'] and state['duration'] and state['time'] > 0:
                    return True
                if await page.locator(DRAWER + " .ablePlayerError:visible").count():
                    return False
                await self.tune_playback(page, config.speed, config.mute)
                await self.ensure_playing(page)
                stalled = stalled + 1 if state['time'] == previous else 0
                previous = state['time']
                if stalled >= 60:
                    logger.warn("知识点视频 60 秒未推进，保留现场，未记为播放完成。")
                    return False
                await asyncio.sleep(1)
            return False
        finally:
            self._media_running = False
            if await video.count() and await video.evaluate('v => !v.paused && !v.ended'):
                try:
                    await player_pointer(page, page.locator(DRAWER + ' .vjs-play-control'),
                                         container=page.locator(DRAWER + ' .video-js'))
                except PlaywrightError:
                    logger.warn("当前视频暂停未获确认，请留意浏览器播放状态。")

    async def _read_practice(self, page, index):
        box = page.locator(QUIZ)
        stem = " ".join((await box.locator('.question-stem .stem').first.inner_text()).split())
        kind = await box.locator('.question-type').first.inner_text()
        qtype = "multiple" if "多选" in kind else "judge" if "判断" in kind else "single" if "单选" in kind else "fill" if "填空" in kind else "unknown"
        options, selected = [], []
        rows = box.locator('ul.radio-view > li, ul.checkbox-view > li')
        for i in range(await rows.count()):
            row = rows.nth(i)
            key = chr(65 + i)
            options.append(Option(key, " ".join((await row.locator('.preStyle').inner_text()).split())))
            if await row.locator('input').is_checked():
                selected.append(key)
        question = Question(stem, options, qtype=qtype, context="chapter", visual_id=await visual_identity(box.locator('.question-detail')), index=index, selected_keys=selected)
        if await box.locator('.stem img,.stem svg,.stem canvas').count():
            question.image_data_url = "data:image/png;base64," + base64.b64encode(await box.locator('.question-detail').screenshot()).decode('ascii')
        blanks = await box.locator('.object-fill-input').count()
        if blanks > 1:
            question.feedback = f"此题有 {blanks} 个填空。请将 text 填为按空格顺序排列、长度为 {blanks} 的 JSON 字符串数组。"
        return question

    async def _solve_practice(self, page, index, provider, cache, config, should_stop):
        if should_stop():
            return False
        if self._practice_feedback is None:
            self._practice_feedback = KnowledgeFeedback()
        feedback = self._practice_feedback
        identity = None
        for attempt in range(1, 4):
            if should_stop():
                return False
            await page.locator('#testQuestion .test-question-container').nth(index).click(timeout=3000)
            await page.locator(QUIZ + ' .question-detail').wait_for(state="visible", timeout=15000)
            question = await self._read_practice(page, index)
            current = feedback.identity(question)
            if should_stop() or not question.stem or question.qtype == "unknown" or identity not in (None, current):
                logger.warn("测评题型未适配或题目已经变化，保留页面，未自动提交。")
                return False
            identity = current
            status = await self._answer_practice(page, question, provider, cache, config, should_stop, feedback)
            if status == "correct":
                await self._close_preview(page)
                return True
            if status != "wrong" or should_stop():
                return False
            if attempt == 3:
                logger.warn("知识点测评作答3次仍未判对，保留结果，未记为完成。")
                return False
            await self._close_preview(page)
            logger.info(f"知识点测评按网站反馈重做，第 {attempt + 1}/3 次。")
        return False

    async def _answer_practice(self, page, question, provider, cache, config, should_stop, feedback):
        inputs = page.locator(QUIZ + ' .object-fill-input')
        if question.selected_keys or (await inputs.count() and any(await inputs.evaluate_all("ns => ns.map(n=>n.value)"))):
            logger.warn("测评已有选择或填空，已保留，未覆盖人工答案。")
            return "unconfirmed"
        hint = feedback.hint(question)
        question.feedback = "\n".join(x for x in (question.feedback, hint) if x)
        known = feedback.correct(question) if question.is_choice else feedback.correct_text(question)
        result = AnswerResult(option_keys=known, source='verified') if question.is_choice and known else (
            AnswerResult(text=known, source='verified') if known else None)
        if result is None and not hint and config.answer_cache and cache is not None:
            result = cache.get(question)
        if result is None and provider is not None:
            task = asyncio.create_task(provider.solve(question))
            try:
                while not task.done():
                    if should_stop():
                        return "unconfirmed"
                    await asyncio.wait({task}, timeout=.25)
                result = await task
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        if should_stop() or not isinstance(result, AnswerResult) or result.empty:
            return "unconfirmed"
        current = await self._read_practice(page, question.index)
        if (current.fingerprint != question.fingerprint or current.selected_keys
                or await inputs.evaluate_all("ns => ns.some(n=>n.value)")):
            return "unconfirmed"
        keys = match_option(result, question) if question.is_choice else []
        answer_text = ""
        if question.is_choice:
            if not keys or not set(keys) <= {o.key for o in question.options} or (question.qtype != 'multiple' and len(keys) != 1):
                return "unconfirmed"
            if feedback.rejected(question, keys):
                logger.warn("AI重复了网站已判错的选项组合，未再次提交。")
                return "unconfirmed"
            labels = page.locator(QUIZ + ' .radio-view li label, ' + QUIZ + ' .checkbox-view li label')
            for i, option in enumerate(question.options):
                if option.key in keys:
                    await labels.nth(i).click(timeout=3000)
            if set((await self._read_practice(page, question.index)).selected_keys) != set(keys):
                return "unconfirmed"
        else:
            count = await inputs.count()
            try:
                values = [result.text.strip()] if count == 1 else json.loads(result.text)
            except ValueError:
                return "unconfirmed"
            if not count or not isinstance(values, list) or len(values) != count or any(not isinstance(v, str) or not v.strip() for v in values):
                return "unconfirmed"
            answer_text = values[0] if count == 1 else json.dumps(values, ensure_ascii=False)
            if feedback.rejected(question, [], answer_text):
                logger.warn("AI重复了网站已判错的填空答案，未再次提交。")
                return "unconfirmed"
            for i, value in enumerate(values):
                await inputs.nth(i).fill(value)
            if await inputs.evaluate_all('ns => ns.map(n=>n.value)') != values:
                return "unconfirmed"
        if not config.auto_submit or should_stop():
            logger.info("知识点测评已填写；未开启自动提交，保留页面供你确认。")
            return "unconfirmed"
        if (await self._read_practice(page, question.index)).fingerprint != question.fingerprint:
            return "unconfirmed"
        async with page.expect_response(lambda r: r.url.split('?', 1)[0] == SUBMIT_API and r.request.method == 'POST', timeout=15000) as pending:
            await page.locator(QUIZ + ' .next-btns').filter(has_text=re.compile(r'^\s*提交\s*$')).click(timeout=3000)
        receipt = await (await pending.value).json()
        if str(receipt.get('code')) != '200':
            logger.warn("知识点测评未取得成功回执，未将答案展示或弹窗关闭当成提交成功。")
            return "unconfirmed"
        if (await self._read_practice(page, question.index)).fingerprint != question.fingerprint:
            return "unconfirmed"
        await page.locator(QUIZ + ' .answer-tips').wait_for(state="visible", timeout=5000)
        correct = await page.locator(QUIZ + ' .right-answer-tips:visible').count() == 1
        wrong = await page.locator(QUIZ + ' .error-answer-tips:visible').count() == 1
        if correct == wrong:
            return "unconfirmed"
        analysis = await page.locator(QUIZ + ' .question-answer:visible').evaluate_all(r"""ns => ns.filter(n =>
            n.querySelector(':scope > .title')?.textContent.trim() === '【答案解析】')
            .map(n=>n.querySelector('pre')?.innerText || '').join('\n')""")
        question.selected_keys = keys
        feedback.record(question, correct, analysis, answer_text=answer_text)
        feedback.save()
        logger.info(f"知识点测评第 {question.index + 1} 题：网站提交回执成功，" + ("网站判定正确。" if correct else "网站判定错误，已保留解析。"))
        if correct and cache is not None and config.answer_cache:
            cache.put(question, AnswerResult(option_keys=keys, text=result.text,
                option_texts=[o.text for o in question.options if o.key in keys],
                confidence=1.0, reasoning="公开练习提交成功且网站已判对", source="verified"))
        return "correct" if correct else "wrong"

    async def study_unit(self, page, lesson, clock, config, provider, cache, should_stop):
        self._unit_busy = True
        bound_url = None
        def stopped():
            return (should_stop() or clock.reached(config.limit_max_minutes)
                    or (bound_url is not None and page.url != bound_url))
        try:
            if stopped() or not await self.enter_lesson(page, lesson):
                return "limit" if clock.reached(config.limit_max_minutes) else "unconfirmed"
            bound_url = page.url
            rows = page.locator('#learnList .resources-item')
            names = await rows.locator('h5').all_inner_texts()
            description = page.locator('.desc_text')
            if await description.count():
                await description.last.scroll_into_view_if_needed(timeout=3000)
                await asyncio.sleep(1)
            logger.info(f"知识点《{lesson.title}》：{len(names)} 份必要资源，{await page.locator('#notLearnList .resources-item').count()} 份拓展资源（不作为必要任务代交）。")
            for index, name in enumerate(names):
                if stopped():
                    return "limit" if clock.reached(config.limit_max_minutes) else "unconfirmed"
                if (await rows.nth(index).locator('h5').inner_text()).strip() != name.strip():
                    return "unconfirmed"
                await rows.nth(index).locator('.video-wrap').click(timeout=3000)
                try:
                    await page.locator(DRAWER).wait_for(state="visible", timeout=10000)
                    await page.locator(', '.join(DRAWER + ' ' + selector for selector in (
                        '.source-video-content:visible', '.ppt-box:visible',
                        '.ebookContent:visible .canvas-wrapper', '.source-doc-content:visible iframe',
                        '.source-img-content:visible', '.diagram-box:visible'))).first.wait_for(
                            state="visible", timeout=15000)
                except PlaywrightError:
                    logger.warn(f"必要资源《{name.strip()}》未打开平台阅读器，可能是外链实验或不可用资源；未记为完成。")
                    return "unconfirmed"
                resource = Lesson(name.strip(), None)
                if await page.locator(DRAWER + ' .source-video-content:visible').count():
                    done = await self._watch_resource(page, resource, stopped, config)
                else:
                    done = await self.read_document(page, resource, stopped)
                if not done:
                    return "limit" if clock.reached(config.limit_max_minutes) else "unconfirmed"
                await self._close_preview(page)
            questions = await page.locator('#testQuestion .test-question-container').count()
            if not names and not questions and not await description.count():
                logger.warn("此知识点未展示必要资源、描述或测评，未将空页面记为已浏览。")
                return "unconfirmed"
            if questions and not config.answer_enabled:
                logger.info("知识点必要资源已浏览，自动答题关闭，测评保留待处理。")
                return "unconfirmed"
            for index in range(questions):
                if stopped() or not await self._solve_practice(page, index, provider, cache, config, stopped):
                    return "limit" if clock.reached(config.limit_max_minutes) else "unconfirmed"
            self._viewed.add(lesson.key)
            logger.info(f"《{lesson.title}》公开必要资源和测评已核对；不代表校内课程计分或掌握度已达标。")
            return "finished"
        except PlaywrightError as exc:
            logger.warn(f"知识图谱资源处理未确认，保留页面：{Logger.summarize(exc)}")
            return "unconfirmed"
        finally:
            self._unit_busy = False
            self._media_running = False
