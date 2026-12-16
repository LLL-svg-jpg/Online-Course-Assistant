"""考试核对只记录作答状态，不记录题干、选项内容或账号。"""
import re

from .logger import Logger

logger = Logger()


def review_answer(number, question, answer=None, *, filled=False, existing=False):
    kind = {'single': '单选', 'multiple': '多选', 'judge': '判断', 'fill': '填空'}.get(question.qtype, '未知题型')
    prefix = f'考试核对 本轮第 {number} 题（{kind}）'
    if existing:
        logger.info(prefix + '已有答案，未覆盖。')
        return
    if not answer or answer.empty:
        logger.warn(prefix + '没有可用答案，请人工核对。')
        return
    source = {'cache': '题库', 'verified': '网站反馈', 'ai': 'AI'}.get(answer.source, '其他')
    if answer.source == 'ai':
        source += f' 置信度 {answer.confidence:.0%}'
    status = '页面已填写，保存待核对' if filled else '未确认填写'
    message = f'{prefix}{source}，{status}。'
    if not filled:
        logger.warn(message + '请人工核对。')
    else:
        logger.info(message)


async def question_count_matches(page, answered, *, exam=False, cards=0):
    text = await page.locator('body').inner_text()
    if not exam and re.search(r'期末考试|期中考试|正式考试', text):
        logger.info('正式考试请核对后手动交卷。')
        return False
    totals = [int(n) for n in re.findall(r'(?:共|总计|合计)\s*(\d+)\s*(?:道|小)?题', text)]
    if cards:
        totals.append(cards)
    if not answered or any(n != answered for n in totals):
        logger.warn(f'已答 {answered} 题，与页面题数或答题卡不符，请人工核对。')
        return False
    if exam and not totals:
        logger.warn(f'页面未显示可核对的总题数，本轮确认填写 {answered} 题，请检查答题卡。')
    return True
