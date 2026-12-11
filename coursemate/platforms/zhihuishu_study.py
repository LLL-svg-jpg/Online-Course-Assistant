"""智慧树新版共享学习端：使用页面目录、原生资源入口和可见完成标记。"""
from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import replace
import json
import re
from urllib.parse import parse_qs, urlparse

from playwright.async_api import Error as PlaywrightError

from ..answer.ai import match_option
from ..answer.base import AnswerResult, Option, Question, visual_identity
from ..learning_resources import media_status
from ..logger import Logger
from ..zhihuishu_knowledge import KnowledgeFeedback
from ..zhihuishu_assessment import open_practice, question_text, question_image, image_text
from .base import Lesson, register
from .zhihuishu import ZhihuishuAdapter, player_pointer

logger = Logger()
HOSTS = {"studywisdomh5.zhihuishu.com": "/study/index",
         "studyplush5.zhihuishu.com": "/index", "studyvocation.zhihuishu.com": "/"}
VIDEO_ROWS = ".catalogue .child-info.cur"
RESOURCE_ROWS = ".learning-resource .resource-list .resource-item"
POPUP = ".ai-test-question-wrapper:visible, .class-question-box:visible:has(.ques .ques-card-box .question)"
SAVE_API = "https://studyservice-api.zhihuishu.com/gateway/t/v1/popupAnswer/batchSaveLessonPopupExamSaveAnswer"
# 平台 chapter-info 组件公开的文件图标；视频另有独立的 video-icon-wrapper。
ICON_TYPES = {"893fd8041fe843668f77aefea13dba30.webp": "pdf",
              "0af76518f44b43019c6317b8448cf012.png": "office",
              "87c890f30a5b4544ab1ae2af8bb9125b.webp": "office",
              "207b2de17f0245ee8f2b176c65028a71.png": "ppt",
              "dfd77ba80b0d4ba09ec10e8d7586e678.webp": "image"}


