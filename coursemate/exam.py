"""学习通独立考试页（与课程章节测验分开处理）。"""
from __future__ import annotations

import asyncio
import base64
import re
from urllib.parse import urlsplit

from playwright.async_api import Page

from .answer.ai import match_option
from .answer.base import AnswerProvider, AnswerResult, Option, Question, visual_identity
from .answer.cache import AnswerCache
from .logger import Logger
from .exam_review import question_count_matches, review_answer
from .zhihuishu_assessment import is_submit_button
from .course_work import LAYOUTS,control_values,fill_work_question,read_work_question,text_controls

logger = Logger()
QUESTION_SEL = ".questionLi:visible"
OPTION_SEL = ".answerBg .answer_p"
NEXT_SEL = '[onclick*="getTheNextQuestion(1)"]'


def is_exam_url(url: str) -> bool:
    """只认学习通独立考试路径，避免把普通课程误当考试。"""
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    return (host == "chaoxing.com" or host.endswith(".chaoxing.com")) and "/exam/test/" in parsed.path.lower()


async def _option_input(row, option, index: int, option_count: int):
    """新版考试可用自绘选项，旧版则有原生 radio/checkbox。"""
    selector = 'input[type="radio"], input[type="checkbox"]'
    for scope in (option, option.locator("xpath=..")):
        inputs = scope.locator(selector)
        if await inputs.count() == 1:
            return inputs.first
    for scope_selector in (".Cy_ulBottom", ".answerBg"):
        inputs = row.locator(scope_selector).locator(selector)
        if await inputs.count() == option_count:
            return inputs.nth(index)
    return None


async def _selected(option, native_input=None) -> bool:
    if native_input is not None:
        return await native_input.is_checked()
    return bool(await option.evaluate("""el => {
        const parent = el.parentElement;
        const box = parent && parent.querySelectorAll('.answer_p').length === 1 ? parent : el;
        return !!box.querySelector('input:checked, [aria-checked="true"], [class*="check_answer"]')
            || box.matches('[aria-checked="true"], .selected, .checked, [class*="check_answer"]');
    }"""))


async def extract_exam_questions(page: Page, capture_image: bool = True, *, only_index=None) -> list[Question]:
    questions: list[Question] = []
    rows = page.locator(QUESTION_SEL)
    for index in (range(await rows.count()) if only_index is None else (only_index,)):
        row = rows.nth(index)
        title = row.locator(
            ".splitS-left .mark_name, .mark_name, :scope > h3, :scope > p, "
            ":scope > div:not(.answerBg,.stem_answer,.mark_answer):not(:has(.answer_p))"
        ).first
        if not await title.count():
            continue
        stem = " ".join((await title.inner_text()).split())
        type_field = row.locator('input[name^="type"]').first
        raw_type = await type_field.get_attribute("value") if await type_field.count() else ""
        visible_type = re.search(r"[（(]\s*(单选题|多选题|判断题)\s*[，,）)]", (await row.inner_text())[:200])
        if visible_type:
            raw_type = {"单选题":"0", "多选题":"1", "判断题":"3"}[visible_type[1]]
        elif raw_type in ("", "0") and await row.locator('.answerBg input[type="checkbox"]').count():
            raw_type = "1"
        if raw_type in {'2','4','5','6','7','8','9','10','11','17'}:
            question=await read_work_question(row,LAYOUTS[0],index,capture=capture_image)
            question.context='exam'
            questions.append(question)
            continue
        qtype = {"0": "single", "1": "multiple", "3": "judge"}.get(raw_type or "", "unknown")
        options: list[Option] = []
        selected: list[str] = []
        option_rows = row.locator(OPTION_SEL)
        option_count = await option_rows.count()
        for option_index in range(option_count):
            option = option_rows.nth(option_index)
            raw_text = " ".join((await option.inner_text()).split())
            match = re.match(r"^([A-Z])[.、．\s]+(.+)$", raw_text, re.I)
            key = (match.group(1).upper() if match else chr(ord("A") + option_index))
            options.append(Option(key, match.group(2) if match else raw_text))
            if await _selected(option, await _option_input(row, option, option_index, option_count)):
                selected.append(key)
        image_data_url = ""
        if capture_image:
            try:
                png = await row.screenshot(type="png")
                image_data_url = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
            except Exception:
                pass
        questions.append(Question(
            stem=stem or f"考试第 {index + 1} 题", options=options, qtype=qtype,
            context="exam", index=index, selected_keys=selected,
            visual_id=await visual_identity(row), image_data_url=image_data_url,
        ))
    return questions


async def fill_exam_answer(page: Page, question: Question, keys: list[str], number: int = 0) -> bool:
    current = await extract_exam_questions(page, False, only_index=question.index)
    if not current or current[0].fingerprint != question.fingerprint or current[0].selected_keys:
        logger.warn(f"考试本轮第 {number or question.index + 1} 题已变化或已有作答，不覆盖。")
        return False
    row = page.locator(QUESTION_SEL).nth(question.index)
    options = row.locator(OPTION_SEL)
    option_count = await options.count()
    inputs = [await _option_input(row, options.nth(i), i, option_count)
              for i in range(option_count)]
    wanted = {key.upper() for key in keys}
    if not wanted or not wanted <= {opt.key for opt in question.options}:
        return False
    if question.qtype != "multiple" and len(wanted) != 1:
        return False
    for index, opt in enumerate(question.options):
        if opt.key in wanted:
            await options.nth(index).click(timeout=3000)
            native = inputs[index]
            if native is not None and not await native.is_checked():
                await native.evaluate("el => el.click()")
    await asyncio.sleep(0.3)  # 等待页面自己的选择/保存事件处理完成
    current = await extract_exam_questions(page, False, only_index=question.index)
    if not current or current[0].fingerprint != question.fingerprint or set(current[0].selected_keys) != wanted:
        logger.warn(f"考试本轮第 {number or question.index + 1} 题选中状态无法确认，保留页面供人工检查。")
        return False
    save = row.locator('[onclick*="saveQuestion"]').first
    if await save.count() and await save.is_visible() and not await is_submit_button(save):
        await save.click(timeout=3000)
    hidden = row.locator('input[type="hidden"][name^="answer"]:not([name^="answertype"])')
    if await hidden.count() and not any([
        (await hidden.nth(i).input_value()).strip()
        for i in range(await hidden.count())
    ]):
        await asyncio.sleep(0.5)
        if not any([
            (await hidden.nth(i).input_value()).strip()
            for i in range(await hidden.count())
        ]):
            logger.warn(f"考试本轮第 {number or question.index + 1} 题页面选项已亮起，但答案字段仍为空，不能确认写入。")
            return False
    return True


