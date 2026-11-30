"""Separate a requested action from an ordinary answer, regardless of the mentioned role."""

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class RequestIntent:
    mode: str
    reason: str
    explicit_chat: bool = False


def execution_mode(instruction):
    """Default to full workflow capability; only explicit chit-chat stays lightweight.

    Following DeerFlow's harness design, never strip planning or delegation tools via
    brittle keyword regexes — let the model decide whether to act directly, plan steps,
    or delegate subtasks.
    """
    if IntentRouter().classify(instruction).explicit_chat:
        return "direct"
    return "workflow"


def clarification_reply(instruction, previous):
    """Recognize short answers to an unfinished request for names/paths, not generic chat."""
    if not previous or previous.intent != "work" or len(instruction) > 500:
        return False
    if IntentRouter().classify(instruction).explicit_chat:
        return False
    question = previous.result or ""
    return bool(
        re.search(
            r"(?:请.{0,15}(?:提供|告诉|指定|确认)|(?:叫|名称|名字|路径|位置|文件名).{0,20}[？?])", question
        )
        and re.search(r"(?:名称|名字|叫|路径|位置|文件名|哪.{0,5}(?:目录|文件夹))", question)
        and (local_operation(previous.description) or re.search(r"(?:导出|保存|写入)", previous.description))
    )


def local_operation(instruction):
    """Keep local operations independent of an accidentally enabled search toggle."""
    if re.search(
        r"(?:联网|搜索|检索|查找资料|最新|新闻|来源|web_search|search\b|browse\b|"
        r"(?:github|gitlab|网页|网站|网上).{0,15}(?:找|搜|查)|(?:找|搜|查).{0,15}(?:github|gitlab|仓库|网页|网站))",
        instruction,
        re.I,
    ):
        return False
    return bool(
        re.search(
            r"(?:创建|新建|建立|读取|写入|保存|导出|转换|存到|放到|列出|检查|运行|执行|删除|重命名|移动|复制|"
            r"create\b|mkdir\b|read\b|write\b|list\b|run\b)",
            instruction,
            re.I,
        )
        and re.search(
            r"(?:文件|目录|文件夹|桌面|磁盘|路径|脚本|命令|GPU|显卡|本地|csv|pdf|excel|"
            r"folder\b|directory\b|desktop\b|file\b|nvidia-smi)",
            instruction,
            re.I,
        )
    )


DIRECT_GUIDANCE = """\n【轻量直接回答】
如本轮为简单提问或单步小操作，直接完成并简洁回复，不必为了凑步骤而建清单或派单；
若实际需要多步骤执行或并行分工，可随时调用 plan_steps 或 dispatch_subtasks。"""

UNATTENDED_EVENT_GUIDANCE = """\n【事件驱动无人值守模式】
本轮由定时巡检或外部事件自动触发，人类当前不在线等待同步回复。
- 不要调用 ask_clarification 等待人类选择；对于低风险、只读或可逆操作，采用最小合理假设自主推进，并在汇报中说明关键假设。
- 高风险或不可逆操作仍须遵守权限与审批机制，不得绕过。
- 发现真实异常、完成重要交付或遇到无法自主解决的阻塞时，给出清晰、结构化的主动汇报（含证据与建议动作）；
- 若配置了静默巡检且一切正常，以 [NO_ACTION] 开头简要说明即可，避免打扰人类注意力。"""


