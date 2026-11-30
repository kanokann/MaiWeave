"""千代子用户发图回归。仅在离线副本执行：python -I -B tests/offline_chiyoko_images.py。"""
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


class OfflineImages(unittest.IsolatedAsyncioTestCase):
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

    async def test_01_fresh_then_explicit_resend(self):
        images=self.p.life_images
        a=await images.requested(self.e,'chat-a',self.now,framing='窗边手持自拍',mode='fresh');self.assertEqual(a['status'],'已发送')
        first=self.files();self.assertEqual(len(first),1)
        b=await images.requested(self.e,'chat-a',self.p.now(),framing='坐床上，把手机架在桌子上来张自拍我看看',mode='fresh');self.assertEqual(b['status'],'已发送');self.assertNotEqual(a['message_id'],b['message_id'])
        self.assertEqual(len(self.prompts),2); self.assertIn('架在桌',self.prompts[-1]);self.assertNotIn('持机侧肩膀靠近镜头',self.prompts[-1]); after=self.files();self.assertEqual(len(after),2);self.assertTrue(first.items() <= after.items());latest=self.ctx.send.image.await_args.args[0]
        self.p.config.diary.image_service_enabled=False
        r=await images.requested(self.e,'chat-a',self.p.now(),mode='resend');self.assertEqual(r['status'],'已发送');self.assertEqual(self.ctx.send.image.await_args.args[0],latest); self.assertEqual(self.files(),after);self.assertEqual(len(self.prompts),2)

    async def test_02_no_cross_chat_resend(self):
        await self.p.life_images.requested(self.e,'chat-a',self.now,framing='自拍',mode='fresh'); n=self.ctx.send.image.await_count
        with self.assertRaises((ValueError,KeyError,RuntimeError)):await self.p.life_images.requested(self.e,'chat-b',self.now,mode='resend')
        self.assertEqual(self.ctx.send.image.await_count,n);self.assertEqual(len(self.prompts),1)

    async def test_03_failed_fresh_does_not_send_old_file(self):
        await self.p.life_images.requested(self.e,'chat-a',self.now,framing='窗边自拍',mode='fresh');before=self.files();n=self.ctx.send.image.await_count
        with patch.object(type(self.p.life_images.images),'request',side_effect=RuntimeError('离线模拟生成失败')):
            with self.assertRaises(RuntimeError):await self.p.life_images.requested(self.e,'chat-a',self.p.now(),framing='换个机位',mode='fresh')
        self.assertEqual(before,self.files());self.assertEqual(self.ctx.send.image.await_count,n)

    async def test_04_list_does_not_send_or_generate(self):
        r=await self.p.show_life('list',framing='再拍一张',stream_id='chat-a'); self.assertFalse(self.prompts);self.ctx.send.image.assert_not_awaited();self.assertNotEqual(r.get('status'),'已发送')

    async def test_06_tool_uses_actual_user_intent_only(self):
        p=self.p; p.chat_context.messages['chat-a']='想看一张窗边自拍'
        one=await p.show_life('send',self.e,framing='窗边自拍',stream_id='chat-a');self.assertEqual(one['status'],'已发送',one)
        p.chat_context.messages['chat-a']='坐床上，把手机架在桌子上来张自拍我看看'
        two=await p.show_life('send',self.e,framing='手机架在桌面',mode='resend',stream_id='chat-a');self.assertEqual(two['status'],'已发送',two);self.assertEqual(len(self.prompts),2);self.assertTrue(two.get('message_id'));latest=self.ctx.send.image.await_args.args[0]
        p.chat_context.messages['chat-a']='把刚才那张再发我';three=await p.show_life('send',self.e,stream_id='chat-a');self.assertEqual(three['status'],'已发送',three);self.assertEqual(len(self.prompts),2); self.assertEqual(latest,self.ctx.send.image.await_args.args[0]);self.assertEqual(self.ctx.send.image.await_count,3)

    async def test_07_no_send_success_without_receipt(self):
        p=self.p;p.chat_context.messages['chat-a']='再拍一张';self.ctx.send.image.side_effect=None;self.ctx.send.image.return_value={'sent':False,'error':'离线模拟投递失败'}
        result=await p.show_life('send',self.e,stream_id='chat-a');self.assertNotEqual(result['status'],'已发送');self.assertEqual(len(self.prompts),1);self.assertFalse(any(r['status']=='已发送' for r in p.store.all('image_delivery')))

    async def test_08_proactive_still_reuses_existing_image(self):
        p=self.p; await p.life_images.send(self.e,'chat-a',self.now); await p.life_images.send(self.e,'chat-a',self.now);self.assertEqual(len(self.prompts),1);self.assertEqual(self.ctx.send.image.await_count,2)

    async def test_09_files_missing_resend_never_silently_generates(self):
        p=self.p;await p.life_images.requested(self.e,'chat-a',self.now,mode='fresh'); file=next(self.root.rglob('*.png')).resolve();self.assertTrue(file.is_relative_to(self.root.resolve()));file.unlink();n=self.ctx.send.image.await_count
        with self.assertRaises((ValueError,RuntimeError)):await p.life_images.requested(self.e,'chat-a',self.now,mode='resend')
        self.assertEqual(len(self.prompts),1);self.assertEqual(self.ctx.send.image.await_count,n)

    async def test_10_old_receipt_can_anchor_new_photo_not_fake_resend(self):
        p=self.p; images=p.life_images; p.life_images.images.put('image_delivery',{'id':'legacy','status':'已发送','message_id':'legacy-delivery','experience_id':self.e,'session_id':'chat-a','at':self.now.isoformat(),'description':'窗边休息'})
        msg='换个机位'; mode=images.prepare_request('chat-a','new-angle',msg,self.now,p.start_job);self.assertEqual(mode,'发送');await asyncio.gather(*list(p.jobs));self.assertEqual(len(self.prompts),1);self.assertIn(msg,self.prompts[0]);self.assertEqual(self.ctx.send.image.await_count,1)
        images.prepare_request('chat-a','new-angle',msg,self.now,p.start_job);await asyncio.gather(*list(p.jobs));self.assertEqual(self.ctx.send.image.await_count,1)

    async def test_11_no_candidate_is_not_a_generation_error(self):
        p=self.p; text='再拍一张';self.assertIn(p.life_images.prepare_request('chat-a','missing',text,self.now,p.start_job),('查询','澄清'));self.assertFalse(self.prompts);self.ctx.send.image.assert_not_awaited();self.assertFalse(any(r.get('status')=='失败' for r in p.store.all('job')))

    async def test_12_reply_never_claims_list_only_is_failure(self):
        p=self.p;text='再拍一张';p.chat_context.messages['chat-a']=text;p.chat_context.image_turn_ids['chat-a']='turn-query';await p.show_life('list',stream_id='chat-a');r=await p.reply_context(session_id='chat-a',extra_prompt='');kwargs=r['modified_kwargs'];self.assertIn('仅查询',kwargs['extra_prompt']);args=kwargs['reply_tool_args'];
        for claim in ('生图那边一时没出合适的','这次没画好','正在画','已经发给你了'):
            out=await p.trim_sleep_signoff(claim,args);self.assertNotEqual(out.get('modified_kwargs',{}).get('response',claim),claim)
        benign='坐在床沿拍还是站着拍？';out=await p.trim_sleep_signoff(benign,args);self.assertEqual(out.get('modified_kwargs',{}).get('response',benign),benign);self.assertFalse(self.prompts)

    async def test_13_sent_without_id_is_unknown(self):
        self.ctx.send.image.side_effect=None;self.ctx.send.image.return_value={'sent':True,'message_id':''}; p=self.p
        result=await p.life_images.requested(self.e,'chat-a',self.now,mode='fresh');self.assertEqual(result['status'],'待核对');self.assertFalse(any(r.get('status')=='已发送' for r in p.store.all('image_delivery')));self.ctx.send.text.assert_not_awaited()

    def test_05_explicit_original_is_not_a_retake(self):
        from maiweave.integrations.life_images import explicit_resend
        for s in ('重发刚才那张','把刚才那张再发我','把原图再发我'):self.assertTrue(explicit_resend(s),s)
        for s in ('再拍一张','换个姿势','不要重发，换个机位拍','坐床上，把手机架在桌子上来张自拍我看看'):self.assertFalse(explicit_resend(s),s)

if __name__=='__main__':unittest.main(verbosity=2)
