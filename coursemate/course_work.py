"""学习通及智慧职教的已知作业组件，使用正常输入与网站可见回执。"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import re
import time
from urllib.parse import urlsplit
from playwright.async_api import Error

from .answer.ai import match_option
from .answer.base import AnswerResult, Option, Question, normalize, visual_identity
from .learning_resources import ready_images
from .logger import Logger
from .exam_review import question_count_matches, review_answer
from .zhihuishu_assessment import (SUBMISSION_WARNING, blank_values, is_submit_button,
                                    question_image, question_scope, question_text)

logger = Logger()


def work_kind(url):
    p = urlsplit(url)
    host, path = p.hostname or '', p.path.rstrip('/')
    if host == 'chaoxing.com' or host.endswith('.chaoxing.com'):
        if path == '/mooc2/exam/preview':
            return 'exam-preview'
        if path in ('/mooc2/work/dowork', '/work/doHomeWorkNew', '/work/doHomeWork'):
            return 'work'
        if host == 'mobilelearn.chaoxing.com' and path == '/page/quiz/stu/answerQuestion2':
            return 'work'
    if host == 'ai.icve.com.cn' and re.fullmatch(r'/preview-exam(?:/[^/?#]+)*', path):
        return 'work' if path.rsplit('/',1)[-1] in ('1','3') else 'exam'
    if host == 'zyk.icve.com.cn' and path == '/icve-study/coursePreview/seejob':
        return 'review'
    if host == 'icve.com.cn' or host.endswith('.icve.com.cn'):
        if re.search(r'/(?:spockeepTest|spocjobTest|jobTes|keepTest|homeWork)(?:/|$)',path):
            return 'work'
        if re.search(r'/(?:spoctest|exam)(?:/|$)',path) or re.fullmatch(r'/icve-study/(?:coursePreview/)?test',path):
            return 'exam'
    return ''


@dataclass(frozen=True)
class WorkLayout:
    row: str
    title: str
    options: str
    next: str = ''


LAYOUTS = (
    WorkLayout('.questionLi', '.splitS-left .mark_name, :scope > h3, :scope > p', '.answerBg .answer_p', '[onclick*="getTheNextQuestion(1)"]'),
    WorkLayout('.TiMu', '.Zy_TItle', 'li[qid]'),
    WorkLayout('.question-item', '.question-name .html-content-box', '.option-result'),
    WorkLayout('.subjectDet', 'h2,h3,h4,h5,h6,.titleTest span:not(.xvhao)', '.optionList > div'),
    WorkLayout('.content-item', '[class*="title-content"]', 'label[class*="group-item"],label.ivu-radio-wrapper,label.ivu-checkbox-wrapper', 'div.center_btn > button:nth-child(2)'),
    WorkLayout('.q_content', '.divQuestionTitle,[name="fillblankTitle"]', '.questionOptions .q_option', '.paging_next'),
)
EXAM_PREVIEW_LAYOUT = WorkLayout(
    '.questionLi',
    ':scope > h3, :scope > p, :scope > div:not(.stem_answer,.mark_answer,.answerBg):not(:has(.answer_p,iframe,input,textarea,select))',
    '.answerBg .answer_p',
)


async def run_work(page,config,provider,cache,should_stop,*,auto_submit=None,clock=None):
    started=time.monotonic()
    try:
        return await _run_work(page,config,provider,cache,should_stop,auto_submit=auto_submit)
    finally:
        if clock is not None:clock.add_paused(time.monotonic()-started)


async def _run_work(page, config, provider, cache, should_stop, *, auto_submit=None):
    kind = work_kind(page.url)
    review = kind == 'review'
    if should_stop() or (not config.answer_enabled and not review):
        return False
    if cache is not None and not config.answer_cache:cache=None
    frame, layout = await find_work(page)
    if layout is None:
        logger.warn('未出现已识别的作业组件，保留页面。')
        return False
    if review:
        logger.info('已打开智慧职教资源库测验查看页，保留供人工核对。')
        return True
    if await frame.locator('[mode="REVIEW_MODE"], .newAnswerBx:visible, .mark_answer:visible').count():
        await cache_work_feedback(page,cache)
        logger.info('当前是已交作业的解析页，不修改原作答。')
        return True
    expired=frame.get_by_text('已截止，不能作答')
    if await expired.count() and await expired.first.is_visible():
        logger.warn('当前作业已截止，平台不允许作答，保留页面。')
        return False
    from .exam import is_exam_url
    exam = any(work_kind(u) in ('exam','exam-preview') or is_exam_url(u) for u in (page.url,frame.url))
    seen = set()
    questions = []
    for _ in range(300):
        if should_stop():
            return False
        if await frame.locator(layout.row+':visible').filter(has_not=frame.locator(layout.title)).count():
            return False
        rows = await question_rows(frame, layout)
        signature = tuple([(await read_work_question(row,layout,index,capture=False)).fingerprint for index,row in enumerate(rows)])
        if not signature or signature in seen:
            return False
        seen.add(signature)
        for index,row in enumerate(rows):
            q = await read_work_question(row,layout,index,capture=False)
            questions.append(q)
            controls = await text_controls(row)
            saved = await control_values(controls)
            if q.selected_keys or any(saved):
                if controls and not all(saved):
                    return False
                if exam:
                    review_answer(len(questions), q, existing=True)
                else:
                    logger.info('作业已有答案，保留原作答。')
                continue
            if q.qtype == 'unknown' or not q.stem:
                if exam:
                    review_answer(len(questions), q)
                return False
            scope=await question_scope(row)
            if q.image_identity or provider is not None:
                if not await ready_images(scope,should_stop):
                    logger.warn('作业题图尚未完整加载，保留题目，不调用AI。')
                    return False
                if q.image_identity:
                    q.visual_id = await visual_identity(scope)
            answer = cache.get(q) if cache is not None else None
            if answer is None and provider is not None:
                image = await question_image(scope, should_stop)
                if image is None or should_stop():
                    logger.warn('作业题图尚未完整加载，保留题目，不调用AI。')
                    return False
                q.image_data_url = image
                answer = await provider.solve(q)
            if should_stop() or not isinstance(answer,AnswerResult) or answer.empty:
                if exam:
                    review_answer(len(questions), q)
                return False
            current = await read_work_question(row,layout,index,capture=False)
            filled = (current.fingerprint == q.fingerprint
                      and await fill_work_question(row,layout,q,answer,exam=exam))
            if exam:
                review_answer(len(questions), q, answer, filled=filled)
            if not filled:
                return False
        nxt = frame.locator(layout.next+':visible') if layout.next else frame.get_by_role('button',name='下一题',exact=True)
        if (not await nxt.count() or not await nxt.first.is_enabled() or await nxt.first.get_attribute('aria-disabled') == 'true'
                or await is_submit_button(nxt.first)):
            break
        await nxt.first.click(timeout=3000)
        for _ in range(100):
            if should_stop():
                return False
            newer = await question_rows(frame,layout)
            current = tuple([(await read_work_question(row,layout,index,capture=False)).fingerprint for index,row in enumerate(newer)])
            if current and current != signature:
                break
            await asyncio.sleep(.1)
        else:
            return False
    else:
        return False
    if exam or any(work_kind(u) in ('exam','exam-preview') or is_exam_url(u) for u in (page.url,frame.url)):
        if not await work_complete(frame,layout,questions,len(rows),exam=True):
            logger.warn('考试未确认整卷完成，请检查答题卡并手动交卷。')
            return False
        logger.info('考试页面已填写，保存状态请在网页核对，需手动交卷。')
        return kind == 'exam-preview'
    submit = auto_submit if auto_submit is not None else config.auto_submit
    if not submit:
        logger.info('作业已填写，按设置保留供人工保存或提交。')
        return False
    if not await work_complete(frame,layout,questions,len(rows)):
        logger.warn('未确认全部题目完成，保留作业页。')
        return False
    submitted=await submit_work(frame,should_stop)
    if submitted:await cache_work_feedback(page,cache,questions)
    return submitted


async def cache_work_feedback(page,cache,questions=()):
    if cache is None or not cache.enabled:return
    source=page if hasattr(page,'frames') else page.page
    if not (urlsplit(source.url).hostname or '').endswith('.chaoxing.com'):return
    saved=0
    layout=WorkLayout('.TiMu','.Zy_TItle','.Zy_ulTop > li')
    for _ in range(30 if questions else 1):
        rows=[]
        for frame in source.frames:
            try:rows.extend(await frame.locator('.TiMu:visible').filter(has=frame.locator('.newAnswerBx')).all())
            except Error as exc:
                from .chaoxing_tasks import frame_changed
                if not frame_changed(exc):raise
        if rows:break
        await asyncio.sleep(.1)
    for row in rows:
        if not await row.locator('.newAnswerBx .myAnswerBx .marking_dui').count():continue
        answer=row.locator('.newAnswerBx .myAnswer .answerCon')
        if await answer.count()!=1:continue
        text=(await answer.inner_text()).strip()
        q=await read_work_question(row,layout,capture=False)
        if not q.options:
            matches = [item for item in questions if normalize(item.stem) == normalize(q.stem)
                       and item.qtype == q.qtype and item.image_identity == q.image_identity]
            if len(matches) == 1:
                q = matches[0]
        if not q.is_choice:continue
        if q.qtype=='judge':
            aliases={'对':'true','正确':'true','√':'true','错':'false','错误':'false','×':'false'}
            value=aliases.get(normalize(text),normalize(text))
            keys=[o.key for o in q.options if aliases.get(normalize(o.text),normalize(o.text))==value]
        else:
            letters=re.sub(r'[\s,，、]+','',text).upper()
            if not re.fullmatch('[A-Z]+',letters):continue
            keys=list(letters)
        if not keys or not set(keys)<={o.key for o in q.options} or q.qtype!='multiple' and len(keys)!=1:continue
        cache.put(q,AnswerResult(option_keys=keys,confidence=1.0,reasoning='平台判定正确',source='verified'))
        saved+=1
    if saved:logger.info(f'已将 {saved} 道平台判对的题目更新到本地题库。')


async def find_work(page):
    layouts = (EXAM_PREVIEW_LAYOUT,) + LAYOUTS if work_kind(page.url) == 'exam-preview' else LAYOUTS
    for _ in range(150):
        for frame in (page.frames if hasattr(page,'frames') else [page]+page.child_frames):
            for layout in layouts:
                if await frame.locator(layout.row+':visible').filter(has=frame.locator(layout.title)).count():
                    return frame,layout
        await asyncio.sleep(.1)
    return None,None


async def question_rows(frame,layout):
    rows = []
    for row in await frame.locator(layout.row+':visible').filter(has=frame.locator(layout.title)).all():
        nested = row.locator('.reading_answer, .filling_answer')
        rows.extend(await nested.all() if await nested.count() else [row])
    return rows


async def text_controls(row):
    controls = await row.locator('input[type="text"]:visible, input:not([type]):visible, textarea:visible, [contenteditable="true"]:visible, select').all()
    controls = [n for n in controls if not await n.evaluate("n=>n.tagName==='INPUT'&&!!n.closest('.line_answer_ct')?.querySelector('.selectBox')")]
    controls.extend(await iframe_editors(row))
    # 旧连线自绘下拉和原生select是两种独立组件，不把隐藏答案输入当可填表单。
    controls.extend(await row.locator('.line_answer_ct .selectBox:not(:has(select))').all())
    return controls


async def iframe_editors(scope):
    editors = []
    for iframe in await scope.locator('iframe:visible').all():
        handle = await iframe.element_handle()
        try:
            frame = await handle.content_frame()
            if frame is not None:
                editors.extend(await frame.locator('body[contenteditable="true"], body.view [contenteditable="true"]').all())
                editors.extend(await iframe_editors(frame))
        finally:
            await handle.dispose()
    return editors


async def control_values(controls):
    values=[]
    for node in controls:
        values.append(await node.evaluate("""n=>{
            if(n.tagName==='SELECT'){const o=n.selectedOptions[0];return !o||!o.value||o.value==='-1'||/请选择/.test(o.textContent)?'':o.textContent.trim()}
            if(n.matches('.selectBox'))return n.closest('.line_answer_ct')?.querySelector('input[name^="answer"]')?.value||'';
            return n.isContentEditable?n.innerText:n.value;
        }"""))
    return values


async def option_rows(row,layout):
    nodes=row.locator(layout.options)
    return nodes if await nodes.count() else row.locator('label:has(input[type="radio"]),label:has(input[type="checkbox"])')


async def read_work_question(row,layout,index=0,capture=True):
    title = row.locator(layout.title)
    if not await title.count():
        title = row.locator(':scope > h3, :scope > p, :scope > div').first
    stem = await question_text(title)
    parent = row.locator('xpath=ancestor::*[contains(@class,"questionLi") or contains(@class,"TiMu")][1]')
    if await row.evaluate("n=>n.matches('.reading_answer,.filling_answer')") and await parent.count():
        stem = await question_text(parent.locator(layout.title))+'\n'+stem
    columns = row.locator('.firstUlList,.secondUlList,.line_wid_half.fl,.line_wid_half.fr')
    if await columns.count():
        stem += '\n'+await question_text(columns)
    raw = row.locator('input[name^="answertype"], input[id^="answertype"], input[name^="type"]').first
    value = await raw.input_value() if await raw.count() else await row.get_attribute('data') or ''
    qtype = {'0':'single','1':'multiple','3':'judge','2':'fill','4':'fill','5':'fill','6':'fill','7':'fill','8':'fill','9':'fill','10':'fill','11':'fill','17':'fill'}.get(value,'unknown')
    css = await row.get_attribute('class') or ''
    options=[];selected=[]
    for i,node in enumerate(await (await option_rows(row,layout)).all()):
        key=chr(65+i)
        text=await question_text(node.locator('.after') if await node.locator('.after').count() else node)
        text=re.sub(r'^[A-Z][.、．]\s*','',text)
        options.append(Option(key,text))
        if await option_selected(node,row):selected.append(key)
    controls=await text_controls(row)
    if qtype=='unknown':
        qtype=('multiple' if await row.locator('input[type="checkbox"]').count() or 'multiple-choice' in css or '多选' in stem[:30]
               else 'judge' if '判断' in stem[:30] else 'single' if options else 'fill' if controls else 'unknown')
    if controls and not options:
        qtype='fill'
    if qtype=='fill':
        options=[]
        for i,control in enumerate(controls):
            labels=await control.locator('option, li[data]').all_inner_texts()
            if labels:stem+=f'\n第{i+1}项可选文字：'+ '；'.join(labels)
    return Question(stem,options,qtype=qtype,context='chapter',index=index,selected_keys=selected,
                    blank_count=len(controls) if qtype=='fill' else 0,
                    visual_id=await visual_identity(await question_scope(row)),
                    image_data_url=(await question_image(row) or '') if capture else '')


async def option_selected(node,row):
    if await node.evaluate("n=>n.matches('.active,.selected,[aria-checked=\"true\"]')||!!n.querySelector('input:checked,.check_answer,.check_answer_dx,.ivu-radio-checked,.ivu-checkbox-checked')"):
        return True
    field=row.locator('input[type="hidden"][name^="answer"]:not([name^="answertype"])').first
    marker=node.locator('.num_option,.num_option_dx').first
    if await field.count() and await marker.count():
        key=await marker.get_attribute('data')
        return bool(key and key in await field.input_value())
    return False


async def fill_work_question(row,layout,q,answer,*,exam=False):
    if q.qtype=='fill':
        controls=await text_controls(row)
        values=blank_values(answer.text,len(controls))
        if not values or any(await control_values(controls)):
            return False
        for control,value in zip(controls,values):
            kind=await control.evaluate("n=>n.tagName==='SELECT'?'select':n.matches('.selectBox')?'menu':'text'")
            if kind=='select':
                if await control.is_visible():
                    await control.select_option(label=value,timeout=3000)
                else:
                    chosen=control.locator('xpath=following-sibling::*[contains(@class,"chosen-container")][1]')
                    await chosen.click(timeout=3000)
                    await chosen.locator('.chosen-results li.active-result').filter(has_text=re.compile(r'^\s*'+re.escape(value)+r'\s*$')).click(timeout=3000)
            elif kind=='menu':
                await control.click(timeout=3000)
                target=control.locator('li[data]').filter(has_text=re.compile(r'^\s*'+re.escape(value)+r'\s*$'))
                if await target.count()!=1:return False
                await target.click(timeout=3000)
            else:
                await control.fill(value,timeout=3000)
        actual=await control_values(controls)
        # 自绘连线保存内部值，核对它与被选择的原生菜单项对应。
        for i,control in enumerate(controls):
            if await control.evaluate("n=>n.matches('.selectBox')"):
                target=control.locator('li[data]').filter(has_text=re.compile(r'^\s*'+re.escape(values[i])+r'\s*$'))
                if actual[i]!=await target.get_attribute('data'):return False
            elif actual[i]!=values[i]:return False
        save=row.locator('[onclick*="saveQuestion"]:visible')
        if await save.count()==1 and not await is_submit_button(save):
            await save.click(timeout=3000)
        return True
    keys=match_option(answer,q)
    if (not keys or not set(keys)<={o.key for o in q.options} or q.qtype!='multiple' and len(keys)!=1
            or exam and q.qtype=='multiple' and len(keys)<2):
        return False
    nodes=await option_rows(row,layout)
    if any([await option_selected(n,row) for n in await nodes.all()]):
        return False
    for node,option in zip(await nodes.all(),q.options):
        if option.key in keys:
            label=node.locator('label')
            await (label if await label.count()==1 else node).click(timeout=3000)
    current = await read_work_question(row,layout,capture=False)
    return current.fingerprint == q.fingerprint and set(current.selected_keys) == set(keys)


async def work_complete(frame,layout,questions,visible,*,exam=False):
    if not await question_count_matches(frame,len(questions),exam=exam):
        return False
    if await frame.locator(layout.row+':visible').filter(has_not=frame.locator(layout.title)).count():
        return False
    rows=await question_rows(frame,layout)
    if len(rows)!=visible:
        return False
    for row,original in zip(rows,questions[-visible:]):
        current=await read_work_question(row,layout,capture=False)
        if current.fingerprint!=original.fingerprint:
            return False
        if current.qtype=='fill':
            values=await control_values(await text_controls(row))
            if not values or not all(value.strip() for value in values):
                return False
        elif not current.selected_keys:
            return False
    return True


async def submit_work(frame,should_stop):
    if should_stop():return False
    if await frame.locator('.TiMu.newTiMu:visible').count():
        from .platforms.chaoxing import ChaoxingAdapter
        return await ChaoxingAdapter().submit_answer(frame.page,auto_submit=True)
    buttons=frame.locator('#btnBlueSubmit:visible,.btnBlue[onclick*="Submit"]:visible,.testSubmit:visible,[onclick*="btnBlueSubmit"]:visible,.work-submit:visible,.btnSubmit:visible,.center_btn .submit_btn:visible')
    if not await buttons.count():
        buttons=frame.get_by_role('button',name=re.compile(r'^(提交|提交作业|提交答案|提交试卷|交卷)$'))
    if should_stop() or await buttons.count()!=1:return False
    success=frame.get_by_text(re.compile(r'^(提交成功(?:，即将关闭当前页面[！!]?)?|试卷已提交成功|作业提交成功|答题成功|交卷成功)[！!。]?$')).and_(frame.locator(':visible'))
    before=await success.count()
    await buttons.click(timeout=3000)
    for _ in range(150):
        if should_stop():return False
        dialog=frame.locator('.el-message-box:visible,.layui-layer:visible,.ivu-modal:visible,#workpop:visible')
        if await dialog.count()==1:
            if SUBMISSION_WARNING.search(await dialog.inner_text()):return False
            confirm=dialog.get_by_role('button',name=re.compile(r'^(确定|确认|提交|确认提交)$'))
            if await confirm.count()==1:
                await confirm.click(timeout=3000)
                await dialog.wait_for(state='hidden',timeout=5000)
        if await frame.locator('.newAnswerBx:visible,.mark_answer:visible').count():return True
        if await success.count()>before:return True
        await asyncio.sleep(.1)
    logger.warn('点击提交后尚未取得网站结果，保留页面。')
    return False


async def open_work(page,button,config,provider,cache,should_stop,*,clock=None):
    if not config.answer_enabled or should_stop():return False
    origin=page.url
    started=time.monotonic()
    opened=[]
    def remember(child):opened.append(child)
    page.on('popup',remember)
    try:
        await button.click(timeout=3000)
        deadline=asyncio.get_running_loop().time()+15
        prompted=False
        while asyncio.get_running_loop().time()<deadline:
            if should_stop():return False
            child=opened[0] if opened else page
            if work_kind(child.url):break
            modal=page.locator('.ivu-modal:visible').filter(has_text='确认开始答题')
            if await modal.count() and not prompted:
                logger.warn('平台提示开始后不能再次进入，请在浏览器确认是否开始；确认后继续作答，最多等待两分钟。')
                prompted=True;deadline=asyncio.get_running_loop().time()+120
            await asyncio.sleep(.1)
        else:return False
        if not await run_work(child,config,provider,cache,should_stop):return False
        if child is not page:
            if not child.is_closed():await child.close()
            await page.reload(wait_until='domcontentloaded')
        elif page.url!=origin:await page.goto(origin,wait_until='domcontentloaded')
        return True
    finally:
        page.remove_listener('popup',remember)
        if clock is not None:clock.add_paused(time.monotonic()-started)
