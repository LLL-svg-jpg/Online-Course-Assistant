"""智慧职教 AI、MOOC、学习中心和资源库的正常页面入口。"""
from __future__ import annotations

import asyncio
import re
from urllib.parse import parse_qs,urlsplit

from ..course_work import open_work,run_work,work_kind
from ..learning_resources import media_status,play_media,read_surface,tune_media
from ..logger import Logger
from .base import Lesson,register
from .icve import IcveAdapter

logger=Logger()


def mode_for(url):
    p=urlsplit(url);host=p.hostname or '';path=p.path.rstrip('/')
    if work_kind(url) and (host=='icve.com.cn' or host.endswith('.icve.com.cn')):return 'work'
    if host=='ai.icve.com.cn' and re.fullmatch(r'/(?:moocCourse/)?excellent-study(?:/[^/?#]+)*',path):return 'ai'
    if host in ('mooc.icve.com.cn','course.icve.com.cn'):
        if path=='/learnspace/learn/learn/templateeight/index.action':return 'mooc'
        if path=='/study/courseLearn/resourcesStudy.html':return 'mooc-old'
    if (host in ('courshare.cn','webtrn.cn') or host.endswith(('.courshare.cn','.webtrn.cn'))) and path=='/learnspace/learn/learn/templateeight/index.action':return 'mooc'
    if host in ('www.icve.com.cn','icve.com.cn') and path in ('/study/directory/directory_list.html','/study/directory/dir_course.html'):return 'center'
    if host=='zyk.icve.com.cn' and re.fullmatch(r'/icve-study/coursePreview/(?:spoccourseIndex|courseware)(?:/courseware)?',path):return 'resource'
    if host=='zjy2.icve.com.cn' and path=='/study/studentFast/classroom' and parse_qs(p.query).get('classId'):return 'fast-class'
    if host=='zjy2.icve.com.cn' and path in ('/study/studentFast/classroomNow','/study/studentFast/courseware'):return 'fast'
    return ''