@register
class ZhihuishuStudyAdapter(ZhihuishuAdapter):
    name = "知道智慧树（新版共享学习页）"

    def __init__(self):
        super().__init__()
        self.ui_playback = True
        self.confirm_catalog_progress = True
        self._vocation = False
        self._resource_running = False
        self._popup_lock = asyncio.Lock()
        self._submitted_popup = None
        self._assessment_config = None

    @classmethod
    def match(cls, url):
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        return (host in HOSTS and parsed.path.rstrip('/') == HOSTS[host].rstrip('/')
                and bool(parse_qs(parsed.query).get('recruitAndCourseId')))

    def _on_course(self, page):
        current, course = urlparse(page.url), urlparse(self.course_url)
        return (current.hostname == course.hostname
                and current.path.rstrip('/') == course.path.rstrip('/')
                and parse_qs(current.query).get('recruitAndCourseId') == parse_qs(course.query).get('recruitAndCourseId'))

    async def open_course(self, page, url):
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if (host not in HOSTS or parsed.path.rstrip("/") != HOSTS[host].rstrip("/")
                or not parse_qs(parsed.query).get("recruitAndCourseId")):
            logger.error("请填写新版学习页的完整课程地址，包含 recruitAndCourseId；列表页和掌握度页不能替代课程入口。")
            return "打开失败"
        self._vocation = host == "studyvocation.zhihuishu.com"
        self.course_url = url
        title = asyncio.get_running_loop().create_future()

        async def read_title(response):
            source = urlparse(response.url)
            if (source.hostname != "studyservice-api.zhihuishu.com"
                    or source.path != "/gateway/t/v1/learning/queryCourse"):
                return
            try:
                data = await response.json()
                name = data.get("data", {}).get("courseInfo", {}).get("name")
                if str(data.get("code")) == "0" and isinstance(name, str) and name.strip() and not title.done():
                    title.set_result(name.strip())
            except (ValueError, TypeError, AttributeError, PlaywrightError):
                pass

        page.on("response", read_title)
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            if not await self.is_logged_in(page):
                return "未登录"
            if not self._on_course(page):
                logger.error('页面已跳转到另一套学习入口，请使用浏览器最终显示的完整课程地址。')
                return '打开失败'
            await page.locator(".catalogue-list, .catalogue-wrapper" if self._vocation else ".catalogue") \
                .first.wait_for(state="attached", timeout=20000)
            name = await page.locator(".header .course-name").evaluate_all(
                "ns => ns.map(n=>n.textContent.trim()).find(Boolean) || ''")
            if not name:
                name = await asyncio.wait_for(title, 20)
            self._opening_lessons = await self.list_lessons(page)
            if not self._opening_lessons:
                logger.error("已读到课名，但新版目录尚未加载或当前账号无可学习内容，未以空目录当成已适配。")
                return "打开失败"
            self.course_url = page.url
            return name
        except (PlaywrightError, asyncio.TimeoutError):
            logger.error("新版课程页未能取得实际课名和可学习目录，请检查登录状态、课程权限及完整地址。")
            return "打开失败"
        finally:
            page.remove_listener("response", read_title)
            if not title.done():
                title.cancel()

    async def _rows(self, page):
        if self.course_url and not self._on_course(page):
            return []
        if self._vocation:
            return await page.locator(".catalogue-list .catalogue-item.lesson.cursor, "
                                      ".catalogue-list .catalogue-item.child.cursor").evaluate_all(r"""ns => ns.map((n,i)=>{
                const title=n.querySelector('.catalogue-item-name');
                const chapter=n.parentElement.querySelector('.tier-one')?.getAttribute('title') || '';
                return {id:String(i), title:title?.textContent.trim() || '',
                    key:chapter+'|'+(title?.getAttribute('title') || ''),
                    finished:!!n.querySelector('.finished.show'), active:n.classList.contains('active')};
            })""")
        return await page.locator(VIDEO_ROWS).evaluate_all(r"""ns => ns.map(n=>({id:n.id,
            key:n.id, title:n.querySelector('.child-info-name-text, .child-name')?.textContent.trim() || '',
            finished:!!n.querySelector('.finish-icon, .child-check'), active:n.classList.contains('current')}))""")

    async def list_lessons(self, page):
        rows = await self._rows(page)
        if any(not r['id'] or not r['key'] or not r['title'] for r in rows) \
                or len({r['key'] for r in rows}) != len(rows):
            logger.warn("新版目录尚未形成唯一小节，保留页面等待，不按位置猜测课程。")
            return []
        return [Lesson(r['title'], r, r['finished'], r['key'], "knowledge" if self._vocation else "video") for r in rows]

    def _row(self, page, row):
        if self._vocation:
            return page.locator(".catalogue-list .catalogue-item.lesson.cursor, "
                                ".catalogue-list .catalogue-item.child.cursor").nth(int(row['id']))
        return page.locator(VIDEO_ROWS + '[id=' + json.dumps(row['id']) + ']')

    async def enter_lesson(self, page, lesson):
        current = next((r for r in await self._rows(page) if r['key'] == lesson.key), None)
        if current is None or current['title'] != lesson.title:
            return False
        row = self._row(page, current)
        if not current['active']:
            await row.click(timeout=3000)
        for _ in range(30):
            if await self.active_lesson_key(page) == lesson.key:
                await self.prepare_page(page)
                return True
            await asyncio.sleep(.1)
        return False

    async def active_lesson_key(self, page):
        rows = await self._rows(page)
        active = [r['key'] for r in rows if r['active']]
        return active[0] if len(active) == 1 else ""

    async def confirm_lesson_completion(self, page, lesson):
        return any(r['key'] == lesson.key and r['title'] == lesson.title and r['finished']
                   for r in await self._rows(page))

    async def lesson_finished(self, page, lesson):
        return (await self.active_lesson_key(page) == lesson.key
                and await self.confirm_lesson_completion(page, lesson))

    async def prepare_page(self, page):
        # 只关闭有明确原生出口的非协议提示；人脸、诚信承诺和未知遮挡留给用户。
        notice = page.locator('.ai-notice-dialog:visible .btn').filter(has_text=re.compile(r'^(好的|我知道了)$'))
        if await notice.count() == 1:
            await notice.click(timeout=2000)
        reminder = page.locator('.el-dialog:visible').filter(has_text='公众号')
        later = reminder.get_by_text('下次再说', exact=True)
        if await later.count() == 1:
            await later.click(timeout=2000)

    async def ensure_playing(self, page):
        if (self._vocation and not self._resource_running or not await self.active_lesson_key(page)
                or await self.detect_question(page) or await self.detect_captcha(page)):
            return False
        video = page.locator('video').first
        if not await video.count() or not await video.evaluate('v=>v.paused && !v.error && !v.ended && !v.__coursemateManualHold'):
            return False
        for selector in ('#playButton', '.vjs-big-play-button', '.vjs-play-control'):
            button = page.locator(selector).first
            if await button.count() and await button.is_visible():
                await player_pointer(page, button, container=page.locator('#vjs_container, #container').first)
                return await self._playback_advanced(page, video)
        return False

    async def get_progress(self, page):
        return await page.locator('video').evaluate_all("""ns=>{
            const v=ns.find(n=>n.getClientRects().length);
            return v && Number.isFinite(v.duration) && v.duration>0 ? Math.floor(v.currentTime/v.duration*100)+'%' : '';
        }""")

    async def detect_question(self, page):
        return bool(await page.locator(POPUP).count()
                    or await page.locator('.ai-notice-dialog:visible .btn').count())

    async def close_question(self, page):
        root = page.locator(POPUP)
        if self._submitted_popup is None or await root.count() != 1 or not await root.locator('.submit-btn .done').count():
            return
        try:
            if not await root.evaluate('(el,saved)=>el===saved', self._submitted_popup):
                return
            close = root.locator('.close-box .icon-close, .class-header .r-tips > .icon:last-child')
            if await close.count() == 1:
                await close.click(timeout=2000)
        except PlaywrightError:
            return
        finally:
            with suppress(PlaywrightError):
                await self._submitted_popup.dispose()
            self._submitted_popup = None

    async def _popup_questions(self, root, capture=False):
        rows = root.locator('.ques .item.ques-card-box')
        result = []
        for index in range(await rows.count()):
            row = rows.nth(index)
            stem = await question_text(row.locator('.question'))
            kind = await row.locator('.type').inner_text()
            qtype = 'multiple' if '多选' in kind else 'judge' if '判断' in kind else 'single' if '单选' in kind else 'unknown'
            options, selected = [], []
            for item in await row.locator('.option').all():
                key = (await item.locator('.class-question-select').inner_text()).strip()
                options.append(Option(key, await question_text(item.locator('.answer'))))
                if await item.locator('.class-question-select.isSelect, .class-question-select.isRight').count():
                    selected.append(key)
            result.append(Question(stem, options, qtype=qtype, index=index, selected_keys=selected,
                                   visual_id=await visual_identity(row), image_data_url=(await question_image(row) or '') if capture else ''))
        return result

    async def process_lesson_knowledge(self, page, lesson, provider, should_stop, cache=None, config=None):
        config = config if config is not None else self._assessment_config
        if self._vocation or not self._on_course(page):
            return True
        if await self.active_lesson_key(page) != lesson.key and not await self.enter_lesson(page, lesson):
            return False
        buttons = page.locator('.mastery-btn:visible, .to-improve:visible, .improve-btn:visible').filter(
            has_text=re.compile(r'提升掌握度|去提升'))
        total = await buttons.count()
        for index in range(total):
            if should_stop() or config is None:
                return False
            if not await open_practice(page, buttons.nth(index), config, provider, cache, should_stop):
                return False
        return True

    async def process_question_popup(self, page, config, provider, cache):
        if not config.answer_enabled:
            return
        async with self._popup_lock:
            await self.prepare_page(page)
            roots = page.locator(POPUP)
            if await roots.count() != 1:
                return
            root = roots.first
            questions = await self._popup_questions(root, capture=True)
            signature = tuple((q.fingerprint, q.qtype) for q in questions)
            expected = [list(q.selected_keys) for q in questions]
            if not questions or await root.locator('.submit-btn .done').count():
                return
            if self._submitted_popup is not None:
                with suppress(PlaywrightError):
                    await self._submitted_popup.dispose()
                self._submitted_popup = None
            if any(q.selected_keys for q in questions):
                logger.info('新版共享随堂练习已有人工选择，保留现场供人工提交。')
                return
            feedback = KnowledgeFeedback()
            for q in questions:
                if not q.is_choice:
                    return
                q.feedback = feedback.hint(q)
                known = feedback.correct(q)
                answer = AnswerResult(option_keys=known, source='verified') if known else None
                if answer is None and config.answer_cache and not q.feedback:
                    answer = cache.get(q)
                if answer is None and provider is not None:
                    answer = await provider.solve(q)
                if not isinstance(answer, AnswerResult) or answer.empty:
                    return
                keys = match_option(answer, q)
                if (not keys or not set(keys) <= {o.key for o in q.options}
                        or q.qtype != 'multiple' and len(keys) != 1 or feedback.rejected(q, keys)):
                    return
                latest = await self._popup_questions(root)
                if (tuple((x.fingerprint, x.qtype) for x in latest) != signature
                        or [x.selected_keys for x in latest] != expected):
                    return
                for index, option in enumerate(q.options):
                    if option.key in keys:
                        await root.locator('.ques .item.ques-card-box').nth(q.index).locator('.option').nth(index).click(timeout=3000)
                selected = (await self._popup_questions(root))[q.index].selected_keys
                if set(selected) != set(keys):
                    return
                expected[q.index] = selected
            current = await self._popup_questions(root)
            if (tuple((q.fingerprint, q.qtype) for q in current) != signature
                    or [q.selected_keys for q in current] != expected or not all(q.selected_keys for q in current)):
                return
            if not (config.auto_submit or config.retry_until_correct):
                return
            capture = await root.evaluate_handle(r"""el=>{
                const state={rows:[]};
                const visible=n=>{for(let p=n;p;p=p.parentElement){const s=getComputedStyle(p);if(s.display==='none'||s.visibility==='hidden'||+s.opacity===0)return false;}return !!n.getClientRects().length;};
                const read=()=>{const rows=[...el.querySelectorAll('.ques .item.ques-card-box')].map(n=>{
                    const a=n.nextElementSibling;
                    return {stem:n.querySelector('.question')?.innerText.replace(/\s+/g,' ').trim(),
                        images:[...n.querySelectorAll('.question img')].map(i=>i.currentSrc||i.src),
                        options:[...n.querySelectorAll('.option')].map(o=>({key:o.querySelector('.class-question-select').innerText.trim(),text:o.querySelector('.answer').innerText.replace(/\s+/g,' ').trim(),images:[...o.querySelectorAll('.answer img')].map(i=>i.currentSrc||i.src)})),
                        text:a?.matches('.analyze') && visible(a) ? a.innerText : '',
                        wrong:!!a?.matches('.analyze') && visible(a) && !!a.querySelector('.analyze-box.ae')};
                });if(rows.some(r=>r.text))state.rows=rows;};
                const observer=new MutationObserver(read);observer.observe(el,{subtree:true,childList:true,attributes:true,characterData:true});
                state.stop=()=>observer.disconnect();read();return state;
            }""")
            submitted = await root.element_handle()
            try:
                async with page.expect_response(lambda r:r.url.split('?',1)[0] == SAVE_API
                                                and r.request.method == 'POST', timeout=15000) as saved:
                    await root.locator('.submit-btn .submits').click(timeout=3000)
                data = await (await saved.value).json()
                if str(data.get('code')) != '0':
                    logger.warn('新版共享随堂练习保存失败，未采用页面提前展示的答案，保留现场。')
                    return
                self._submitted_popup, submitted = submitted, None
                for row, q in zip(await capture.evaluate('s=>s.rows'), current):
                    options = [dict(key=o['key'], text=image_text(o['text'], o['images'])) for o in row['options']]
                    if image_text(row['stem'], row['images']) != q.stem or options != [dict(key=o.key,text=o.text) for o in q.options]:
                        continue
                    if row['wrong']:
                        feedback.record(q, False, row['text'])
                    match = re.search(r'正确答案[：:]\s*([A-Z](?:[\s,，、]*[A-Z])*)', row['text'])
                    keys = re.findall('[A-Z]', match[1]) if match else []
                    if keys and len(set(keys)) == len(keys) and set(keys) <= {o.key for o in q.options} and (q.qtype == 'multiple' or len(keys) == 1):
                        feedback.record(replace(q, selected_keys=keys), True)
                        if config.answer_cache:
                            cache.put(q, AnswerResult(option_keys=keys, source='verified', confidence=1.0))
                feedback.save()
                logger.info(f'新版共享随堂练习 {len(current)} 题取得保存回执；仅采用可见公布的判题反馈。')
                await self.close_question(page)
            except asyncio.CancelledError:
                raise
            except (PlaywrightError, ValueError, TypeError):
                logger.warn('新版共享随堂练习提交未确认，保留现场，不记为答对。')
            finally:
                with suppress(PlaywrightError):
                    await capture.evaluate('s=>s.stop()')
                    await capture.dispose()
                if submitted is not None:
                    with suppress(PlaywrightError):
                        await submitted.dispose()

    async def _resources(self, page):
        return await page.locator(RESOURCE_ROWS).evaluate_all("""ns=>ns.map(n=>({
            name:n.querySelector('.title-text')?.textContent.trim() || '',
            video:!!n.querySelector('.video-icon-wrapper'),
            icon:n.querySelector('.cover-wrapper > .icon')?.getAttribute('src') || '',
            finished:!!n.querySelector('.title .finished'),active:!!n.querySelector('.cover.active')}))""")

    async def study_unit(self, page, lesson, clock, config, provider, cache, should_stop):
        from ..runner import LESSON_TIMEOUT_SECONDS
        if should_stop() or not await self.enter_lesson(page, lesson):
            return 'unconfirmed'
        required = page.locator('.learning-resource .search-btn').filter(has_text=re.compile(r'^必学资源$'))
        if await required.count() != 1:
            logger.warn('本小节未取得必学资源列表，未用选学或空页面代替完成。')
            return 'unconfirmed'
        if 'active' not in (await required.get_attribute('class') or '').split():
            await required.click(timeout=3000)
        await page.locator(RESOURCE_ROWS).first.wait_for(state='visible', timeout=15000)
        resources = await self._resources(page)
        if not resources or any(not r['name'] for r in resources):
            return 'unconfirmed'
        for index, resource in enumerate(resources):
            if should_stop():
                return 'unconfirmed'
            latest = await self._resources(page)
            if [r['name'] for r in latest] != [r['name'] for r in resources] or await self.active_lesson_key(page) != lesson.key:
                return 'unconfirmed'
            if latest[index]['finished']:
                continue
            video = resource['video']
            kind = 'video' if video else ICON_TYPES.get(urlparse(resource['icon']).path.rsplit('/',1)[-1], '')
            if not kind:
                logger.warn(f"必学资源《{resource['name']}》属于需人工处理的实验、外链或未知格式，未当作完成。")
                return 'unconfirmed'
            await page.locator(RESOURCE_ROWS).nth(index).click(timeout=3000)
            await page.locator(RESOURCE_ROWS).nth(index).locator('.cover.active').wait_for(state='attached', timeout=3000)
            self._resource_running = video
            try:
                if video:
                    media = page.locator('video').first
                    await media.wait_for(state='visible', timeout=20000)
                elif not await self._read_resource_document(page, should_stop):
                    return 'unconfirmed'
                waited, ended_wait = 0, 0
                while waited <= LESSON_TIMEOUT_SECONDS:
                    if should_stop() or await self.active_lesson_key(page) != lesson.key:
                        return 'unconfirmed'
                    if config.limit_max_minutes and clock.reached(config.limit_max_minutes):
                        return 'limit'
                    latest = await self._resources(page)
                    if [r['name'] for r in latest] != [r['name'] for r in resources]:
                        return 'unconfirmed'
                    if not latest[index]['active']:
                        return 'unconfirmed'
                    if latest[index]['finished']:
                        break
                    if video:
                        ended, error = await media_status(media)
                        if error:
                            logger.warn(f"必学资源《{resource['name']}》无法播放（浏览器错误码 {error}），本节待处理。")
                            return 'unconfirmed'
                        if ended:
                            ended_wait += 1
                        else:
                            await self.ensure_playing(page)
                    else:
                        ended_wait += 1
                    if ended_wait >= 15:
                        logger.warn('资源已展示或媒体已结束，但平台尚未显示完成，保留页面。')
                        return 'unconfirmed'
                    await asyncio.sleep(1)
                    waited += 1
                else:
                    return 'unconfirmed'
            except (PlaywrightError, ValueError, TypeError):
                logger.warn('资源尚未形成可读页面或播放器，未记为完成。')
                return 'unconfirmed'
            finally:
                self._resource_running = False
        return 'finished' if await self.confirm_lesson_completion(page, lesson) else 'unconfirmed'

    async def _read_resource_document(self, page, should_stop):
        preview = page.locator('.resources-preview')
        await preview.wait_for(state='visible', timeout=15000)
        ppt = preview.locator('.ppt-box:visible .div-img-container')
        if await ppt.count():
            relevant = preview.locator('.ppt-box:visible .div-img-container.hightLight')
            if await relevant.count():
                ppt = relevant
            expected = await ppt.locator('.page-show').all_inner_texts()
            if not expected:
                return False
            for index, number in enumerate(expected):
                if should_stop():
                    return False
                await ppt.nth(index).click(timeout=3000)
                await preview.locator('.page-current').filter(has_text=re.compile('^'+re.escape(number.strip())+'$')) \
                    .wait_for(state='visible', timeout=5000)
                canvas = preview.locator('canvas').first
                if await canvas.count():
                    if not await canvas.evaluate('n=>n.width>0 && n.height>0'):
                        return False
                else:
                    image = preview.locator('img.old-img').first
                    await image.wait_for(state='visible', timeout=10000)
                    if not await image.evaluate('n=>n.complete && n.naturalWidth>0'):
                        return False
                await asyncio.sleep(.5)
                step = preview.locator('.next-step-btn[title="下一步"]')
                if await step.count() and await step.is_visible():
                    total = int((await preview.locator('.page-total').inner_text()).strip())
                    for _ in range(100):
                        if should_stop():
                            return False
                        messages = await page.locator('.el-message').evaluate_all('ns=>ns.map(n=>n.id)')
                        await step.click(timeout=3000)
                        await asyncio.sleep(.3)
                        current = int((await preview.locator('.page-current').inner_text()).strip())
                        if current == int(number)+1:
                            break
                        if current != int(number):
                            return False
                        newer = await page.locator('.el-message:visible').evaluate_all('ns=>ns.map(n=>({id:n.id,text:n.textContent}))')
                        if int(number) == total and any(m['id'] not in messages and '已经是最后一页' in m['text'] for m in newer):
                            break
                    else:
                        return False
            return True
        image = preview.locator('.images-wrap img[src]').first
        if await image.count():
            await image.wait_for(state='visible', timeout=15000)
            return not should_stop() and await image.evaluate('n=>n.complete && n.naturalWidth>0')
        document = preview.locator('.doc-box iframe[src]').first
        await document.wait_for(state='visible', timeout=15000)
        handle = await document.element_handle()
        if handle is None:
            return False
        try:
            frame = await handle.content_frame()
            if frame is None:
                return False
            await frame.wait_for_load_state('domcontentloaded', timeout=5000)
            pages = frame.locator('#viewerContainer .page[data-page-number]')
            if not await pages.count():
                logger.warn('文档预览已打开，但不是已识别的 PDF 阅读器，保留 Office/外部阅读器供人工检查。')
                return False
            for index in range(await pages.count()):
                if should_stop():
                    return False
                await pages.nth(index).scroll_into_view_if_needed(timeout=3000)
                canvas = pages.nth(index).locator('.canvasWrapper canvas').first
                await canvas.wait_for(state='visible', timeout=10000)
                if not await canvas.evaluate('n=>n.width>0 && n.height>0'):
                    return False
                await asyncio.sleep(.5)
            return not should_stop()
        finally:
            await handle.dispose()
