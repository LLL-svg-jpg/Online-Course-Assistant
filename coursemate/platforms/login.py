"""只在平台自己的 HTTPS 登录页选择可见的密码表单。"""
import asyncio
import re
from urllib.parse import urlsplit

from playwright.async_api import Error

from ..logger import Logger

PASSWORD_TAB = re.compile(r'^(?:切换到?)?(?:账[号户]密码|帐号密码|密码|账[号户]|帐号|用户名密码|学号密码)\s*登\s*录$')
USER = ('input#phone, input#uunnmm, input#username, input#mobile, input[name="userid" i], '
        'input[name="phoneNumber"], input[name="mobile"], input[name="username" i], input[name="loginName" i], '
        'input[name="account"], input[name="phone"], input[autocomplete="username"], '
        'input[placeholder*="账号"], input[placeholder*="帐号"], input[placeholder*="手机号"], '
        'input[placeholder*="用户名"], input[placeholder*="学号"]')
PASSWORD = 'input[type="password"], input#pwd, input[autocomplete="current-password"]'


async def login_visible(page):
    for frame in page.frames:
        if frame.parent_frame and not await (await frame.frame_element()).is_visible():
            continue
        if await frame.locator(PASSWORD).and_(frame.locator(':visible')).count():
            return True
        if await frame.get_by_text(PASSWORD_TAB).and_(frame.locator(':visible')).count():
            return True
    return False


async def password_form(page, hosts, button_selector, logged_in, entry=None):
    opened = switched = False
    for _ in range(80):
        try:
            if await logged_in(page):
                return None
            if entry and not opened:
                link = page.get_by_text(entry).and_(page.locator(':visible'))
                if await link.count() == 1:
                    await link.click(timeout=5000)
                    opened = True
                    continue
            for frame in page.frames:
                original = frame.url
                url = urlsplit(original)
                if url.scheme != 'https' or url.hostname not in hosts:
                    continue
                if frame.parent_frame and not await (await frame.frame_element()).is_visible():
                    continue
                password = frame.locator(PASSWORD).and_(frame.locator(':visible'))
                if not await password.count():
                    tab = frame.get_by_text(PASSWORD_TAB).and_(frame.locator(':visible'))
                    if not switched and await tab.count() == 1:
                        await tab.click(timeout=2500)
                        switched = True
                    continue
                user = frame.locator(USER).and_(frame.locator(':visible'))
                submit = frame.locator(button_selector).and_(frame.locator(':visible'))
                if not await submit.count():
                    submit = frame.get_by_role("button", name=re.compile(r'^登\s*录$'))
                if not await submit.count():
                    submit = frame.get_by_text(re.compile(r'^登\s*录$')).and_(frame.locator(':visible'))
                if await user.count() == await password.count() == await submit.count() == 1:
                    # 绑定当前文档的控件，跳转后不把密码填到新页面的同名输入框。
                    controls = [await field.element_handle(timeout=1000) for field in (user, password, submit)]
                    if frame.url == original:
                        return frame, *controls
        except Error:
            if page.is_closed():
                raise
        await asyncio.sleep(.25)
    Logger().warn("未找到明确的账号密码表单，请在浏览器中完成登录。")
    return None
