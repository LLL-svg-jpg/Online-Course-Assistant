"""智慧树新版播放页的批量 AI 随堂练习；保存回执不等同判题正确。"""
from __future__ import annotations

import asyncio
from dataclasses import replace
from contextlib import suppress
import re

from playwright.async_api import Error as PlaywrightError

from .answer.ai import match_option
from .answer.base import AnswerResult, Option, Question, visual_identity
from .logger import Logger
from .zhihuishu_knowledge import KnowledgeFeedback
from .zhihuishu_assessment import question_text, question_image, image_text

logger = Logger()
ROW_SEL = ".ai-class-exercise-dialog .ques-list .item"
SAVE_API = "https://studyservice-api.zhihuishu.com/gateway/t/v1/popupAnswer/batchSaveLessonPopupExamSaveAnswer"


async def _capture_feedback(page):
    # 原页面在请求前展示答案、回执到达后立即关窗。只暂存可见DOM，成功回执后才采用。
    return await page.locator('.ai-class-exercise-dialog').evaluate_handle(r"""el => {
        const state = {rows: []};
        const visible = node => {
            for (let p=node; p; p=p.parentElement) {
                const css=getComputedStyle(p);
                if (css.display==='none' || css.visibility==='hidden' || +css.opacity===0) return false;
            }
            return !!node.getClientRects().length;
        };
        const read = () => {
            const rows=[...el.querySelectorAll('.ques-list .item')].map(row=>({
                stem: row.querySelector('.question-info')?.innerText.replace(/\s+/g,' ').trim(),
                images:[...row.querySelectorAll('.question-info img')].map(i=>i.currentSrc||i.src),
                options: [...row.querySelectorAll('.option')].map(n=>({
                    key:n.querySelector('.class-question-select')?.innerText.trim(),
                    text:n.querySelector('.answer')?.innerText.replace(/\s+/g,' ').trim(),
                    images:[...n.querySelectorAll('.answer img')].map(i=>i.currentSrc||i.src)})),
                text:[...row.children].filter(n=>visible(n) && !n.matches('.option,.type,.question-info')
                    && !n.querySelector('.question-info')).map(n=>n.innerText).join('\n'),
                wrong:[...row.querySelectorAll('.class-question-select.isError')].some(visible)
            }));
            if(rows.some(r=>r.text || r.wrong)) state.rows=rows;
        };
        const observer=new MutationObserver(read);
        observer.observe(el,{subtree:true,childList:true,attributes:true,characterData:true});
        state.stop=()=>observer.disconnect();read();return state;
    }""")


def _save_feedback(rows, questions, feedback, cache):
    changed = False
    for row, question in zip(rows, questions):
        options = [dict(key=o['key'],text=image_text(o['text'],o.get('images',[]))) for o in row['options']]
        if (image_text(row['stem'],row.get('images',[])) != question.stem or options != [dict(key=o.key,text=o.text) for o in question.options]
                or not question.is_choice):
            continue
        match = re.search(r"(?:^|\n)\s*正确答案[：:]\s*([A-Z](?:[\s,，、]*[A-Z])*)\s*(?:\n|$)", row['text'])
        keys = re.findall(r'[A-Z]', match[1]) if match else []
        if keys and (len(set(keys)) != len(keys) or not set(keys) <= {o.key for o in question.options}
                     or question.qtype != 'multiple' and len(keys) != 1):
            keys = []
        if feedback is not None and question.selected_keys and (row['wrong'] or keys and set(question.selected_keys) != set(keys)):
            feedback.record(question, False, row['text'])
            changed = True
        if not keys:
            continue
        if feedback is not None:
            feedback.record(replace(question, selected_keys=keys), True)
            changed = True
        if cache is not None:
            cache.put(question, AnswerResult(option_keys=keys,
                option_texts=[o.text for o in question.options if o.key in keys], confidence=1.0,
                reasoning='网站已提交页面公布正确答案', source='verified'))
    if changed:
        feedback.save()


async def cache_visible_answers(page, questions, cache) -> None:
    completed = page.locator(".ai-class-exercise-dialog .el-dialog__footer .is-finish")
    if not await completed.count() or not await completed.first.is_visible():
        return
    capture = await _capture_feedback(page)
    try:
        _save_feedback(await capture.evaluate('s=>s.rows'), questions, None, cache)
    finally:
        with suppress(PlaywrightError):
            await capture.evaluate('s=>s.stop()')
            await capture.dispose()


