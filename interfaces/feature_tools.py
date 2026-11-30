"""扩展生活能力的自然语言工具。"""

import asyncio
import re

from maibot_sdk import Tool

from ..core.models import RoutineInput, ChatArrangement
from ..integrations.chat_context import requested_picture
from ..integrations.life_images import FINISH_IMAGE, SENT_IMAGE, asks_selfie, deferred_picture, explicit_resend


def parameters(properties, required):
    """将模型定义放到工具参数根层，供嵌套字段的引用使用。"""
    definitions = {name: definition for value in properties.values() for name, definition in value.get("$defs", {}).items()}
    fields = {name: {key: value for key, value in field.items() if key != "$defs"} for name, field in properties.items()}
    result = {"type": "object", "properties": fields, "required": required, "additionalProperties": False}
    if definitions:
        result["$defs"] = definitions
    return result


class FeatureTools:
    @Tool("maiweave_show_life", visibility="visible", timeout_ms=50000, description="按本聊天可见经历配图，不是真实拍摄。只在对方明确要图时 send；再拍一张、换姿势或机位都是新图，只有明确要重发原图才 resend。list 只查候选，不启动任务。指代不明先问想看哪张，没有对应经历就说明，不随便配一张。", parameters=parameters({
        "action": {"type": "string", "enum": ["list", "send"]},
        "mode": {"type": "string", "enum": ["fresh", "resend"], "description": "新构图用 fresh；仅在对方明确要求再次发送同一张图时用 resend。"},
        "experience_id": {"type": "string", "description": "与用户所指画面对应的可见经历编号"},
        "framing": {"type": "string", "maxLength": 300, "description": "这一次的主体、姿势、机位及明确的穿着；未知细节不要当作经历事实"},
    }, ["action"]))
    async def show_life(self, action: str, experience_id: str = "", framing: str = "", mode: str = "fresh", **kwargs):
        self.require_life()
        session = kwargs["stream_id"]
        request_id, request_text = self.life_images.group_photo_requests.get(session, ("", ""))
        requested_at = self.now()
        chat = self.chat_context
        incoming = request_text or chat.messages.get(session, "").strip()
        if mode not in {"fresh", "resend"} or action not in {"list", "send"}:
            raise ValueError("请选择查询或发送，以及有效的发图模式")
        # 只按来信确认重发，工具参数和描述旧图的 framing 都不是授权。
        original_requested = explicit_resend(incoming)
        state = {}
        chat.image_tool_state[session] = state
        def report(status, instruction):
            state.update(status=status, instruction=instruction)
            return dict(state)

        if mode == "resend" and not original_requested and not requested_picture(incoming):
            return report("待澄清", "对方未明确要求重发原图，先问清对象；没有发图。")
        mode = "resend" if original_requested else "fresh"
        if deferred_picture(incoming) or session in chat.proactive_turns:
            return report("未启动", "本轮没有立即发图的请求，不生成也不重发。")
        recent = self.living.receipts.context(session, self.now())
        shared_id = next((r["experience_id"] for r in recent if r.get("experience_id")), "")
        query = (incoming + " " + framing).strip()
        items = self.life_images.candidates(session, query, shared_id, mode=mode, request=incoming, now=self.now())
        if action == "list":
            if request_id and asks_selfie(incoming):
                if self.config.diary.image_service_enabled:
                    event = self.life_images.selfie_subject(session, self.now())
                    items = [{"id": event["id"], "summary": event["summary"], "has_image": False, "sent_in_this_chat": False,
                              "action_hint": "按此刻的地点和时间生成自拍"}]
                else:
                    items = []
            pending = self.life_images.list_receipts.get(session)
            if pending and pending[1] is None:
                self.life_images.list_receipts[session] = (pending[0], tuple(row["id"] for row in items))
            note = ("只查到候选，未生成或发送。明确要图且有对应经历才调 send，不确定对象先问想看哪张。" if items else
                    "没有可用的对应图片或经历，未生成或发送。说明缺少什么，或问清对象，不要报告生图失败。")
            return {**report("仅查询", note), "mode": mode, "items": items,
                    "enabled": self.config.diary.chat_images_enabled and (self.config.diary.image_service_enabled or bool(items)),
                    "generation_enabled": self.config.diary.image_service_enabled}
        if not self.config.diary.chat_images_enabled:
            return report("未启动", "聊天图片已关闭，没有发图。")
        if not experience_id:
            return report("待澄清", "没有指明要看哪段经历，先问对方想看什么。")
        self.engine.owned("experience", experience_id, session)
        if mode == "fresh" and not self.config.diary.image_service_enabled:
            return report("未启动", "新图生成服务已关闭，本次没有出图；不能用旧图代替。")
        if (session, experience_id) in self.life_images.pending_requests:
            return report("正在生成，请稍等", FINISH_IMAGE)
        if mode == "resend" and not any(row["id"] == experience_id for row in items):
            return report("未启动", "未找到与此请求对应的可见经历或可重发原图。先核对对象，不编造现场或报告失败。")

        done = asyncio.Event()
        pending = "本次发图请求已受理，尚无送达回执。只等图用 wait；另有话题可 reply 并设 after_reply=stop。"
        report("进行中", pending)
        async def deliver():
            try:
                result = await self.life_images.requested(experience_id, session, requested_at, framing=query[:300], mode=mode, request_id=request_id)
                if result.get("status") == "已发送" and result.get("message_id"):
                    state.update(result, instruction=SENT_IMAGE)
                else:
                    report("待核对", "未取得本次送达回执，不说已发，也不推断失败。")
            except ValueError as error:
                report("未送达", str(error))
                raise
            except Exception:
                report("失败", "本次发图操作确实失败，后台会按错误处理，不要重复报错。")
                raise
            finally:
                done.set()
        job = self.start_job("重发本聊天的原图" if mode == "resend" else "生成新图并发送到当前聊天", deliver())
        try:
            await asyncio.wait_for(done.wait(), self.life_images.short_wait)
        except TimeoutError:
            pass
        return {**job, **state, "mode": mode}

    @Tool("maiweave_chat_arrangement", description="保存聊天中已确定的角色本人临时安排，如调休、请假。填写适用时间、原话依据，调休blocked_kinds填work；更新同一事项传record_id，取消限制时填空blocked_kinds。cancel_plan_ids用于取消已有日程；plan_updates按plan_id和patch改期，沿用日程与出行逻辑。用户自己的作息使用maiweave_person_state。成功后再向用户确认安排。", parameters=parameters({"arrangement": ChatArrangement.model_json_schema()}, ["arrangement"]))
    async def chat_arrangement(self, arrangement: dict, **kwargs):
        self.require_life()
        return self.chat_schedule.save(ChatArrangement.model_validate(arrangement), kwargs["stream_id"], kwargs.get("user_id", ""), self.now())

    @Tool("maiweave_books", description="list按page分页查看书目，notes按book_id与page查询已读笔记；page从0开始。select选择下次读物；switch立即换读并沿用剩余时间，chapters分页查看章节，seek从chapter指定的章节读起，skip跳过当前章；chapter从0开始。用户要求换书或跳章时调用对应操作。schedule安排阅读日程，location可指定已有地点，start留空时先出行再阅读。", parameters=parameters({
        "action": {"type": "string", "enum": ["list", "notes", "select", "schedule", "switch", "chapters", "seek", "skip"]}, "book_id": {"type": "string"},
        "location": {"type": "string", "description": "阅读地点名称，留空使用当前地点"},
        "chapter": {"type": "integer", "minimum": 0},
        "start": {"type": "string"}, "minutes": {"type": "integer", "enum": [15,30,45,60]}, "page": {"type": "integer"},
    }, ["action"]))
    async def books_tool(self, action: str, book_id: str = "", start: str = "", minutes: int = 30, page: int = 0, location: str = "", chapter: int = 0, **kwargs):
        self.require_life()
        if action == "list":
            books = [b for b in self.store.all("book") if not b.get("archived")]
            return {"total_books": len(books), "page": max(0, page), "books": [{k: (b[k][:100] if isinstance(b[k], str) else b[k]) for k in ("id", "title", "author", "status", "chapter", "chapter_count")} for b in books[max(0,page)*5:(max(0,page)+1)*5]]}
        if action == "notes":
            rows = [n for n in self.store.all("book_note") if n["status"] == "已完成" and (not book_id or n["book_id"] == book_id)]
            rows.sort(key=lambda n: n["finished_at"], reverse=True)
            return {"total": len(rows), "page": max(0, page), "items": [{k: n[k][:500] for k in ("book_id", "book_title", "chapter_title", "summary", "thoughts", "quote", "question")} for n in rows[max(0,page)*2:(max(0,page)+1)*2]]}
        if action == "chapters":
            return self.books.chapters(book_id, page)
        if action in {"switch", "seek", "skip"}:
            return self.books.navigate(action, book_id, chapter, self.spatial, self.now(), kwargs["stream_id"], kwargs.get("user_id", ""))
        if action == "select":
            return self.books.select(book_id)
        if action == "schedule":
            return self.books.schedule(book_id, start, minutes, self.spatial, self.now(), kwargs["stream_id"], kwargs.get("user_id", ""), location=location)
        raise ValueError("未知书架操作")

    @Tool("maiweave_continuity", description="管理生活接续。status 查看偏好和持续事项；reflect 为已完成活动生成或重试具体结果；outline/revise_goal 分解或调整目标阶段；replan 根据临时事件重排可变动安排；save_thread 保存用户提到的起床、面试等值得到时关心的事情，填写 due_at 和具体 context；先用 status 查询已有事项，改时间时传原 record_id，取消或提前说结果时用 resolve_thread 结束原事项。用户作息同时用 maiweave_person_state 保存近况结束时间。", parameters=parameters({
        "action": {"type": "string", "enum": ["status", "reflect", "outline", "revise_goal", "replan", "save_thread", "resolve_thread"]},
        "record_id": {"type": "string"}, "title": {"type": "string"}, "context": {"type": "string"},
        "due_at": {"type": "string", "description": "带时区的跟进时间；用户只说下午时可采用当天15点，并在 context 说明这是估计的关心时间"}, "expires_at": {"type": "string", "description": "跟进截止时间，省略时为跟进时间后24小时"}, "reason": {"type": "string"}, "unavailable_until": {"type": "string"},
    }, ["action"]))
    async def continuity_tool(self, action: str, record_id: str = "", title: str = "", context: str = "", due_at: str = "",
                              reason: str = "", unavailable_until: str = "", expires_at: str = "", **kwargs):
        self.require_life()
        session, now = kwargs["stream_id"], self.now()
        if action == "status":
            return self.continuity.context(session, now)
        if action == "reflect":
            self.engine.owned("plan", record_id, session)
            return await self.continuity.reflect(record_id, now)
        if action in {"outline", "revise_goal"}:
            self.engine.owned("goal", record_id, session)
            return await self.continuity.outline(record_id, now, revise=action == "revise_goal")
        if action == "replan":
            if not reason.strip() or not unavailable_until:
                raise ValueError("临时调整需说明具体原因和结束时间")
            until = self.engine.time(unavailable_until)
            affected = [p for p in self.store.all("plan") if p["status"] in {"scheduled", "active"}
                        and self.engine.time(p["start"]) < until and self.engine.time(p["end"]) > now]
            self.living.check_influence(session, kwargs.get("user_id", ""), affected)
            return self.living.adjust(now, reason, unavailable_until)
        if action == "save_thread":
            return self.continuity.save_thread(title, context, session, due_at, now, record_id, expires_at=expires_at)
        if action == "resolve_thread":
            return self.continuity.resolve_thread(record_id, session, now)
        raise ValueError("未知生活接续操作")

    @Tool("maiweave_world", description="查询真实天气和外部资料。status 查看已有数据；weather 刷新天气；search 使用 MaiBot 联网搜索；read 读取网页。外部资料带有来源与采集时间，供了解环境和讨论话题使用；工具操作按当前对话的需求执行。", parameters=parameters({
        "action": {"type": "string", "enum": ["status", "weather", "search", "read"]},
        "query": {"type": "string"}, "url": {"type": "string"},
    }, ["action"]))
    async def world_tool(self, action: str, query: str = "", url: str = "", **kwargs):
        self.require_life()
        if action == "status":
            return {**self.world.context(self.now()), "discoveries": self.world.discoveries(kwargs.get("stream_id", ""), query)}
        if action == "weather":
            return await self.world.weather(self.now())
        if action == "search":
            return await self.world.search(query, self.now())
        if action == "read":
            return await self.world.read(url, self.now())
        raise ValueError("未知外部世界操作")

    @Tool("maiweave_routine", description="管理每天、每周或每月的重复日程。save 提供完整规则；rule_id 为空表示创建，否则修改整条规则。skip 跳过指定日期，cancel 停止今后重复。周一为0，周日为6。", parameters=parameters({
        "action": {"type": "string", "enum": ["list", "save", "skip", "cancel"]},
        "routine": RoutineInput.model_json_schema(), "rule_id": {"type": "string"}, "on_date": {"type": "string"},
    }, ["action"]))
    async def routine_tool(self, action: str, routine: dict | None = None, rule_id: str = "", on_date: str = "", **kwargs):
        self.require_life()
        session, now = kwargs["stream_id"], self.now()
        self.engine.advance(now)
        if action == "list":
            return [r for r in self.store.all("routine") if self.engine.visible(r, session)]
        if action == "save":
            result = self.rhythm.save(RoutineInput.model_validate(routine or {}), session, now, rule_id, user_id=kwargs.get("user_id", ""))
            self.rhythm.materialize(now)
            return {"rule": result, "issues": [i for i in self.store.all("routine_issue") if i["routine_id"] == result["id"]]}
        if action == "skip":
            return self.rhythm.skip(rule_id, on_date, session, now)
        if action == "cancel":
            return self.rhythm.cancel(rule_id, session, now)
        raise ValueError("未知重复日程操作")

    @Tool("maiweave_space", description="查询角色虚拟地图和路线，开始出行，添加地点或连接路线。路线为双向、耗时按分钟；移动进度按路线耗时更新。map 查看已登记地点，route 查看耗时，move 出发。", parameters=parameters({
        "action": {"type": "string", "enum": ["map", "route", "move", "save_place", "save_route"]},
        "origin": {"type": "string"}, "destination": {"type": "string"}, "name": {"type": "string"},
        "description": {"type": "string"}, "outdoor": {"type": "boolean"},
        "minutes": {"type": "integer", "minimum": 1}, "mode": {"type": "string"},
        "fare": {"type": "integer", "minimum": 0, "description": "单程车费，知道票价时填写，免费填0"},
    }, ["action"]))
    async def space_tool(self, action: str, origin: str = "", destination: str = "", name: str = "", description: str = "",
                         outdoor: bool = False, minutes: int = 1, mode: str = "步行", fare: int | None = None, **kwargs):
        self.require_life()
        self.engine.advance(self.now())
        if action == "map":
            return self.life_map(self.engine.plans(kwargs["stream_id"]))
        if action == "route":
            return self.spatial.route(origin or self.engine.state()["location"], destination)
        if action == "move":
            return self.spatial.move(destination, kwargs["stream_id"], self.now())
        if action == "save_place":
            return self.spatial.save_place(name, outdoor, description)
        if action == "save_route":
            return self.spatial.save_route(origin, destination, minutes, mode, fare)
        raise ValueError("未知地点操作")

    @Tool("maiweave_dream", description="回忆已经保存的梦境，或为一段已完成睡眠生成梦境。梦境保存在独立档案中，回忆时以梦境视角讲述。", parameters=parameters({
        "action": {"type": "string", "enum": ["list", "generate"]}, "plan_id": {"type": "string"},
    }, ["action"]))
    async def dream_tool(self, action: str, plan_id: str = "", **kwargs):
        self.require_life()
        if action == "list":
            return [d for d in self.store.all("dream") if self.engine.visible(d, kwargs["stream_id"])][-5:]
        if action == "generate":
            self.engine.owned("plan", plan_id, kwargs["stream_id"])
            return await self.dreams.generate(plan_id, self.now())
        raise ValueError("未知梦境操作")

    @Tool("maiweave_habits", description="查询从已完成活动学到的习惯，立即学习，或启用、忽略一条习惯。每条习惯关联已完成活动的记录。", parameters=parameters({
        "action": {"type": "string", "enum": ["list", "learn", "enable", "disable"]}, "habit_id": {"type": "string"},
    }, ["action"]))
    async def habits_tool(self, action: str, habit_id: str = "", **kwargs):
        self.require_life()
        if action == "learn":
            self.rhythm.learn(self.now())
        if action in {"learn", "list"}:
            return [h for h in self.store.all("habit") if self.engine.visible(h, kwargs["stream_id"])]
        if action in {"enable", "disable"}:
            return self.rhythm.toggle(habit_id, action == "enable", kwargs["stream_id"])
        raise ValueError("未知习惯操作")