class IntentRouter:
    explanation = re.compile(
        r"^(?:(?:请|帮我|给我|能否|可以|麻烦|简单|详细|通俗地|用大白话|再|一下|下)\s*)*"
        r"(?:解释|介绍|讲解|讲讲|说明|科普|说说|什么是|如何|为什么|怎么|区别|比较|对比|"
        r"explain\b|describe\b|what\s+(?:is|are)\b|how\s+(?:does|do|to)\b)",
        re.I,
    )
    actions = re.compile(
        r"(?:搜索|检索|查找|查询|查一下|查下|查|检查|调研|核实|联网|访问|抓取|浏览|下载|读取|读一下|写入|保存|"
        r"运行|执行|部署|安装|删除|创建|新建|建立|生成|制作|绘制|画一|画张|生图|整理|撰写|完成|处理|记住|记下|"
        r"收集|核算|计算|输出|导出|转换|写成|做成|存到|放到|找|搜|"
        r"search\b|research\b|fetch\b|browse\b|download\b|read\b|write\b|save\b|run\b|execute\b|"
        r"deploy\b|install\b|delete\b|create\b|generate\b|draw\b|remember\b|export\b|convert\b|find\b)",
        re.I,
    )
    work_objects = re.compile(
        r"(?:今天|今日|实时|最新|新闻|资料|论文|来源|引用|参考文献|报告|调研|文件|目录|路径|脚本|命令|"
        r"服务器|显卡|GPU|海报|图片|插画|图像|视频|网页|网站|数据库|代码库|项目|测试|PPT|幻灯片|"
        r"方案|文档|计划|部署|任务|结果|环境|配置|使用率|课表|表格|仓库|github|csv|pdf|excel|disk\b|file\b|folder\b|directory\b|script\b|command\b|server\b|"
        r"news\b|report\b|image\b|picture\b|poster\b|website\b|database\b|project\b)",
        re.I,
    )
    sources = re.compile(
        r"(?:联网|实时|今天|今日|最新|(?:附|带|提供|给出|注明|标注).{0,8}(?:来源|引用|参考文献))", re.I
    )
    greeting = re.compile(
        r"^(?:你好|您好|嗨|哈喽|早上好|晚上好|谢谢|感谢|辛苦了|hello|hi|hey|thanks)[!！。.,，\s]*$", re.I
    )
    capability = re.compile(
        r"(?:你(?:们)?(?:是|能|会|可以)|能做什么|有什么能力|做个自我介绍|自我介绍|who are you|what can you do)",
        re.I,
    )

    def classify(self, instruction, previous_mode=None):
        text = instruction.strip()
        if re.fullmatch(r"(?:继续|接着做|继续做|继续执行|接着|continue|proceed)[。.!！\s]*", text, re.I):
            return RequestIntent(previous_mode or "chat", "follow_up")
        if self.greeting.fullmatch(text):
            return RequestIntent("chat", "greeting", True)
        clauses = re.split(
            r"[，,。；;\n]|(?:然后|并且|同时|并)(?=.{1,})|\band\s+(?=(?:search|run|create|fetch|save)\b)",
            text,
            flags=re.I,
        )
        explanatory = bool(self.explanation.match(text))
        for index, clause in enumerate(clauses):
            if not clause.strip():
                continue
            conceptual = bool(self.explanation.match(clause.strip()))
            if conceptual and not self.sources.search(clause):
                continue
            if re.search(r"(?:画[一张幅个]|(?:运行|执行)\s*[a-zA-Z_./])", clause):
                return RequestIntent("work", "explicit_execution_or_drawing")
            if self.actions.search(clause) and self.work_objects.search(clause):
                return RequestIntent("work", "explicit_action")
            if (conceptual or index > 0) and self.sources.search(clause):
                return RequestIntent("work", "sources_requested")
        if re.search(r"(?:记住|记下|remember\b)", text, re.I) and not explanatory:
            return RequestIntent("work", "memory_requested")
        if (
            explanatory
            or self.capability.search(text)
            or re.search(r"(?:是什么[？?。!！\s]*$|写.{0,8}(?:诗|笑话|故事|求和函数))", text)
        ):
            return RequestIntent("chat", "explanation_or_capability", True)
        return RequestIntent("chat", "direct_answer")


SOFT_CHAT_GUIDANCE = """\n【对话与操作】
先直接理解用户本轮意图。若只是聊天就回答；若用户要求读取、写入、导出、查找等真实操作，
可以调用当前 tools 中已授权的工具，不要因为没有命中固定关键词就声称工具被禁用。
只根据本轮实际工具列表和工具结果判断可用性；历史消息中的权限错误不代表本轮仍被禁止。"""


CHAT_GUIDANCE = """\n【本轮为直接对话】
请直接回应本轮用户的问候、提问、解释或文字请求。只使用已有知识，不调用工具、不联网检索、
不规划任务、不派单、不为凑步骤而创建清单。概念解释用清楚的语言和适当例子即可，
无需主动升级成论文检索或研究报告。若缺少必要资料，明确说明并向用户询问。
被群体点名时以自己的身份独立回答，不代替其他成员发言。"""

BROADCAST_GUIDANCE = """\n【被直接点名】
本轮由用户直接点名你，请以自己的身份独立完成并回复，不要代替其他成员回答。
不要调用 dispatch_subtasks 转交任务；你不会收到其他成员的回答或主群聊历史。"""
