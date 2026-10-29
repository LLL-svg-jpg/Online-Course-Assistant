"""新版独立测评与掌握度面板的入口。"""
from ..zhihuishu_assessment import assessment_kind
from urllib.parse import urlsplit
from .base import register
from .zhihuishu import ZhihuishuAdapter


@register
class ZhihuishuAssessmentAdapter(ZhihuishuAdapter):
    name = '知道智慧树'

    @classmethod
    def match(cls, url):
        return bool(assessment_kind(url))

    async def is_logged_in(self, page):
        from .zhihuishu_polymas import ZhihuishuPolymasAdapter

        host = urlsplit(page.url).hostname or ''
        if host == 'polymas.com' or host.endswith('.polymas.com'):
            return await ZhihuishuPolymasAdapter.is_logged_in(self, page)
        return await super().is_logged_in(page)

    async def login(self, page, context, username, password):
        from .zhihuishu_polymas import ZhihuishuPolymasAdapter

        host = urlsplit(self.task_url).hostname or ''
        if host == 'polymas.com' or host.endswith('.polymas.com'):
            await ZhihuishuPolymasAdapter.login(self, page, context, username, password)
        else:
            await super().login(page, context, username, password)

