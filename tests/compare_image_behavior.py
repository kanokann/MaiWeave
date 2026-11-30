"""使用同一套离线聊天与图片服务，通过插件入口观察官方版和定制版。"""

import asyncio
import io
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import OpenerDirector

ROOT, OUTPUT = map(Path, sys.argv[1:])
os.environ["MAIWEAVE_TEST_ROOT"] = str(ROOT.resolve())
sys.path.insert(0, str(Path(__file__).resolve().parent))
from image_comparison_fixture import OfflineImageFixture, guard
from maiweave.core.models import ExperienceInput
from maiweave.integrations.diary_images import DiaryImages

sys.addaudithook(guard)
observations = {}
provider_request = DiaryImages.request


class Probe(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = OfflineImageFixture.asyncSetUp
    files = OfflineImageFixture.files

    async def send(self, text, event=None, session="chat-a"):
        self.p.chat_context.messages[session] = text
        result = await self.p.show_life("send", event or self.e, framing=text, stream_id=session)
        await asyncio.gather(*list(self.p.jobs), return_exceptions=True)
        return result

    async def test_list(self):
        """仅查询候选"""
        await self.p.show_life("list", framing="看看窗边自拍", stream_id="chat-a")
        return f"生成 {len(self.prompts)} 次，发送 {self.ctx.send.image.await_count} 次"

    async def test_auto(self):
        """同一经历连续主动发图"""
        for _ in range(2):
            await self.p.life_images.send(self.e, "chat-a", self.now)
        return f"生成 {len(self.prompts)} 次，发送 {self.ctx.send.image.await_count} 次"

    async def test_explicit(self):
        """原私聊明确重发，且生图服务已关闭"""
        await self.send("窗边自拍")
        first = self.ctx.send.image.await_args.args[0]
        self.p.config.diary.image_service_enabled = False
        await self.send("把刚才那张再发一次")
        same = self.ctx.send.image.await_count == 2 and self.ctx.send.image.await_args.args[0] == first
        return f"生成 {len(self.prompts)} 次，原字节再次送达：{yes(same)}"

    async def test_retake(self):
        """同一经历换机位再拍，保留两版"""
        await self.send("来一张窗边自拍")
        first = self.files()
        await self.send("把手机架在桌子上，换个机位再拍一张自拍")
        return f"生成 {len(self.prompts)} 次，留存 {len(self.files())} 份，首版仍在：{yes(first.items() <= self.files().items())}"

    async def test_camera(self):
        """首次拍摄就要求桌上固定机位"""
        await self.send("把手机架在桌子上拍张自拍")
        return f"传入桌上机位：{yes('架在桌' in self.prompts[-1])}；加入手持肩膀构图：{yes('持机侧肩膀靠近镜头' in self.prompts[-1])}"

    async def test_failed_retake(self):
        """已有旧图时，第二次拍摄遇到服务错误"""
        await self.send("窗边自拍")
        with patch.object(type(self.p.life_images.images), "request", side_effect=RuntimeError("模拟生图失败")) as generate:
            await self.send("换个机位再拍一张")
        return f"尝试新生成 {generate.call_count} 次；第二次投递 {self.ctx.send.image.await_count - 1} 次"

    async def test_public(self):
        """同一公开经历，乙私聊要求重发甲收到的图"""
        event = self.p.engine.record_experience(ExperienceInput(summary="窗边休息", source="simulated",
                    occurred_at=self.now.isoformat(), evidence="模拟记录"), "", self.now)["id"]
        await self.send("拍一张窗边自拍", event)
        before = self.ctx.send.image.await_count
        await self.send("把刚才那张再发我", event, "chat-b")
        return f"向乙投递 {self.ctx.send.image.await_count - before} 次"

    async def test_missing(self):
        """明确重发时原文件已丢失"""
        await self.send("窗边自拍")
        for name in self.files():
            (self.root / "diary_images" / name).unlink()
        try:
            result = await self.send("把刚才那张再发一次")
            status = result.get("status", "无状态")
        except FileNotFoundError:
            status = "打开文件时报错"
        return f"额外生成 {len(self.prompts)-1} 次，额外投递 {self.ctx.send.image.await_count-1} 次；{status}"

    async def test_old_receipt(self):
        """旧版回执只有经历编号时，用户要求换机位"""
        self.p.life_images.images.put("image_delivery", {
            "id": "legacy", "status": "已发送", "message_id": "old-delivery",
            "experience_id": self.e, "session_id": "chat-a", "at": self.now.isoformat(),
            "description": "窗边休息"})
        mode = self.p.life_images.prepare_request("chat-a", "new-angle", "换个机位", self.now, self.p.start_job)
        await asyncio.gather(*list(self.p.jobs), return_exceptions=True)
        return f"处理结果 {mode or '未接单'}，新生成 {len(self.prompts)} 次"

    async def test_no_anchor(self):
        """没有可关联的旧回执时只说再拍一张"""
        mode = self.p.life_images.prepare_request("chat-a", "no-anchor", "再拍一张", self.now, self.p.start_job)
        await asyncio.gather(*list(self.p.jobs), return_exceptions=True)
        return f"处理结果 {mode or '未接单'}，生成 {len(self.prompts)} 次"

    async def test_retake_with_resend_argument(self):
        """用户要求换角度，但工具参数误选重发"""
        await self.send("来一张窗边自拍")
        self.p.chat_context.messages["chat-a"] = "换个机位再拍一张"
        await self.p.show_life("send", self.e, framing="换个机位", mode="resend", stream_id="chat-a")
        await asyncio.gather(*list(self.p.jobs), return_exceptions=True)
        return f"第二次新生成 {len(self.prompts)-1} 次，投递 {self.ctx.send.image.await_count-1} 次"

    async def test_capacity(self):
        """只剩一张图容量，已有原图时要求重拍"""
        self.p.config.retention.image_count = 1
        await self.send("窗边自拍")
        first = self.files()
        await self.send("换个机位再拍一张")
        return f"尝试生成 {len(self.prompts)-1} 次；再次投递 {self.ctx.send.image.await_count-1} 次；首版保留：{yes(first.items() <= self.files().items())}"

    async def test_empty_receipt(self):
        """发送端返回成功、消息编号为空"""
        self.ctx.send.image.side_effect = None
        self.ctx.send.image.return_value = {"sent": True, "message_id": ""}
        await self.send("窗边自拍")
        return self.p.store.all("image_delivery")[-1]["status"]

    async def test_claim(self):
        """只查过候选，回复却声称已发图"""
        p = self.p
        text = "再拍一张"
        items = [{"item_type":"UserMessageItem","parts":[{"type":"text","text":f'<message msg_id="comparison">{text}</message>'}]}]
        await p.planner_context(session_id="chat-a", items=items, tool_definitions=[])
        await p.show_life("list", stream_id="chat-a")
        reply = await p.reply_context(session_id="chat-a", extra_prompt="")
        args = reply["modified_kwargs"].get("reply_tool_args", {})
        claim = "已经发给你了"
        output = await p.trim_sleep_signoff(claim, args)
        actual = output.get("modified_kwargs", {}).get("response", claim)
        return "纠正未送达话术" if actual != claim else "保留已发送话术"

    async def test_provider(self):
        """配置页可选 ToAPIs 图片协议"""
        schema = type(self.p.config.diary).model_json_schema()
        choices = schema["properties"]["image_reference_protocol"]["enum"]
        return "、".join(v for v in choices if "toapis" in v.lower()) or "没有 ToAPIs 选项"

    async def test_provider_task(self):
        """ToAPIs 本地参考图、轮询临时失败、下载鉴权"""
        protocol = await self.test_provider()
        if protocol == "没有 ToAPIs 选项":
            return "无此协议入口"
        cfg = self.p.config.diary
        cfg.image_reference_protocol = protocol
        cfg.image_base_url = "https://api.toapis.com/v1"
        cfg.image_model = "gpt-image-2.6-sunburst"
        images = self.p.life_images.images
        from PIL import Image
        Image.new("RGB", (4, 4)).save(images.reference_path, format="JPEG")
        calls = []
        reference_url = "https://files.example.org/ref.jpg"
        result_url = "https://files.example.org/result.png"

        def respond(opener, request, *args, **kwargs):
            url = request if isinstance(request, str) else request.full_url
            if url.endswith("/uploads/images"):
                calls.append("上传")
                return io.BytesIO(json.dumps({"data": {"url": reference_url}}).encode())
            if url.endswith("/images/generations"):
                payload = json.loads(request.data)
                if reference_url not in payload.get("reference_images", payload.get("image_urls", [])):
                    raise AssertionError("请求缺少已上传的参考图")
                calls.append("提交")
                return io.BytesIO(b'{"id":"tsk_probe","status":"pending"}')
            if url.endswith("/images/generations/tsk_probe"):
                calls.append("查询")
                if calls.count("查询") == 1:
                    raise HTTPError(url, 503, "temporary", {}, None)
                return io.BytesIO(json.dumps({"status":"completed","result":{"data":[{"url":result_url}]}}).encode())
            if url != result_url:
                raise AssertionError("需要适配观测工具的 HTTP 接口")
            credential = not isinstance(request, str) and bool(request.get_header("Authorization"))
            calls.append("带凭据下载" if credential else "无凭据下载")
            return io.BytesIO(b"offline-image")

        with patch.object(OpenerDirector, "open", respond), patch("time.sleep"):
            image, _ = provider_request(images, "测试", images.reference_path)
        return " → ".join(calls) + f"；返回原字节：{yes(image == b'offline-image')}"


def yes(value):
    return "是" if value else "否"


if __name__ == "__main__":
    for name in unittest.defaultTestLoader.getTestCaseNames(Probe):
        scenario = getattr(Probe, name)
        label = scenario.__doc__

        async def measure(self):
            observations[label] = {"value": await scenario(self)}

        case = Probe(name)
        setattr(case, name, measure.__get__(case))
        result = unittest.TestResult()
        case.run(result)
        if not result.wasSuccessful():
            trace = (result.errors + result.failures)[0][1]
            observations[label] = {"error": trace.strip().splitlines()[-1].split(":", 1)[0]}
    OUTPUT.write_text(json.dumps(observations, ensure_ascii=False, indent=2), encoding="utf-8")
