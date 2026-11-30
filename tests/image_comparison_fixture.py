"""官方与 fork 的行为对照共用的离线聊天环境。"""
import asyncio
import hashlib
import importlib.util
import io
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

ROOT = Path(os.environ.get("MAIWEAVE_TEST_ROOT", Path(__file__).resolve().parents[1]))

def guard(event, args):
    if event == 'socket.connect' and sys._getframe(1).f_code.co_name == '_fallback_socketpair' and args[1][0] in ('127.0.0.1', '::1'):
        return  # Windows asyncio 自唤醒管道，不是到服务的连接。
    if event in {'socket.connect', 'socket.getaddrinfo', 'subprocess.Popen', 'os.system'}:
        raise AssertionError('离线测试禁止出网或启动外部程序: ' + event)

if __name__ == '__main__':
    sys.addaudithook(guard)

spec = importlib.util.spec_from_file_location('maiweave', ROOT / '__init__.py', submodule_search_locations=[str(ROOT)])
m = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = m
spec.loader.exec_module(m)
from PIL import Image
from maiweave.config import MaiWeaveConfig
from maiweave.core.models import ExperienceInput
from maiweave.plugin import create_plugin


class OfflineImageFixture(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name); cwd = os.getcwd(); os.chdir(self.root); self.addCleanup(os.chdir, cwd)
        cfg = MaiWeaveConfig(); cfg.life.autonomous = False; cfg.world.weather_enabled = False; cfg.memory.enabled = False
        cfg.diary.image_service_enabled = cfg.diary.chat_images_enabled = True
        cfg.diary.image_base_url = 'https://offline.invalid'; cfg.diary.image_api_key = 'offline-dummy'; cfg.diary.image_model = 'fake-image'; cfg.diary.image_retry_count = 0
        p = self.p = create_plugin(); p.set_plugin_config(cfg.model_dump())
        self.ctx = NS(paths=NS(data_dir=self.root), logger=logging.getLogger('offline'), chat=NS(get_all_streams=AsyncMock(return_value=[{'stream_id':'chat-a','platform':'qq','user_id':'alice','group_id':'','is_group_session':False},{'stream_id':'chat-b','platform':'qq','user_id':'bob','group_id':'','is_group_session':False}])), config=NS(get=AsyncMock(return_value={})), db=NS(get=AsyncMock(return_value=None)), llm=NS(get_available_models=AsyncMock(return_value=['utils','replyer','planner']),generate=AsyncMock(return_value={'success':True,'response':json.dumps({'content':'测试','image_prompt':'在卧室休息','character_visible':True,'selfie':True})})), send=NS(image=AsyncMock(), text=AsyncMock(return_value={'sent':True,'message_id':'receipt-text'})))
        self.ctx.send.image.side_effect=lambda *a,**kw: {'sent':True,'message_id':'mock-qq-'+str(self.ctx.send.image.await_count)}
        p._set_context(self.ctx); self.prompts=[]
        async def idle(): await asyncio.Event().wait()
        with patch.object(p,'run_life',idle): await p.on_load()
        self.addAsyncCleanup(p.on_unload)
        def fake_request(owner,prompt,*args):
            self.prompts.append(prompt); buf=io.BytesIO(); Image.new('RGB',(4,4),(len(self.prompts)*30,50,50)).save(buf,format='PNG');return buf.getvalue(),{}
        q=patch.object(type(p.life_images.images),'request',fake_request); q.start();self.addCleanup(q.stop)
        self.now=p.now(); self.e=p.engine.record_experience(ExperienceInput(summary='卧室窗边休息',source='simulated',occurred_at=self.now.isoformat(),evidence='坐下休息',details={'地点':'卧室'}),'chat-a',self.now)['id']

    def files(self):
        return {p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in self.root.rglob('*.png')}