async def extract_questions(page, capture=False) -> list[Question]:
    questions = []
    rows = page.locator(ROW_SEL)
    for index in range(await rows.count()):
        row = rows.nth(index)
        stem = await question_text(row.locator('.question-info'))
        type_text = await row.locator(".type").inner_text()
        qtype = ("multiple" if "多选" in type_text else "judge" if "判断" in type_text
                 else "single" if "单选" in type_text else "unknown")
        options, selected = [], []
        nodes = row.locator(".option")
        for i in range(await nodes.count()):
            node = nodes.nth(i)
            key = (await node.locator(".class-question-select").inner_text()).strip()
            options.append(Option(key, await question_text(node.locator('.answer'))))
            if await node.locator(".class-question-select.isSelect").count():
                selected.append(key)
        questions.append(Question(stem, options, qtype=qtype, index=index, selected_keys=selected,
                                  visual_id=await visual_identity(row), image_data_url=(await question_image(row) or '') if capture else ''))
    return questions


async def process_popup(page, adapter, config, provider, cache, feedback=None) -> None:
    questions = await extract_questions(page, capture=True)
    if not questions:
        return
    signature = tuple(q.fingerprint for q in questions)
    completed = page.locator('.ai-class-exercise-dialog .el-dialog__footer .is-finish')
    if await completed.count() and await completed.first.is_visible():
        if getattr(page, '_coursemate_popup_failed', None) == signature:
            return
        if config.answer_cache and getattr(page, '_coursemate_popup_saved', None) == signature:
            await cache_visible_answers(page, questions, cache)
        await adapter.close_question(page)
        return
    feedback = feedback if feedback is not None else KnowledgeFeedback()
    page._coursemate_popup_failed = None
    for question in questions:
        if question.selected_keys:
            continue
        if not question.is_choice:
            logger.warn("新版随堂练习题型未识别，保留题目供人工处理。")
            continue
        question.feedback = feedback.hint(question)
        known = feedback.correct(question)
        result = AnswerResult(option_keys=known, source='verified') if known else None
        if result is None and config.answer_cache and not question.feedback:
            result = cache.get(question)
        if result is None and provider is not None:
            result = await provider.solve(question)
        if not isinstance(result, AnswerResult) or result.empty:
            logger.warn("新版随堂练习没有参考答案，保留题目，不猜测或强行关闭。")
            continue
        keys = set(match_option(result, question))
        valid = {option.key for option in question.options}
        if not keys or not keys <= valid or (question.qtype != "multiple" and len(keys) != 1):
            continue
        if feedback.rejected(question, keys):
            logger.warn('新版随堂练习AI重复了网站已判错的答案，未再次提交。')
            continue
        row = page.locator(ROW_SEL).nth(question.index)
        latest = await extract_questions(page)
        if (len(latest) != len(questions) or latest[question.index].fingerprint != question.fingerprint
                or latest[question.index].selected_keys):
            return
        for index, option in enumerate(question.options):
            if option.key in keys:
                await row.locator(".option").nth(index).click(timeout=3000)
    current = await extract_questions(page)
    if ([q.fingerprint for q in current] != [q.fingerprint for q in questions]
            or not all(q.selected_keys for q in current)):
        logger.warn("新版随堂练习仍有未确认选中的题目，未提交，保留页面。")
        return
    if not (config.auto_submit or config.retry_until_correct):
        logger.info("新版随堂练习已填写，按设置保留供人工提交。")
        return
    button = page.locator(".ai-class-exercise-dialog .el-dialog__footer") \
        .get_by_role("button", name="提交作答", exact=True)
    if not await button.count() or not await button.is_enabled():
        await adapter.close_question(page)
        return
    capture = await _capture_feedback(page)
    page._coursemate_popup_failed = signature
    try:
        async with page.expect_response(
            lambda r: r.url.split('?', 1)[0] == SAVE_API and r.request.method == 'POST',
            timeout=15000,
        ) as pending:
            await button.click(timeout=3000)
        data = await (await pending.value).json()
        if str(data.get('code')) != '0':
            logger.warn("新版随堂练习未取得有效保存回执，不记为答对。")
            return
        page._coursemate_popup_saved = signature
        page._coursemate_popup_failed = None
        _save_feedback(await capture.evaluate('s=>s.rows'), current, feedback,
                       cache if config.answer_cache else None)
        logger.info(f"新版随堂练习 {len(current)} 题已提交并取得保存回执；不将保存或关闭当成判对。")
        # 该批量弹窗只提供“已提交”，没有原生重答入口；下次出现同题复用网站反馈。
        await adapter.close_question(page)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warn(f"新版随堂练习提交未确认，保留现场：{Logger.summarize(exc)}")
    finally:
        with suppress(PlaywrightError):
            await capture.evaluate('s=>s.stop()')
            await capture.dispose()