@register
class IcveExtendedAdapter(IcveAdapter):
    name='智慧职教'

    def __init__(self):
        super().__init__()
        self.ui_playback=True
        self.mode=''
        self._frame=None
        self._selected=''
        self._catalog=[]
        self._viewed=set()
        self._catalog_url=''

    @classmethod
    def match(cls,url):
        return bool(mode_for(url))

    async def is_logged_in(self,page):
        if mode_for(page.url)=='ai':
            title=page.locator('.header-banner .kcinfo .kc-xx h4 > span[title]')
            return await title.count()==1 and bool((await title.inner_text()).strip())
        if mode_for(page.url):
            if await page.locator('input[type=password]:visible').count():return False
            for frame in page.frames:
                if work_kind(page.url) and await frame.locator('.question-item:visible .question-name .html-content-box:visible').count():return True
                if await frame.locator('.header-banner .kcinfo,.s_point[itemtype],.np-section-level-3,.h_cells,.coursePreviewIndex,.classroom_activities,.guide,.teach,.content-item,.q_content,.subjectDet').count():return True
            return False
        return await super().is_logged_in(page)

    async def login(self,page,context,username,password):
        if mode_for(self.task_url)=='fast-class':
            return await super().login(page,context,username,password)
        await page.goto(self.task_url,wait_until='domcontentloaded',timeout=45000)
        logger.info('已打开此智慧职教学习端；若要求登录，请在浏览器完成。')
        while not await self.is_logged_in(page):await asyncio.sleep(.5)

    async def open_course(self,page,url):
        self.mode=mode_for(url)
        self._selected=''
        self._frame=None
        class_name=''
        if self.mode=='fast-class':
            class_name=await self._open_class(page,url)
            await page.get_by_role('tab',name='内容资源',exact=True).click(timeout=12000)
            dates=page.locator('.classroom_activities .conCen .listItem')
            try:
                await dates.first.wait_for(timeout=12000)
            except Exception:
                logger.warn('快速课堂未读取到内容资源日期，请确认课程目录。')
                return '打开失败'
            if await dates.count()==1 and not await page.locator('.el-pagination .btn-next:enabled:visible').count():
                await dates.first.get_by_role('button').click(timeout=8000)
            else:
                logger.info('快速班有多个课堂日期，请在网页选择本次要学习的课堂。')
            await page.wait_for_url('**/studentFast/classroomNow**',timeout=120000)
            self.mode='fast'
        self.confirm_catalog_progress=self.mode not in ('center','fast')
        self._viewed.clear();self._catalog=[]
        title=asyncio.get_running_loop().create_future()
        async def receive(response):
            if urlsplit(response.url).path.endswith('/portalMooc_getCourseOutline.action'):
                data=await response.json()
                name=data.get('courseName') or data.get('data',{}).get('courseName')
                if isinstance(name,str) and name.strip() and not title.done():title.set_result(name.strip())
        page.on('response',receive)
        try:
            if not class_name:
                await page.goto(url,wait_until='domcontentloaded',timeout=45000)
            self._catalog_url=page.url
            await self._prepare_catalog(page)
            if self.mode=='ai':
                name=page.locator('.header-banner .kcinfo .kc-xx h4 > span[title]')
                await name.wait_for(state='visible',timeout=15000)
                course=(await name.inner_text()).strip()
            else:
                course=class_name or (await page.title()).strip()
                if course in ('','智慧职教','智慧学习中心','MOOC学院','课程学习','智慧职教MOOC学院'):
                    if (self.mode=='fast' and urlsplit(page.url).path.rstrip('/')=='/study/studentFast/courseware'
                            and await page.locator('.guide,.teach').count()):
                        course='课堂课件'
                    else:
                        try:course=await asyncio.wait_for(asyncio.shield(title),15)
                        except asyncio.TimeoutError:
                            logger.warn('已识别学习端，但没有取得具体课程名，请提供完整课程目录地址。')
                            return '打开失败'
            lessons=await self._wait_resource_catalog(page) if self.mode=='resource' else await self.list_lessons(page)
            if not lessons:
                logger.warn('已识别课程页面，但没有读取到可学习资源，保留页面。')
                return '打开失败'
            return course
        finally:
            page.remove_listener('response',receive)
            if not title.done():title.cancel()

    async def _wait_resource_catalog(self,page,should_stop=lambda:False):
        for _ in range(50):
            if should_stop():return []
            lessons=await self.list_lessons(page)
            if lessons:return lessons
            await asyncio.sleep(.3)
        return []

    async def _prepare_catalog(self,page):
        if self.mode not in ('ai','mooc') and not self._catalog:
            ready={'mooc-old':'li.np-section-level-3,#olTempleteCellModul','resource':'.coursePreviewIndex,.guide,.teach',
                   'fast':'.classroom_activities,.guide,.teach','center':'.h_cells a,.tabsel.seled'}
            if self.mode in ready:await page.locator(ready[self.mode]).first.wait_for(state='attached',timeout=20000)
        if self.mode=='ai':
            await page.locator('.panelList').first.wait_for(state='attached',timeout=20000)
            for _ in range(200):
                closed=page.locator('.one-title:not(:has(.zhankai)) .jiantou:visible')
                if not await closed.count():break
                await closed.first.click(timeout=3000)
        elif self.mode=='mooc-old':
            menu=page.locator('#olTempleteCellModul:visible')
            if await menu.count() and not await page.locator('li.np-section-level-3').count():
                await menu.click(timeout=3000)
        elif self.mode=='resource':
            await page.locator('.listItem').first.wait_for(state='attached',timeout=15000)
            menu=page.locator('.kejianList')
            if await menu.count() and not await menu.is_visible():
                toggle=page.locator('.courseBtn div.customBtn').filter(has_text='课件目录')
                if await toggle.count()==1:await toggle.click(timeout=3000)
            await self._expand_catalog(page)
        elif self.mode=='mooc':
            for _ in range(150):
                if any([await f.locator('.s_point[itemtype]').count() for f in page.frames]):break
                await asyncio.sleep(.1)
            for frame in page.frames:
                if await frame.locator('.s_chapter,.s_point[itemtype]').count():
                    # 目录的原生标题有折叠事件，保持原站状态管理。
                    for selector,content in (('.s_chapter','.s_sectionlist'),('.s_section','.s_sectionwrap')):
                        for header in await frame.locator(selector).all():
                            body=header.locator('xpath=following-sibling::*[1]')
                            if await body.count() and not await body.is_visible():await header.click(timeout=3000)

    async def _scope(self,page):
        for frame in page.frames:
            if await frame.locator('.s_point[itemtype]' if self.mode=='mooc' else 'li.np-section-level-3').count():return frame
        return page

    async def list_lessons(self,page):
        if self.mode in ('center','resource','fast') and self._catalog and page.url!=self._catalog_url:
            return [Lesson(x['title'],x,x['key'] in self._viewed,x['key'],'knowledge') for x in self._catalog]
        await self._prepare_catalog(page)
        rows=[]
        if self.mode=='ai':
            for index,node in enumerate(await page.locator('.panelList .node').all()):
                title=await node.locator('p.title').inner_text()
                key=await node.get_attribute('id')
                if not key or not title.strip():return []
                rows.append(dict(key=key,title=title.strip(),index=index,finished=bool(await node.locator('i.wc').count())))
        elif self.mode in ('mooc','mooc-old'):
            scope=await self._scope(page)
            selector='.s_point[itemtype]' if self.mode=='mooc' else 'li.np-section-level-3'
            for index,node in enumerate(await scope.locator(selector).all()):
                key=await node.get_attribute('id') or str(index)
                title=(await node.get_attribute('title') or '').strip()
                if not title:
                    child=node.locator('.s_pointti[title]')
                    title=(await child.get_attribute('title')) if await child.count()==1 else ' '.join((await node.inner_text()).split())
                finished=(await node.get_attribute('completestate')=='1' or bool(await node.locator('.done_icon_show,span.np-section-type.active').count()))
                kind=await node.get_attribute('itemtype') or await node.get_attribute('data-categoryname') or ''
                rows.append(dict(key=key,title=title,index=index,finished=finished,kind=kind))
        elif self.mode=='center':
            for index,node in enumerate(await page.locator('.h_cells a[href]').all()):
                rows.append(dict(key=await node.get_attribute('href'),url=await node.evaluate('n=>n.href'),title=(await node.get_attribute('title') or await node.inner_text()).strip(),index=index))
            if not rows and await page.locator('.tabsel.seled[title]').count():
                title=await page.locator('.tabsel.seled[title]').get_attribute('title')
                rows=[dict(key=page.url,url=page.url,title=title,index=0)]
        elif self.mode=='resource':
            data=await page.locator('.coursePreviewIndex').evaluate("""n=>{
                const out=[];const walk=xs=>xs.forEach(x=>x.children?.length?walk(x.children):out.push({key:String(x.id),title:x.name,type:x.fileType,finished:Number(x.speed)>=100}));
                walk(n.__vue__?.list||[]);return out;
            }""") if await page.locator('.coursePreviewIndex').count() else []
            leaves=page.locator('.fList .fwi')
            if await leaves.count()!=len(data):return []
            rows=[dict(x,index=i) for i,x in enumerate(data)]
        elif self.mode=='fast':
            nodes=page.locator('.classroom_activities .active_list')
            for index,node in enumerate(await nodes.all()):
                rows.append(dict(key=await node.get_attribute('id') or 'activity:'+str(index),title=' '.join((await node.inner_text()).split()),index=index))
            if not rows:
                if (urlsplit(page.url).path.rstrip('/')=='/study/studentFast/courseware'
                        and await page.locator('.guide,.teach').count()):
                    key=parse_qs(urlsplit(page.url).query).get('activityId',[''])[0] or page.url
                    rows=[dict(key=key,title=(await page.title()).strip() or '课堂课件',url=page.url,index=0)]
        if any(not x['key'] or not x['title'] for x in rows):return []
        self._catalog=rows
        return [Lesson(x['title'],x,x.get('finished',False) or x['key'] in self._viewed,x['key'],'knowledge') for x in rows]

    async def active_lesson_key(self,page):
        if self.mode=='ai':
            node=page.locator('.panelList .node.active')
            return await node.get_attribute('id') if await node.count()==1 else ''
        if self.mode in ('mooc','mooc-old'):
            scope=await self._scope(page)
            selector='.s_point[itemtype]' if self.mode=='mooc' else 'li.np-section-level-3'
            active='s_pointerct' if self.mode=='mooc' else 'active'
            return await scope.locator(selector).evaluate_all("""(nodes,cls)=>{
                const selected=nodes.filter(n=>n.classList.contains(cls));
                if(selected.length!==1)return '';
                return selected[0].id || String(nodes.indexOf(selected[0]));
            }""",active)
        return self._selected

    async def enter_lesson(self,page,lesson):
        self._frame=None
        if self.mode in ('resource','fast') and page.url!=self._catalog_url:
            await page.goto(self._catalog_url,wait_until='domcontentloaded',timeout=45000)
            await self._prepare_catalog(page)
        if self.mode=='ai':node=page.locator('.panelList .node').nth(lesson.handle['index'])
        elif self.mode in ('mooc','mooc-old'):
            scope=await self._scope(page)
            node=scope.locator('.s_point[itemtype]' if self.mode=='mooc' else 'li.np-section-level-3').nth(lesson.handle['index'])
            if self.mode=='mooc-old' and await self.active_lesson_key(page)!=lesson.key:
                target=node.locator('a[href],[onclick]')
                if await target.count()==1:node=target
        elif self.mode=='resource':node=page.locator('.fList .fwi').nth(lesson.handle['index'])
        elif self.mode=='fast' and not lesson.handle.get('url'):node=page.locator('.classroom_activities .active_list').nth(lesson.handle['index'])
        else:node=None
        if node is not None and await self.active_lesson_key(page)!=lesson.key:
            await node.click(timeout=5000)
        elif node is None and page.url!=lesson.handle.get('url'):
            await page.goto(lesson.handle['url'],wait_until='domcontentloaded',timeout=45000)
        self._selected=lesson.key
        for _ in range(150):
            for frame in page.frames:
                if self.mode=='resource' and work_kind(frame.url)=='review':
                    self._frame=frame
                    return True
                if await frame.locator('video,audio,.FilePreview,.docBox,#viewerContainer,.ql-editor,.shiti,.q_content,.content-item,.subjectDet').count():
                    self._frame=frame
                    return True
            await asyncio.sleep(.1)
        return False

    async def study_unit(self,page,lesson,clock,config,provider,cache,should_stop):
        if lesson.handle.get('kind')=='exam':
            logger.warn('此目录项为正式考试，请手动进入并交卷。')
            return 'unconfirmed'
        if should_stop() or not await self.enter_lesson(page,lesson):return 'unconfirmed'
        frame=self._frame
        if self.mode=='resource' and work_kind(frame.url)=='review':
            logger.info('资源库测验解析页需要人工核对，继续后续课件。')
            return 'skipped'
        if await frame.locator('.shiti').count() and not await frame.locator('.content-item,.subjectDet,.q_content').count():
            button=frame.locator('.shiti .btn_dt').filter(has_text=re.compile(r'^(开始答题|再次答题)$'))
            if await button.count()!=1 or not await open_work(page,button,config,provider,cache if config.answer_cache else None,should_stop,clock=clock):return 'unconfirmed'
            if self.mode=='ai':
                await page.locator('.panelList .node').nth(lesson.handle['index']).click(timeout=3000)
                for _ in range(150):
                    if should_stop():return 'unconfirmed'
                    if await page.locator('.shiti .wczt.wc:visible').filter(has_text='已完成').count():
                        self._viewed.add(lesson.key)
                        return 'finished'
                    await asyncio.sleep(.1)
        elif await frame.locator('.content-item,.subjectDet,.q_content').count():
            if not await run_work(page,config,provider,cache if config.answer_cache else None,should_stop,clock=clock):return 'unconfirmed'
        elif await frame.locator('video,audio').count():
            media=frame.locator('video,audio')
            for _ in range(3*3600):
                if should_stop():return 'unconfirmed'
                if config.limit_max_minutes and clock.reached(config.limit_max_minutes):return 'limit'
                if self.mode in ('ai','mooc','mooc-old') and await self.active_lesson_key(page)!=lesson.key:return 'switched'
                ended,error=await media_status(media)
                if error:
                    logger.warn(f'智慧职教课件媒体无法播放（浏览器错误码 {error}）。')
                    return 'unconfirmed'
                if ended:break
                if not await self.detect_question(page) and not await self.detect_captcha(page):await play_media(frame)
                await asyncio.sleep(.5)
            else:return 'unconfirmed'
        elif await frame.locator('.FilePreview .page').count():
            if not await self.read_document(frame,Lesson(lesson.title,None,kind='pdf'),lambda:should_stop() or clock.reached(config.limit_max_minutes)):return 'limit' if clock.reached(config.limit_max_minutes) else 'unconfirmed'
        elif not await read_surface(frame,lambda:should_stop() or clock.reached(config.limit_max_minutes)):
            if clock.reached(config.limit_max_minutes):return 'limit'
            logger.warn('此课件没有已识别的正常阅读器，未把打开页面当作完成。')
            return 'unconfirmed'
        if self.mode in ('ai','mooc','mooc-old'):
            for _ in range(150):
                if should_stop():return 'unconfirmed'
                if any(x.key==lesson.key and x.finished for x in await self.list_lessons(page)):return 'finished'
                await asyncio.sleep(.1)
            return 'unconfirmed'
        if self.mode=='resource':
            for _ in range(3):
                await page.goto(self._catalog_url,wait_until='domcontentloaded',timeout=45000)
                if any(x.key==lesson.key and x.finished for x in await self._wait_resource_catalog(page,should_stop)):return 'finished'
                if should_stop():return 'unconfirmed'
                await asyncio.sleep(2)
            return 'unconfirmed'
        self._viewed.add(lesson.key)
        return 'finished'

    async def confirm_lesson_completion(self,page,lesson):
        return any(x.key==lesson.key and x.finished for x in await self.list_lessons(page))

    async def lesson_finished(self,page,lesson):return await self.confirm_lesson_completion(page,lesson)

    async def video_frame(self,page):return self._frame if self._frame is not None else page

    async def get_progress(self,page):
        frame=await self.video_frame(page)
        return await frame.locator('video,audio').evaluate_all("ns=>ns[0]?.duration>0?Math.floor(ns[0].currentTime/ns[0].duration*100)+'%':''")

    async def ensure_playing(self,page):
        if self._frame is None or await self.detect_question(page) or await self.detect_captcha(page):return False
        return await play_media(self._frame)

    async def tune_playback(self,page,speed,mute):
        if self._frame is not None:await tune_media(self._frame,speed,mute)

    async def detect_question(self,page):
        for frame in page.frames:
            if await frame.locator('.popup-test:visible').count():return True
        return False

    async def process_question_popup(self,page,config,provider,cache):
        from ..course_work import read_work_question,fill_work_question,WorkLayout
        for frame in page.frames:
            root=frame.locator('.popup-test:visible')
            if await root.count()!=1:continue
            layout=WorkLayout('.popup-test',':scope','li.test-item-cell')
            q=await read_work_question(root,layout)
            q.stem=await root.evaluate("""n=>{const c=n.cloneNode(true);c.querySelectorAll('li.test-item-cell,input,[name="save_btn"],[name="continue_btn"]').forEach(e=>e.remove());return c.textContent.replace(/\\s+/g,' ').trim()}""")
            if not q.is_choice or q.selected_keys or not config.answer_enabled:return
            answer=cache.get(q) if config.answer_cache else None
            if answer is None and provider is not None:answer=await provider.solve(q)
            if answer is None or not await fill_work_question(root,layout,q,answer):return
            await root.locator('[name="save_btn"]').click(timeout=3000)
            advance=root.locator('[name="continue_btn"]:visible')
            if await advance.count()==1:await advance.click(timeout=3000)

    async def close_question(self,page):return None
