"""智慧树新版测评组件；通过可见控件作答，以网站回执和公布的解析确认结果。"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
from dataclasses import dataclass, replace
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError

from .answer.ai import match_option
from .answer.base import AnswerResult, Option, Question, visual_identity
from .learning_resources import ready_images
from .logger import Logger
from .exam_review import question_count_matches, review_answer
from .zhihuishu_knowledge import KnowledgeFeedback

logger = Logger()
SUBMISSION_WARNING = re.compile(r'未(?:作|回)?答|漏[题答]|还有.*题.*未|期末考试|期中考试|正式考试')
SMART_HOSTS = {'smartcoursestudent.zhihuishu.com', 'ai-smart-course-student-pro.zhihuishu.com'}
COURSE_HOSTS = {'fusioncourseh5.zhihuishu.com', 'studywisdomh5.zhihuishu.com'}


def assessment_kind(url):
    p = urlsplit(url)
    host, path = (p.hostname or '').lower(), p.path.rstrip('/')
    if host == 'zhihuishu.com' or host.endswith('.zhihuishu.com'):
        if path == '/atHomeworkExam/stu/homeworkQ/exerciseList':
            return 'campus-homework'
        if path == '/atHomeworkExam/stu/examQ/examexercise':
            return 'campus-exam'
    if host == 'studentexamcomh5.zhihuishu.com' and re.fullmatch(r'/studentReviewTestOrExam(?:/[^/?#]+)*', path):
        return 'practice'
    if host == 'smartcourseexam.zhihuishu.com' and re.fullmatch(r'/ReviewExam(?:/[^/?#]+)*', path):
        return 'homework'
    if host == 'examloop.zhihuishu.com' and path == '/exam':
        return 'exam'
    if host in COURSE_HOSTS | SMART_HOSTS:
        if re.search(r'/(?:pointOfMastery|point)(?:/|$)', path):
            return 'result'
        if re.search(r'/(?:examPreview|examAnalysis)(?:/|$)', path):
            return 'preview'
        if host in COURSE_HOSTS and path == '/exam':
            return 'practice'
        if re.fullmatch(r'/study/(?:mastery|analysis)', path) or re.fullmatch(
                r'/singleCourse/(?:mastery|gradeAnalysis)/[^/]+/[^/]+', path):
            return 'panel'
        if re.search(r'/masteryHistory(?:/|$)', path):
            return 'history'
    if host == 'polymas.com' or host.endswith('.polymas.com'):
        if re.search(r'/exam-hub/[^/]+(?:/[^/]+)*/stu/answer-training$', path):
            return 'training'
        if re.search(r'/stu-hike/stuHomeworkDo(?:/|$)', path) or re.search(r'/stu/answer-homework(?:/|$)', path):
            return 'homework'
        if re.search(r'/stu-exam/answer-exam(?:/|$)', path):
            return 'exam'
    return ''


@dataclass(frozen=True)
class Layout:
    row: str
    kind: str
    stem: str
    options: str
    inputs: str
    cards: str = ''
    next: str = ''


LAYOUTS = (
    Layout('.questionContent', '.letterSortNum', '.questionName .centent-pre',
           '.radio-view li.clearfix, .checkbox-views label.el-checkbox', '.fillAnswer input, .fillAnswer textarea',
           '[role="treeitem"] .font-sec-style-node', '.next-topic.next-t'),
    Layout('.exam-item .question-item', '.quest-type', '.quest-title .option-name',
           'label.el-radio, label.el-checkbox', '.fillAnswer input, .fillAnswer textarea',
           '.answer-card .list .item', '.next-btn:not(.disabled)'),
    Layout('.question-area-content', r'div.flex.items-center.mb-\[16px\]',
           r'div.flex-1 .mb-\[32px\] .text-mainText.font-medium',
           'label.user-select.group', 'div.real-editor [contenteditable="true"], div.real-editor textarea',
           '.grid.grid-cols-7 > button'),
    Layout('.q_main', '.question_score', '.question-topic', 'label', 'input[type="text"], textarea',
           '.card_ul .card_li', '.check_btn:not(.is-disabled)'),
    Layout('div:has(> .questionContent)', '.questionTit', ':scope > .questionContent',
           '.optionUl label', 'textarea.questiontextarea, textarea.ShortAnswer-textarea, '
           '.questiontextarea textarea, .ShortAnswer-textarea textarea',
           next='span.Topicswitchingbtn:nth-child(2):not(.disabled):not(.is-disabled):not([aria-disabled="true"])'),
    Layout('.question-item', '.title-box, .combination-title', '.qeustion-content, .combination-content',
           '.option-item', '.vditor-reset[contenteditable="true"], textarea'),
)


def image_text(text, sources):
    for source in sources:
        text += ' [题图:' + hashlib.sha256(source.encode()).hexdigest()[:16] + ']'
    return text.strip()


async def question_text(locator):
    """图片也进入题目身份，避免纯图片题被缓存视为同一道空白题。"""
    parts = []
    for node in await locator.all():
        text = ' '.join((await node.inner_text()).split())
        images = await node.locator('img').evaluate_all('ns=>ns.map(n=>n.currentSrc||n.src)')
        parts.append(image_text(text, images))
    return ' '.join(parts).strip()


async def question_scope(row):
    if await row.evaluate("n=>n.matches('.reading_answer,.filling_answer')"):
        parent = row.locator('xpath=ancestor::*[contains(concat(" ",normalize-space(@class)," ")," questionLi ") or contains(concat(" ",normalize-space(@class)," ")," TiMu ")][1]')
        if await parent.count():return parent
    return row


async def question_image(row, should_stop=lambda: False):
    row = await question_scope(row)
    media = row.locator('img:visible, canvas:visible, svg:visible, math:visible, [class*="formula"]:visible, .font-cxsecret:visible')
    if not await media.count():
        return ''
    if not await ready_images(row, should_stop):
        return None
    try:
        png = await row.screenshot(timeout=5000)
    except PlaywrightTimeoutError:
        return None
    return 'data:image/png;base64,' + base64.b64encode(png).decode('ascii')


async def find_layout(page):
    for layout in LAYOUTS:
        rows = page.locator(layout.row + ':visible').filter(has=page.locator(layout.stem))
        if await rows.count():
            return layout
    return None


async def selected(option):
    return await option.evaluate("""n=>!!n.querySelector('input:checked,.is-checked,.checkedIcon') ||
        n.matches('.is-checked,.checked,.selected,.active,[aria-checked="true"]')""")


async def option_text(option):
    content = option.locator('.preStyle, .centent-pre, .option-content')
    text = await question_text(content if await content.count() else option)
    return re.sub(r'^[A-Z]\s*[.、．]\s*', '', text)


async def read_question(row, layout, index=0, capture=True):
    kind = ' '.join(await row.locator(layout.kind).all_inner_texts())
    qtype = ('multiple' if '多选' in kind else 'judge' if '判断' in kind else 'single' if '单选' in kind
             else 'fill' if any(label in kind for label in ('填空', '问答', '简答', '名词解释')) else 'unknown')
    stem = await question_text(row.locator(layout.stem))
    options, chosen = [], []
    if qtype != 'fill':
        for i, option in enumerate(await row.locator(layout.options).all()):
            key = chr(65 + i)
            options.append(Option(key, await option_text(option)))
            if await selected(option):
                chosen.append(key)
    blanks = await row.locator(layout.inputs).count() if qtype == 'fill' else 0
    return Question(stem, options, qtype=qtype, context='chapter', index=index,
                    selected_keys=chosen, blank_count=blanks, visual_id=await visual_identity(row),
                    image_data_url=(await question_image(row) or '') if capture else '')


def plain_fraction(value):
    text = value.strip()
    for start, end in (('$$', '$$'), ('$', '$'), (r'\(', r'\)'), (r'\[', r'\]')):
        if text.startswith(start) and text.endswith(end):
            text = text[len(start):-len(end)].strip()
            break
    match = re.fullmatch(r'(-?)\s*\\[dt]?frac\s*\{\s*(-?\d+)\s*\}\s*\{\s*(\d+)\s*\}', text)
    if match and match[3].lstrip('0'):
        negative = bool(match[1]) != match[2].startswith('-')
        return ('-' if negative else '') + match[2].lstrip('-') + '/' + match[3]
    return value


def blank_values(text, count):
    if count == 1 and '###' not in text:
        values = [text.strip()]
        if text.strip().startswith('['):
            try:
                parsed = json.loads(text)
            except ValueError:
                pass
            else:
                if isinstance(parsed, list) and all(isinstance(v, str) for v in parsed):
                    values = parsed
    else:
        try:
            values = json.loads(text)
        except ValueError:
            values = text.split('###')
    if (not isinstance(values, list) or len(values) != count
            or not all(isinstance(v, str) and v.strip() for v in values)):
        return []
    return [plain_fraction(value) for value in values]


async def input_values(inputs):
    return await inputs.evaluate_all('ns=>ns.map(n=>n.isContentEditable?n.innerText:n.value)')


async def fill_question(row, layout, question, result):
    current = await read_question(row, layout, capture=False)
    if current.fingerprint != question.fingerprint or current.selected_keys:
        return False
    if question.qtype == 'fill':
        inputs = row.locator(layout.inputs)
        values = blank_values(result.text, await inputs.count())
        if not values or any(await input_values(inputs)):
            return False
        for node, value in zip(await inputs.all(), values):
            await node.fill(value, timeout=3000)
        return (await input_values(inputs) == values
                and (await read_question(row, layout, capture=False)).fingerprint == question.fingerprint)
    keys = match_option(result, question)
    if (not keys or not set(keys) <= {o.key for o in question.options}
            or question.qtype != 'multiple' and len(keys) != 1):
        return False
    for node, opt in zip(await row.locator(layout.options).all(), question.options):
        if (opt.key in keys) != await selected(node) and (question.qtype == 'multiple' or opt.key in keys):
            icon = node.locator('i.iconfont')
            await (icon if await icon.count() == 1 else node).click(timeout=3000)
    current = await read_question(row, layout, capture=False)
    return current.fingerprint == question.fingerprint and set(current.selected_keys) == set(keys)


async def solve_row(row, layout, provider, cache, feedback, should_stop, number=0):
    q = await read_question(row, layout, capture=False)
    if should_stop() or not q.stem or q.qtype == 'unknown':
        if number:
            review_answer(number, q)
        return False
    if q.selected_keys or q.qtype == 'fill' and any(await input_values(row.locator(layout.inputs))):
        if number:
            review_answer(number, q, existing=True)
        else:
            logger.info('新版测评已有作答，保留原答案。')
        return bool(q.selected_keys or all(await input_values(row.locator(layout.inputs))))
    q.feedback = feedback.hint(q)
    keys, text = feedback.correct(q), feedback.correct_text(q)
    answer = AnswerResult(option_keys=keys, text=text, source='verified') if keys or text else None
    if answer is None and cache is not None and not q.feedback:
        answer = cache.get(q)
    if answer is None and provider is not None:
        image = await question_image(row, should_stop)
        if image is None or should_stop():
            logger.warn('测评题图尚未完整加载，保留题目。')
            return False
        q.image_data_url = image
        if image:
            q.visual_id = await visual_identity(row)
        answer = await provider.solve(q)
    if should_stop() or not isinstance(answer, AnswerResult) or answer.empty:
        if number:
            review_answer(number, q)
        return False
    keys = match_option(answer, q) if q.is_choice else []
    if q.is_choice and (not keys or number and q.qtype == 'multiple' and len(keys) < 2):
        if number:
            review_answer(number, q, answer)
        return False
    text = answer.text if q.qtype == 'fill' else ''
    if feedback.rejected(q, keys, text) or (text and feedback.rejected(q, keys, plain_fraction(text))):
        logger.warn('新版测评答案与网站已判错记录相同，停止重复提交。')
        return False
    filled = await fill_question(row, layout, q, answer)
    if number:
        review_answer(number, q, answer, filled=filled)
    return filled


async def is_submit_button(button):
    return await button.evaluate("e=>/交卷|提交|完成作答/.test([e.innerText,e.value,e.getAttribute('aria-label')].join(' '))")


async def submission_allowed(page, answered):
    return await question_count_matches(page, answered)


async def assessment_complete(page, layout, answered, visible, *, exam=False):
    rows = page.locator(layout.row + ':visible')
    if layout.row == '.exam-item .question-item' and await page.locator('.exam-item:visible:not(:has(.question-item:visible))').count():
        return False
    if not visible or await rows.count() != visible or not await question_count_matches(page, answered, exam=exam):
        return False
    for row in await rows.all():
        q = await read_question(row, layout, capture=False)
        if not q.stem:
            return False
        if q.qtype == 'fill':
            values = await input_values(row.locator(layout.inputs))
            if not values or not all(value.strip() for value in values):
                return False
        elif not q.selected_keys:
            return False
    return True


async def solve_questions(page, provider, cache, feedback, should_stop, *, check_submit=False):
    await page.locator(','.join(x.row + ':visible' for x in LAYOUTS)).first.wait_for(state='visible', timeout=20000)
    layout = await find_layout(page)
    if layout is None or await page.locator('[mode="REVIEW_MODE"]').count():
        return False
    exam = assessment_kind(page.url) in ('exam', 'campus-exam')
    cards = page.locator(layout.cards) if layout.cards else None
    total = await cards.count() if cards is not None else 0
    if total:
        # 题号卡能处理刷新后从中途开始和最后两题内容相同的情况。
        for index in range(total):
            if should_stop():
                return False
            rows = page.locator(layout.row + ':visible').filter(has=page.locator(layout.stem))
            previous = await rows.all_inner_texts()
            types = ' '.join(await rows.locator(layout.kind).all_inner_texts())
            current = re.match(r'\s*(\d+)\s*[.、．]', types)
            if current is None or int(current[1]) != index+1:
                await cards.nth(index).click(timeout=3000)
            for _ in range(150):
                active = await cards.nth(index).evaluate("""e=>e.matches('.active,.current,.is-current,[aria-selected="true"]') ||
                    !!e.closest('.is-current,[aria-selected="true"]')""")
                types = ' '.join(await rows.locator(layout.kind).all_inner_texts())
                number = re.match(r'\s*(\d+)\s*[.、．]', types)
                ready = int(number[1]) == index+1 if number else active or await rows.all_inner_texts() != previous
                if await rows.count() == total or ready:
                    break
                if should_stop():
                    return False
                await asyncio.sleep(.1)
            else:
                return False
            row = rows.nth(index) if await rows.count() == total else rows.first
            if not await solve_row(row, layout, provider, cache, feedback, should_stop, index + 1 if exam else 0):
                return False
        if check_submit or exam:
            return (await cards.count() == total
                    and await assessment_complete(page, layout, total, await rows.count(), exam=exam))
        return True
    seen = set()
    answered = 0
    training = assessment_kind(page.url) == 'training'
    for _ in range(500):
        if should_stop():
            return False
        rows = page.locator(layout.row + ':visible').filter(has=page.locator(layout.stem))
        identity = tuple([(await read_question(row, layout, capture=False)).fingerprint for row in await rows.all()])
        if identity in seen or not identity:
            return False
        seen.add(identity)
        for number, row in enumerate(await rows.all(), answered + 1):
            if training and await row.locator('.stu-score-show:visible').count():
                continue
            if not await solve_row(row, layout, provider, cache, feedback, should_stop, number if exam else 0):
                return False
        answered += len(identity)
        nxt = page.locator(layout.next + ':visible') if layout.next else page.get_by_role('button', name='下一题', exact=True)
        if (not await nxt.count() or not await nxt.first.is_enabled()
                or await is_submit_button(nxt.first)):
            return not (check_submit or exam) or await assessment_complete(page, layout, answered, len(identity), exam=exam)
        await nxt.first.click(timeout=3000)
        for _ in range(40):
            if should_stop():
                return False
            rows = page.locator(layout.row + ':visible').filter(has=page.locator(layout.stem))
            newer = tuple([(await read_question(row, layout, capture=False)).fingerprint for row in await rows.all()])
            if newer != identity:
                break
            await asyncio.sleep(.1)
        else:
            return False
    return False


async def mastery_rate(page):
    try:
        texts = await page.locator('.charts-label-rate:visible, .point-mastery .rate:visible').all_inner_texts()
    except PlaywrightError as exc:
        if 'Execution context was destroyed' not in str(exc):
            raise
        await page.wait_for_load_state('domcontentloaded', timeout=15000)
        return None
    for text in texts:
        match = re.fullmatch(r'\s*(\d+(?:\.\d+)?)\s*%\s*', text)
        if match:
            return float(match[1])
    return None


async def submit_questions(page, should_stop):
    buttons = page.locator('.reviewDone:visible, .exam .header .submit:visible').filter(
        has_text=re.compile(r'^(提交|提交试卷|交卷|提交答案|完成作答)$'))
    if not await buttons.count():
        buttons = page.get_by_role('button', name=re.compile(r'^(提交|提交试卷|交卷|提交答案|完成作答)$'))
    if should_stop() or await buttons.count() != 1:
        return False
    receipts = []
    success = page.locator('.el-message--success:visible, .submit-success:visible').filter(
        has_text=re.compile(r'^(提交成功|交卷成功|作业提交成功|试卷已提交成功)[！!。]?$'))
    before = await success.count()
    previous_rate = await mastery_rate(page)

    async def receipt(response):
        path = urlsplit(response.url)
        host = path.hostname or ''
        if (response.request.method != 'POST' or not re.search(r'submit|handin|reviewDone', path.path, re.I)
                or not (host.endswith('.zhihuishu.com') or host == 'polymas.com' or host.endswith('.polymas.com'))):
            return
        try:
            data = await response.json()
            if isinstance(data, dict):
                receipts.append(response.ok and (str(data.get('code')) in ('0', '200') or data.get('success') is True)
                                and data.get('success') is not False and data.get('data') is not False)
        except (PlaywrightError, ValueError):
            pass

    page.on('response', receipt)
    try:
        await buttons.click(timeout=3000)
        for _ in range(150):
            if should_stop():
                return False
            dialog = page.locator('.el-message-box:visible, [role="dialog"]:visible')
            if await dialog.count():
                content = ' '.join(await dialog.all_inner_texts())
                if SUBMISSION_WARNING.search(content):
                    return False
                confirm = dialog.get_by_role('button', name=re.compile(r'^(确定|确认|确认提交|确定交卷)$'))
                if await confirm.count() == 1:
                    await confirm.click(timeout=3000)
                    await dialog.wait_for(state='hidden', timeout=3000)
            if receipts:
                return receipts[0]
            if await success.count() > before:
                return True
            if previous_rate is None and assessment_kind(page.url) == 'result' and await mastery_rate(page) is not None:
                return True
            await asyncio.sleep(.1)
        logger.warn('新版测评未取得网站提交回执，保留现场。')
        return False
    finally:
        page.remove_listener('response', receipt)


async def read_preview(page, feedback, cache):
    rows = page.locator('.exam-preview .exam-item:visible')
    learned = 0
    for row in await rows.all():
        kind = ' '.join(await row.locator('.quest-type').all_inner_texts())
        qtype = 'multiple' if '多选' in kind else 'judge' if '判断' in kind else 'single' if '单选' in kind else 'fill' if '填空' in kind else 'unknown'
        stem = await question_text(row.locator('.quest-title .option-name, .questionName .centent-pre'))
        option_rows = row.locator('label.el-radio, label.el-checkbox, .option-item, .answer-option')
        if not await option_rows.count():
            option_rows = row.locator('.letterSort').locator('..')
        options = [Option(chr(65+i), await option_text(n)) for i,n in enumerate(await option_rows.all())]
        chosen = [o.key for node,o in zip(await option_rows.all(),options) if await selected(node)]
        q = Question(stem, options, qtype=qtype, context='chapter', selected_keys=chosen, visual_id=await visual_identity(row))
        answer = ' '.join(await row.locator('.answer-title:visible').all_inner_texts())
        verdict = ' '.join(await row.locator('.question-result:visible').all_inner_texts())
        wrong = '回答错误' in verdict or bool(await row.locator('.question-result.error:visible').count())
        explanation = ' '.join(await row.locator('.jie-xi .html-v-analysis:visible, .analysis-content:visible').all_inner_texts())
        if qtype == 'fill' and stem:
            blanks = await row.locator('.fillAnswer li').count()
            q.blank_count = blanks
            text = re.sub(r'^(参考答案|正确答案)\s*[：:]\s*', '', answer).strip()
            values = await input_values(row.locator('.fillAnswer input, .fillAnswer textarea'))
            if values and all(values) and wrong:
                previous = json.dumps(values, ensure_ascii=False) if len(values)>1 else values[0]
                feedback.record(q, False, explanation, answer_text=previous)
                learned += 1
            if values := blank_values(text, blanks or 1):
                text = json.dumps(values, ensure_ascii=False) if len(values)>1 else values[0]
                feedback.record(q, True, answer_text=text)
                learned += 1
            continue
        if q.is_choice and chosen:
            if wrong:
                feedback.record(q, False, explanation)
                learned += 1
            elif '回答正确' in verdict:
                feedback.record(q, True)
                learned += 1
        match = re.search(r'(?:参考答案|正确答案)\s*[：:]\s*([A-Z](?:[\s,，、]*[A-Z])*)\s*$', answer)
        if q.is_choice and match:
            keys = re.findall('[A-Z]', match[1])
            if set(keys) <= {o.key for o in options} and (qtype == 'multiple' or len(keys) == 1):
                feedback.record(replace(q, selected_keys=keys), True)
                if cache is not None:
                    cache.put(q, AnswerResult(option_keys=keys, source='verified', confidence=1))
                learned += 1
    if learned:
        feedback.save()
    return learned


async def run_assessment(page, config, provider, cache, should_stop, practice=False, feedback=None):
    feedback = feedback if feedback is not None else KnowledgeFeedback()
    practice = practice or assessment_kind(page.url) in ('practice', 'result', 'preview', 'history')
    for attempt in range(3):
        if should_stop() or not config.answer_enabled:
            return False
        kind = assessment_kind(page.url)
        rate = await mastery_rate(page)
        if rate == 100:
            return True
        if kind == 'history':
            improve = page.locator('.improve-btn:visible')
            if await improve.count() != 1:
                return False
            await improve.click(timeout=3000)
        elif kind == 'result' or rate is not None:
            analysis = page.locator('.line1-count-link:visible')
            if await analysis.count() != 1:
                return False
            await analysis.click(timeout=3000)
            await page.locator('.exam-preview .exam-item').first.wait_for(state='visible', timeout=15000)
        if assessment_kind(page.url) == 'preview' or await page.locator('.exam-preview:visible').count():
            learned = await read_preview(page, feedback, cache)
            if not (practice and config.retry_until_correct and learned):
                return False
            retry = page.locator('.exam-preview .submit:visible').filter(has_text=re.compile(r'重新答题|重做|再试'))
            if await retry.count() != 1:
                return False
            await retry.click(timeout=3000)
        manual = kind in ('campus-homework', 'campus-exam', 'training')
        auto = not manual and kind != 'exam' and (config.auto_submit or practice and config.retry_until_correct)
        if not await solve_questions(page, provider, cache, feedback, should_stop, check_submit=auto):
            return False
        if kind in ('exam', 'campus-exam'):
            logger.info('正式考试页面已填写，保存状态请在网页核对，需手动交卷。')
            return manual
        if manual:
            logger.info('已处理当前页面可识别的题目，保留页面供核对。')
            return True
        if not auto or assessment_kind(page.url) in ('exam', 'campus-exam'):
            logger.info('新版测评已填写，按设置保留页面供检查和提交。')
            return False
        if not await submit_questions(page, should_stop):
            return False
        if not practice:
            return True
        for _ in range(100):
            if should_stop():
                return False
            if await mastery_rate(page) == 100:
                return True
            if assessment_kind(page.url) in ('result', 'preview') or await mastery_rate(page) is not None:
                break
            await asyncio.sleep(.1)
        if not config.retry_until_correct:
            return False
    return await mastery_rate(page) == 100


async def open_practice(page, button, config, provider, cache, should_stop):
    if not config.answer_enabled or should_stop():
        return False
    origin = page.url
    opened = []
    def remember_popup(target):
        opened.append(target)
    page.on('popup', remember_popup)
    try:
        await page.locator('video').evaluate_all('ns=>ns.forEach(v=>v.pause())')
        await button.click(timeout=3000)
        for _ in range(150):
            if should_stop():
                return False
            target = opened[0] if opened else page
            if assessment_kind(target.url) or await find_layout(target) is not None:
                break
            await asyncio.sleep(.1)
        else:
            return False
        confirmed = await run_assessment(target, config, provider, cache, should_stop, practice=True)
        if not confirmed or should_stop():
            logger.warn('掌握度尚未确认达到 100%，保留测评页面。')
            return False
        if target is not page:
            await target.close()
            await page.reload(wait_until='domcontentloaded')
        elif page.url != origin:
            await page.goto(origin, wait_until='domcontentloaded')
        return True
    finally:
        page.remove_listener('popup', remember_popup)


async def run_mastery_panel(page, config, provider, cache, should_stop):
    if not config.answer_enabled:
        return False
    previous = ''
    for _ in range(500):
        if should_stop():
            return False
        await page.locator('.item-box:visible, .custom-content:visible').first.wait_for(state='visible', timeout=15000)
        rows = page.locator('.item-box:visible')
        if not await rows.count():
            rows = page.locator('.custom-content:visible')
        target = None
        for row in await rows.all():
            text = await row.inner_text()
            if '免考' in text or re.search(r'(?<![\d.])100(?:\.0+)?\s*%', text):
                continue
            if await row.evaluate("n=>n.matches('.gray,.pink')") or re.search(r'\d+(?:\.\d+)?\s*%', text):
                target = row
                break
            return False
        if target is None:
            return True
        identity = await target.inner_text()
        if identity == previous:
            logger.warn('测评已返回，但知识点面板尚未更新完成状态，保留页面。')
            return False
        previous = identity
        await target.hover(timeout=3000)
        button = target.get_by_text(re.compile(r'^(去提升|提升掌握度)$'))
        if not await button.count():
            button = page.locator('.el-popover:visible, .el-popper:visible').get_by_text(re.compile(r'^(去提升|提升掌握度)$'))
        if await button.count() != 1 or not await open_practice(page, button, config, provider, cache, should_stop):
            return False
    return False
