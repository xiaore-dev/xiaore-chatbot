from re import IGNORECASE, compile as compile_pattern

from chatbot.entertainment import current_time


_POLITE_PREFIX = compile_pattern(
    r"^(?:请问|请告诉我|告诉我|麻烦(?:帮我|告诉我)?|请帮我|帮我|我想知道|想知道)\s*",
)
_IDENTITY = compile_pattern(
    r"(?:你(?:现在|到底)?是谁(?:呀|啊)?|你是(?:真人|人类|机器人|QQ\s*机器人)吗|你(?:究竟)?是什么(?:机器人|身份))",
    IGNORECASE,
)
_LOCAL_TIME = compile_pattern(
    r"(?:(?:报|查)(?:一下)?)?(?:现在(?:是)?(?:几[点點](?:钟)?|什么时间|几点几分)(?:了)?|当前时间(?:是多少)?)",
)

_WEATHER_TIME = r"(?:今天|今日|明天|后天|今晚|明早|现在|当前|实时|最新)"
_PLACE = r"[\u3400-\u9fff]{1,10}"
_WEATHER_SUBJECT = r"(?:天气(?:预报|情况|怎么样|如何)?|气温(?:多少|几度)?|(?:会)?(?:下雨|下雪)吗)"
_LOOKUP = r"(?:查(?:询|一下)?|看(?:看|一下)|搜(?:索|一下)?)"
_WEATHER = compile_pattern(
    rf"(?:{_LOOKUP})?(?:{_WEATHER_TIME}(?:{_PLACE})?|{_PLACE}{_WEATHER_TIME})的?{_WEATHER_SUBJECT}"
    rf"|{_LOOKUP}(?:{_PLACE})?的?{_WEATHER_SUBJECT}"
    rf"|(?:{_PLACE}的?)?天气(?:预报|怎么样|如何)",
)
_NON_LOOKUP = compile_pattern(
    rf"^(?:{_WEATHER_TIME}(?:想|要|请|帮我)?|我想)?"
    r"(?:写|续写|创作|编|翻译|解释|描述|模拟|假设|根据|总结|分析|讨论|聊聊|聊一聊|谈谈)",
)
_NEWS = compile_pattern(
    rf"(?:{_LOOKUP})?(?:今天|今日|现在|刚刚|最近|最新)(?:的|都有什么|都有哪些|有什么|有哪些|发生了什么)?"
    rf"(?:国内|国际|热点|重大|体育|财经)?(?:新闻|大事|热点)|{_LOOKUP}(?:新闻|热点)",
)
_MARKET = compile_pattern(
    rf"(?:{_LOOKUP})?(?:现在|当前|今天|今日|最新|实时)?"
    r"(?:比特币|BTC|以太坊|ETH|黄金|金价|油价|美元兑人民币|人民币兑美元|[\u3400-\u9fff]{2,8}(?:股价|汇率))"
    r"(?:的)?(?:现在|今天|今日)?(?:价格|报价|行情|汇率|是?多少(?:钱)?|什么价)",
    IGNORECASE,
)

_SUMMARY_SUBJECT = r"(?:我们|咱们|群里|群内|本群|这个群)"
_SUMMARY_TIME = r"(?:刚才|刚刚|方才|此前|之前|前面|最近|上次|今天|昨天|上周)"
_SUMMARY_TOPIC = (
    r"(?:群聊|聊天|对话|讨论)(?:过的)?(?:记录|内容|要点)?|(?:聊|说|讨论)(?:过|了|的)?(?:什么|啥|哪些内容|内容)"
)
_SUMMARY = compile_pattern(
    rf"(?:总结|概括|回顾|复盘|整理|梳理)(?:一下|下)?"
    rf"(?:{_SUMMARY_SUBJECT})?(?:{_SUMMARY_TIME})?(?:{_SUMMARY_SUBJECT})?的?(?:{_SUMMARY_TOPIC})",
)
_GROUP_WORDS = ("群里", "群内", "本群", "这个群", "群聊")


def local_task_reply(
    task: str, *, has_session_history: bool, has_group_context: bool,
) -> tuple[str, str] | None:
    """Answer standalone requests that have a reliable local response."""
    query = _POLITE_PREFIX.sub("", task.strip().rstrip("。！？.!?").rstrip())
    if _IDENTITY.fullmatch(query):
        return "identity", "我是这个 QQ 机器人，可以和你聊天，也可以帮你处理一些任务。"
    if _LOCAL_TIME.fullmatch(query):
        return "local_time", f"服务器当前时间是 {current_time()}。"
    if not _NON_LOOKUP.match(query) and any(
        pattern.fullmatch(query) for pattern in (_WEATHER, _NEWS, _MARKET)
    ):
        return "live_lookup_unavailable", "我这里查不了实时数据。你可以把看到的预报、报道或行情贴过来，我帮你看。"
    if _SUMMARY.fullmatch(query):
        if any(word in query for word in _GROUP_WORDS):
            if not has_group_context:
                return "no_chat_evidence", "我这次没看到可以总结的群聊消息。你可以贴一下要总结的那段。"
        elif not (has_session_history or has_group_context):
            return "no_chat_evidence", "我这次没看到前面的对话。你可以把要总结的内容发给我。"
    return None
