"""智慧职教旧版学习空间（zjy2.icve.com.cn）。"""
from __future__ import annotations

import asyncio
import re
from urllib.parse import parse_qs, urlparse

from playwright.async_api import BrowserContext, Page, TimeoutError as BrowserTimeout

from ..logger import Logger
from .base import Lesson, PlatformAdapter, register
from .login import password_form

logger = Logger()


@register
class IcveAdapter(PlatformAdapter):
    name = "智慧职教"
    confirm_catalog_progress = True
    login_url = "https://zjy2.icve.com.cn/study/"
    course_list_url = "https://zjy2.icve.com.cn/study/course"
    index_url = "https://zjy2.icve.com.cn/study/coursePreview/spoccourseIndex"

    def __init__(self) -> None:
        self.ui_playback = True
        self._paths: dict[str, tuple[int, int, int]] = {}
        self._known_keys: set[str] = set()
        self._known_finished_keys: set[str] = set()
        self._known_titles: dict[str, str] = {}
        self._start_id = ""

    @classmethod
    def match(cls, url: str) -> bool:
        from .icve_extended import mode_for
        if mode_for(url):return False
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        return host == "zjy2.icve.com.cn" or (
            host == "sso.icve.com.cn" and parsed.path.rstrip("/") == "/sso/auth")

    async def is_logged_in(self, page: Page) -> bool:
        parsed = urlparse(page.url)
        if parsed.hostname == "sso.icve.com.cn" and parsed.path == "/sso/backstage":
            cookies = await page.context.cookies([page.url])
            if not any(cookie["name"] == "token" and cookie["value"] for cookie in cookies):
                return False
            avatar = page.locator(".avatar-wrapper .user-avatar").first
            profile = page.locator(".el-form.info").first
            return bool(await avatar.count() and await avatar.is_visible()
                        and await profile.count() and await profile.is_visible())
        if parsed.hostname != "zjy2.icve.com.cn":
            return False
        try:
            node = page.locator(".navItem .text, h5").filter(has_text="我的课程").first
            return bool(await node.count() and await node.is_visible())
        except Exception:
            return False

    async def _dismiss_wechat_binding(self, page: Page) -> None:
        later = page.get_by_text("下次绑定", exact=True)
        for index in range(await later.count()):
            button = later.nth(index)
            if await button.is_visible():
                await button.click(timeout=10000)
                logger.info("已选择‘下次绑定’，继续进入智慧职教。")
                return

    async def login(self, page: Page, context: BrowserContext, username: str, password: str) -> None:
        logger.info("正在打开智慧职教登录页...")
        task_url = getattr(self, "task_url", "")
        login_url = task_url if (urlparse(task_url).hostname or "").lower() == "sso.icve.com.cn" else self.login_url
        await page.goto(login_url, wait_until="domcontentloaded", timeout=30000)
        await self._login_current(page, username, password)

    async def _login_current(self, page, username, password):
        if await self.is_logged_in(page):
            return
        if username and password:
            try:
                hosts = {"sso.icve.com.cn", "zjy2.icve.com.cn", "mooc.icve.com.cn", "course.icve.com.cn",
                         "ai.icve.com.cn", "zyk.icve.com.cn", "www.icve.com.cn", "icve.com.cn"}
                form = await password_form(page, hosts, ".demo-ruleForm .login, #loginBtn, button.login",
                                           self.is_logged_in, re.compile(r"^(?:统一身份认证登录|统一登录|智慧职教登录)$"))
                if form:
                    scope, user, secret, submit = form
                    await user.fill(username, timeout=5000)
                    await secret.fill(password, timeout=5000)
                    agreement = scope.locator('.agreement input[type=checkbox], .demo-ruleForm input[type=checkbox]').first
                    if await agreement.count() and not await agreement.is_checked(timeout=3000):
                        control = scope.locator(".agreement .el-checkbox__inner").first
                        if await control.is_visible():
                            await control.click(timeout=3000)
                        elif await agreement.is_visible():
                            await agreement.check(timeout=3000)
                        if not await agreement.is_checked(timeout=3000):
                            raise RuntimeError("登录协议未勾选")
                    if (urlparse(scope.url).hostname == "sso.icve.com.cn"
                            and await scope.evaluate("typeof window.initAliyunCaptcha === 'function'")):
                        await scope.wait_for_function("""() => {
                            const image = document.querySelector('#aliyunCaptcha-img');
                            return image && image.complete && image.naturalWidth > 0;
                        }""", timeout=10000)
                    await submit.click(timeout=5000)
                    logger.info("已提交智慧职教账号密码，请按平台提示完成验证。")
            except Exception:
                logger.warn("智慧职教自动登录未完成，请在浏览器继续操作。")
        else:
            logger.warn("请在浏览器中登录智慧职教并完成滑块验证。")
        captcha_notified = False
        for _ in range(12 * 3600):
            await self._dismiss_wechat_binding(page)
            if await self.is_logged_in(page):
                return
            if not captcha_notified and await self.detect_captcha(page):
                logger.warn("[需要你处理] 智慧职教出现安全验证，请在浏览器手动完成。")
                captcha_notified = True
            await asyncio.sleep(2)

    async def open_course(self, page: Page, url: str) -> str:
        if urlparse(url).path.startswith('/study/v2/'):
            logger.warn('该v2页面尚未核实正常控件，请使用旧学习空间的具体课程目录链接。')
            return '打开失败'
        class_id = parse_qs(urlparse(url).query).get("classId", [""])[0]
        self._start_id = parse_qs(urlparse(url).query).get("id", [""])[0]
        if not class_id:
            logger.error("智慧职教地址缺少 classId，请复制视频播放页的完整地址。")
            return "打开失败"
        try:
            course_name = await self._open_class(page, url)
        except RuntimeError as exc:
            logger.warn(str(exc))
            return "打开失败"
        await page.wait_for_selector(".listItem", timeout=20000)
        return course_name

    async def _open_class(self, page: Page, url: str) -> str:
        """通过网页进入地址指定的班级，让平台建立该班的学习会话。"""
        target = urlparse(url)
        class_id = parse_qs(target.query)["classId"][0]
        standard = urlparse(self.index_url).path
        fast = "/study/studentFast/classroom"
        await page.goto(self.course_list_url, wait_until="domcontentloaded", timeout=30000)
        for label, pane, criteria, path in (("标准课程", "#pane-first", "1", standard),
                                           ("快速课程", "#pane-second", "0", fast)):
            if target.path in (standard, fast) and target.path != path:
                continue
            tab = page.locator('[role="tab"],.el-tabs__item').filter(has_text=label)
            await tab.first.click(timeout=12000)
            panel = page.locator(pane)
            # 旧版卡片没有查询面板，班级 ID 保存在渲染卡片的 Vue 列表里。
            await page.locator(f"{pane}:visible,.course .case:visible").first.wait_for(timeout=15000)
            if not await panel.count():
                await page.wait_for_load_state("networkidle", timeout=20000)
                cards = page.locator(".course .case")
                rows = await cards.first.evaluate("""card => {
                    const list = card.closest('.content')?.__vue__?.caselist
                        || card.closest('.course')?.__vue__?.caselist || [];
                    return list.map(row => [String(row.classId), row.courseName]);
                }""")
                for index, (key, name) in enumerate(rows):
                    if key == class_id:
                        await cards.nth(index).get_by_role("button", name="查看", exact=True).click()
                        await page.wait_for_url(lambda link: urlparse(link).path.rstrip("/") == path, timeout=15000)
                        return name or "智慧职教课程"
                continue
            await panel.locator(".el-loading-mask:visible").first.wait_for(state="hidden", timeout=15000)
            button = panel.get_by_role("button", name="查询", exact=True)
            page_number = 1
            seen = 0
            while True:
                def matches(response):
                    parsed = urlparse(response.url)
                    query = parse_qs(parsed.query)
                    return (parsed.hostname == "zjy2.icve.com.cn" and response.request.method == "GET"
                            and parsed.path.endswith("/spoc/courseInfoStudent/myCourseListNew")
                            and query.get("pageNum") == [str(page_number)]
                            and query.get("isCriteria") == [criteria])

                try:
                    async with page.expect_response(matches, timeout=15000) as event:
                        await button.click()
                    response = await event.value
                    data = await response.json()
                except (BrowserTimeout, ValueError) as exc:
                    raise RuntimeError("智慧职教没有返回班级信息，请核对网页登录状态。") from exc
                if not response.ok or not isinstance(data, dict) or not isinstance(data.get("rows"), list):
                    raise RuntimeError("智慧职教未返回可识别的班级信息。")
                for index, row in enumerate(data["rows"]):
                    if str(row["classId"]) == class_id:
                        name = str(row["courseName"]).strip()
                        card = panel.locator(".caselist .case").nth(index)
                        await card.locator(".contbox-tit").filter(has_text=name).wait_for(timeout=8000)
                        await card.get_by_role("button", name="查看", exact=True).last.click(timeout=8000)
                        await page.wait_for_url(lambda link: urlparse(link).path.rstrip("/") == path, timeout=15000)
                        return name
                seen += len(data["rows"])
                if seen >= int(data["total"]):
                    break
                if not data["rows"]:
                    raise RuntimeError("智慧职教班级分页不完整，请重新打开。")
                page_number += 1
                button = panel.locator(".btn-next:visible").first
        raise RuntimeError("当前账号的智慧职教课程列表中找不到这个班级。")

    async def _open_index(self, page: Page) -> None:
        if page.url.split("?")[0] != self.index_url:
            await page.goto(self.index_url, wait_until="domcontentloaded")
        await page.wait_for_selector(".listItem", timeout=20000)

    async def _catalog_items(self, page: Page) -> list[dict]:
        data = await page.evaluate("""() => {
            const root = document.querySelector('.listItem');
            const list = root?.parentElement?.parentElement?.parentElement?.__vue__?.list || [];
            return list.flatMap((section, i) => (section.children || []).flatMap((group, j) =>
                (group.children || []).map((item, k) => ({
                    id: item.id, name: item.name, type: item.fileType,
                    speed: Number(item.speed || 0), path: [i, j, k]
                }))));
        }""")
        aliases={'mp3':'audio','wav':'audio','mp4':'video','doc':'pdf','docx':'pdf','office':'pdf',
                 'pptx':'ppt','xls':'pdf','xlsx':'pdf','txt':'pdf'}
        for item in data:item['type']=aliases.get(item['type'],item['type'])
        return data

    async def ensure_playing(self,page):
        from ..learning_resources import play_media
        if await self.detect_captcha(page):return False
        return await play_media(page)

    async def tune_playback(self,page,speed,mute):
        from ..learning_resources import tune_media
        await tune_media(page,speed,mute)

    async def _expand_catalog(self, page: Page, focus_paths=()) -> None:
        """展开目录；缺项重试时优先展开其上次所在的章节。"""
        group_selector = ".iChild, .fIteml"
        focus = {(path[0], path[1]) for path in focus_paths if len(path) >= 2}
        roots = page.locator(".listItem")
        for i in range(await roots.count()):
            root = roots.nth(i)
            groups = root.locator(group_selector)
            if not await groups.count() or not await groups.first.is_visible():
                await root.locator(":scope > .items > .ts").click(timeout=5000)
            await groups.first.wait_for(timeout=10000)

        ordered: list[tuple[int, int]] = []
        for i in range(await roots.count()):
            children = roots.nth(i).locator(group_selector)
            for j in range(await children.count()):
                if (i, j) in focus:
                    ordered.append((i, j))
        for i in range(await roots.count()):
            children = roots.nth(i).locator(group_selector)
            for j in range(await children.count()):
                if (i, j) not in focus:
                    ordered.append((i, j))

        for i, j in ordered:
            child = roots.nth(i).locator(group_selector).nth(j)
            files = child.locator("..").locator(":scope > .fList .fwi")
            if not await files.count() or not await files.first.is_visible():
                await child.locator(".ts").click(timeout=5000)
                await asyncio.sleep(0.3)

    async def _wait_catalog_stable(
        self, page: Page, expected_keys=(), observe_all: bool = False
    ) -> list[dict]:
        """SPA 的 networkidle 不代表 Vue 目录已刷新，稳定后才采纳。"""
        expected = set(expected_keys)
        previous = None
        last: list[dict] = []
        # 第一次没有历史课件 ID 可核对，不能看到两次半份目录就开始刷课。
        # 因此首次完整观察 24 次（约 7 秒）；后续只要已知未完成课件都在，
        # 连续两次一致即可，避免每节课都额外等待。
        required_samples = 24 if observe_all else 2
        for sample in range(24):
            last = await self._catalog_items(page)
            signature = tuple(sorted(
                (item["id"], item["type"], item["speed"], tuple(item["path"]))
                for item in last
            ))
            if (sample + 1 >= required_samples and signature and signature == previous
                    and expected.issubset({item["id"] for item in last})):
                return last
            previous = signature
            await asyncio.sleep(0.3)
        return last

    async def _read_catalog(
        self, page: Page, focus_paths=(), expected_keys=(), observe_all: bool = False
    ) -> list[dict]:
        await self._open_index(page)
        await self._expand_catalog(page, focus_paths)
        return await self._wait_catalog_stable(page, expected_keys, observe_all)

    async def _refresh_catalog(self, page: Page, missing: set[str]) -> None:
        names = "、".join(self._known_titles.get(key, key) for key in sorted(missing))
        logger.warn(f"智慧职教目录未返回《{names}》，重新进入课程目录并展开对应章节。")
        await page.goto(self.index_url, wait_until="domcontentloaded")

    async def list_lessons(self, page: Page) -> list[Lesson]:
        supported = ("video", "audio", "ppt", "pdf")
        focus_paths = ()
        observe_all = not self._known_keys
        expected_keys = self._known_keys - self._known_finished_keys
        for attempt in range(3):
            data = await self._read_catalog(page, focus_paths, expected_keys, observe_all)
            keys = {item["id"] for item in data}
            missing = self._known_keys - keys
            unconfirmed_missing = missing - self._known_finished_keys
            if not unconfirmed_missing:
                if missing:
                    logger.debug(
                        f"智慧职教目录本次未返回 {len(missing)} 节已确认完成课件，"
                        "继续核对其余课件。"
                    )
                break
            if attempt == 2:
                titles = "、".join(
                    self._known_titles.get(key, key) for key in sorted(unconfirmed_missing)
                )
                raise RuntimeError(
                    f"智慧职教目录本次少了 {len(unconfirmed_missing)} 节未确认完成课件"
                    f"（{titles}），停止使用不完整目录。"
                )
            logger.warn(
                f"智慧职教目录本次少了 {len(unconfirmed_missing)} 节未确认完成课件，"
                "重新进入目录核对以防漏刷。"
            )
            focus_paths = tuple(
                self._paths[key] for key in unconfirmed_missing if key in self._paths
            )
            expected_keys = self._known_keys - self._known_finished_keys
            await self._refresh_catalog(page, unconfirmed_missing)
        self._known_keys.update(keys)
        self._known_finished_keys.update(
            item["id"] for item in data if item["speed"] >= 100
        )
        self._known_titles.update({item["id"]: item["name"] for item in data})
        self._paths = {item["id"]: tuple(item["path"]) for item in data}
        lessons = [Lesson(item["name"], item["id"], item["speed"] >= 100,
                          item["id"], item["type"] if item["type"] in supported else "manual")
                   for item in data]
        for i, lesson in enumerate(lessons):
            if lesson.key == self._start_id and lesson.finished:
                self._start_id = next(
                    (item.key for item in lessons[i + 1:] if not item.finished),
                    self._start_id,
                )
                break
        return lessons

    async def confirm_lesson_completion(self, page: Page, lesson: Lesson) -> bool:
        for _ in range(3):
            await asyncio.sleep(2)
            try:
                listed = await self.list_lessons(page)
            except Exception as exc:
                logger.warn(f"智慧职教目录进度核对失败：{Logger.summarize(exc)}")
                return False
            current = next((item for item in listed if item.key == lesson.key), None)
            if current is not None and current.finished:
                return True
        return False

    async def enter_lesson(self, page: Page, lesson: Lesson) -> bool:
        path = self._paths.get(lesson.key)
        if path is None:
            return False
        await self._open_index(page)
        i, j, k = path
        leaf = page.locator(".listItem").nth(i).locator(":scope > div").nth(j + 1)
        await leaf.locator(".fList .fwi").nth(k).click()
        await page.wait_for_url(f"**/courseware?id={lesson.key}&**", timeout=20000)
        if lesson.kind in ("ppt", "pdf"):
            try:
                await page.locator(".FilePreview .page").wait_for(timeout=20000)
                await self._dismiss_resume(page)
                return True
            except Exception:
                return False
        try:
            await page.wait_for_selector("video,audio", timeout=15000)
        except Exception:
            return False
        await self._dismiss_resume(page)
        try:
            await page.wait_for_function(
                "() => (document.querySelector('video,audio')?.readyState || 0) >= 2",
                timeout=30000,
            )
            if await page.locator("video,audio").first.evaluate("v => v.paused"):
                await page.locator(".prism-play-btn").click(timeout=5000)
        except Exception as exc:
            logger.warn(f"智慧职教播放器未能自动启动：{Logger.summarize(exc)}")
        return True

    async def read_document(self, page: Page, lesson: Lesson, should_stop) -> bool:
        await self._dismiss_resume(page)
        pager = page.locator(".FilePreview .page")

        async def position() -> tuple[int, int]:
            text = await pager.inner_text(timeout=10000)
            match = re.search(r"(\d+)\s*/\s*(\d+)", text)
            if not match:
                raise ValueError("未找到文档页码")
            return int(match.group(1)), int(match.group(2))

        def control_scopes():
            if lesson.kind == "ppt":
                return (pager, page.locator(".FilePreview").first, page)
            parent = pager.locator("xpath=..")
            return (parent, parent.locator("xpath=.."), page)

        async def click_turn(name: str) -> bool:
            arrow = ".el-icon-arrow-right" if name == "下一页" else ".el-icon-arrow-left"
            for scope in control_scopes():
                candidates = (
                    scope.get_by_role("button", name=name, exact=True),
                    scope.get_by_text(name, exact=True),
                    scope.locator(f'[aria-label="{name}"], [title="{name}"]'),
                    scope.locator(
                        f"button:has({arrow}), [role='button']:has({arrow}), a:has({arrow})"
                    ),
                    scope.locator(arrow).locator("xpath=.."),
                    scope.locator('button.next' if name=='下一页' else 'button.prev'),
                )
                for candidate in candidates:
                    if not await candidate.count() or not await candidate.first.is_visible():
                        continue
                    try:
                        await candidate.first.click(timeout=3000)
                        return True
                    except Exception:
                        continue
            return False

        async def turn(name: str, target: int) -> None:
            for _ in range(2):
                before, _ = await position()
                if before == target:
                    return
                if await click_turn(name):
                    for _ in range(60):
                        if should_stop():
                            return
                        try:
                            current, _ = await position()
                        except Exception:
                            await asyncio.sleep(0.25)
                            continue
                        if current == target:
                            return
                        if current != before:
                            raise TimeoutError(f"文档翻页后到了意外页码 {current}")
                        await asyncio.sleep(0.25)
                if should_stop():
                    return
                await asyncio.sleep(1)
            raise TimeoutError(f"未能点击或确认文档{name}到第 {target} 页")

        try:
            current, total = await position()
            if total < 1:
                return False
            while current > 1:
                if should_stop():
                    return False
                await turn("上一页", current - 1)
                current -= 1
            if should_stop():
                return False
            await asyncio.sleep(1)
            while current < total:
                if should_stop():
                    return False
                await turn("下一页", current + 1)
                current += 1
                logger.progress(f"{lesson.title[:20]} 页数:", f"{current}/{total}")
                await asyncio.sleep(1)
            for _ in range(12):
                if should_stop():
                    return False
                await asyncio.sleep(0.5)
            return True
        except Exception as exc:
            logger.warn(f"智慧职教文档翻页未完成：{Logger.summarize(exc)}")
            return False

    async def _dismiss_resume(self, page: Page) -> None:
        box = page.locator(".el-message-box").filter(has_text="上次观看到")
        if await box.count() and await box.first.is_visible():
            confirm = box.first.get_by_role("button", name="确定", exact=True)
            if await confirm.count():
                await confirm.first.click()
            else:
                await box.first.locator("button.el-button--primary").click()
            try:
                await box.first.wait_for(state="hidden", timeout=15000)
            except Exception:
                logger.warn("智慧职教续播提示未关闭，请在浏览器中确认。")

    async def get_progress(self, page: Page) -> str:
        return await page.evaluate("""() => {
            const v = document.querySelector('video,audio');
            return v && Number.isFinite(v.duration) && v.duration > 0
                ? `${Math.floor(v.currentTime / v.duration * 100)}%` : '';
        }""")

    async def lesson_finished(self, page: Page, lesson: Lesson) -> bool:
        await self._dismiss_resume(page)
        return await page.evaluate("() => !!document.querySelector('video,audio')?.ended")

    async def active_lesson_key(self, page: Page) -> str:
        return parse_qs(urlparse(page.url).query).get("id", [self._start_id])[0]

    async def detect_captcha(self, page: Page) -> bool:
        if (urlparse(page.url).hostname or "") != "sso.icve.com.cn":
            return False
        popup = page.locator("#aliyunCaptcha-window-popup").first
        if await popup.count():
            return await popup.is_visible()
        frames = page.locator('iframe[src*="captcha" i], iframe[src*="aliyun" i]')
        if any([await frames.nth(i).is_visible() for i in range(await frames.count())]):
            return True
        text = await page.inner_text("body", timeout=5000)
        return any(hint in text for hint in ("拖动拼图", "请完成安全验证", "向右滑动完成验证"))

    async def captcha_cleared(self, page: Page) -> bool:
        return not await self.detect_captcha(page)