async def _answer_visible(page: Page, questions: list[Question], provider: AnswerProvider | None,
                          cache: AnswerCache, use_cache: bool, number_base: int) -> tuple[int, int]:
    answered = 0
    for question in questions:
        number = number_base + question.index + 1
        row = page.locator(QUESTION_SEL).nth(question.index)
        if question.selected_keys or (question.qtype == 'fill' and
                (values := await control_values(await text_controls(row))) and all(values)):
            answered += 1
            review_answer(number, question, existing=True)
            continue
        if not question.is_choice and question.qtype != 'fill':
            review_answer(number, question)
            continue
        result = cache.get(question) if use_cache else None
        if result is None and provider:
            result = await provider.solve(question)
        if not isinstance(result, AnswerResult) or result.empty:
            review_answer(number, question)
            continue
        if question.qtype == 'fill':
            current = await extract_exam_questions(page, False, only_index=question.index)
            filled = bool(current and current[0].fingerprint == question.fingerprint
                          and await fill_work_question(row, LAYOUTS[0], question, result))
        else:
            keys = match_option(result, question)
            filled = bool(keys and (question.qtype != "multiple" or len(keys) >= 2)
                          and await fill_exam_answer(page, question, keys, number))
        review_answer(number, question, result, filled=filled)
        answered += int(filled)
    return answered, len(questions)


async def study_exam(page: Page, url: str, provider: AnswerProvider | None,
                     cache: AnswerCache, use_cache: bool, auto_submit: bool,
                     should_stop) -> bool:
    """只在可识别的考试页作答；不点击开考或验证码。"""
    await page.goto(url, wait_until="domcontentloaded")
    try:
        await page.locator(QUESTION_SEL).first.wait_for(state="visible", timeout=12000)
    except Exception:
        logger.warn("考试题目未出现；可能尚未开考、需要验证或页面结构不同，请人工检查。")
        return False
    logger.info("已识别学习通独立考试。仅填写最终答案，不执行换答案试错。", shift=True)
    total_seen = total_answered = 0
    seen_pages: set[tuple[str, ...]] = set()
    for _ in range(300):
        if should_stop():
            return False
        before = await extract_exam_questions(page, capture_image=bool(provider))
        signature = tuple(q.fingerprint for q in before)
        if not signature or len(before) != await page.locator(QUESTION_SEL).count():
            logger.warn("考试题目结构无法识别，已停止翻页，保留页面供人工检查。")
            return False
        if signature in seen_pages:
            logger.warn("考试页面没有出现新题，已停止翻页以免循环。")
            return False
        seen_pages.add(signature)
        answered, count = await _answer_visible(page, before, provider, cache, use_cache, total_seen)
        total_seen += count
        total_answered += answered
        current = await extract_exam_questions(page, False)
        if (tuple(q.fingerprint for q in current) != signature
                or await page.locator(QUESTION_SEL).count() != count):
            logger.warn("考试页面题目发生变化，停止翻页，请人工核对。")
            return False
        next_button = page.locator(NEXT_SEL).first
        if (count != 1 or not await next_button.count()
                or not await next_button.is_visible() or not await next_button.is_enabled()
                or await is_submit_button(next_button)):
            if count == 1 and answered:
                await asyncio.sleep(0.8)
                final_state = await extract_exam_questions(page, capture_image=False)
                text_ready=bool(final_state and final_state[0].qtype=='fill' and all(await control_values(await text_controls(page.locator(QUESTION_SEL).first))))
                if (not final_state or final_state[0].fingerprint != signature[0]
                        or not (final_state[0].selected_keys or text_ready)):
                    logger.warn(f"考试本轮第 {total_seen} 题页面选项未保持选中，请人工补答。")
                    return False
                else:
                    hidden = page.locator(QUESTION_SEL).first.locator(
                        'input[type="hidden"][name^="answer"]:not([name^="answertype"])'
                    )
                    if await hidden.count() and not any([
                        (await hidden.nth(i).input_value()).strip()
                        for i in range(await hidden.count())
                    ]):
                        logger.warn(f"考试本轮第 {total_seen} 题选项可见，但答案字段仍为空，请人工确认保存。")
                        return False
            break
        await next_button.click(timeout=3000)
        for _ in range(20):
            if should_stop():
                return False
            await asyncio.sleep(0.25)
            current = await extract_exam_questions(page, capture_image=False)
            if current and tuple(q.fingerprint for q in current) != signature:
                break
        else:
            logger.warn("点击下一题后题目未变化，已停止，防止重复作答。")
            return False
    else:
        return False
    logger.info(f"考试本轮已查看 {total_seen} 题，确认填写 {total_answered} 题，请核对后手动交卷。", shift=True)
    return await question_count_matches(page, total_answered, exam=True) and total_seen == total_answered
