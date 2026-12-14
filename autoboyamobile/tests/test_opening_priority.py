"""Timing/order tests with simulated latency, never real enrollment."""
import json
import httpx
from types import SimpleNamespace
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app/src/main/python'))
import mobile_engine as engine
from autoboya.models import AutomationDecision
from test_rush import live, posts
from mobile_rush import opening


def test_sub_50ms_remaining_wait_is_not_rounded_up_to_50ms(live):
    engine.pulse();live.clock.advance(59.995)
    result=engine.pulse()
    assert 1<=result['next_delay_ms']<=6
    assert not posts(live)
    live.clock.advance(.005);engine.pulse()
    assert len(posts(live))==1 and posts(live)[0][2]==opening(live.pool[0]).timestamp()


def test_due_attendance_cannot_block_first_opening_request(live):
    engine.pulse()
    original=live.runner.execute_decisions
    def execute(decisions):
        if any(d.action=='sign' for d in decisions):
            live.calls.append(('slow-attendance',live.clock.time()));live.clock.advance(15)
            return []
        return original(decisions)
    live.mp.setattr(live.runner,'scan_once',lambda:[AutomationDecision('sign',7,'25377121')])
    live.mp.setattr(live.runner,'execute_decisions',execute)
    live.clock.advance(60);engine.pulse()
    assert posts(live)[0][2]==live.clock.time()
    assert not any(c[0]=='slow-attendance' for c in live.calls)
    live.clock.advance(1);engine.pulse()
    assert any(c[0]=='slow-attendance' for c in live.calls)


def test_due_normal_work_does_not_cause_one_ms_spin_before_open(live):
    engine.pulse();live.clock.advance(59)
    live.mp.setattr(engine,'_next_normal',live.clock.monotonic()-1)
    result=engine.pulse()
    assert result['next_delay_ms']==1000
    assert not posts(live)


def test_manual_refresh_is_deferred_during_prepared_window(live):
    engine.pulse();live.clock.advance(20)
    before=len(live.calls)
    result=json.loads(engine.dispatch('refresh'))
    assert not result['ok'] and '优先抢课' in result['message']
    assert len(live.calls)==before
    live.bridge.values['auto_select']=False
    assert json.loads(engine.dispatch('refresh'))['ok']


def test_request_timing_records_http_dispatch_and_response_latency(live):
    live.clock.advance(60)
    def response(request):
        live.clock.advance(.237)
        return httpx.Response(200,json={})
    transport=httpx.Client(transport=httpx.MockTransport(response))
    def select(id):
        live.clock.advance(.013)  # request preparation, measured by actual hook
        return transport.post('https://offline.invalid/choseCourse').json()
    client=SimpleNamespace(client=transport,select_course=select)
    live.runner._timed_select(client,live.pool[0])
    sample=live.runner.store.load_json('cache/mobile_request_timing.json',{})['25377121'][-1]
    assert sample['basis']=='HTTP发送前' and sample['offset_ms']==13
    assert sample['elapsed_ms']==250 and sample['result']=='接口成功'
    assert not transport.event_hooks['request']
    transport.close()


def test_ended_course_cannot_auto_enroll_even_if_registration_window_is_open(live):
    c=live.pool[0]
    c.course_end='2026-10-16 12:00:00';c.raw['courseEndDate']=c.course_end
    live.runner.cache.save_courses(live.pool)
    assert not engine._rush_candidates()
    live.clock.advance(60);engine.tick()
    assert not posts(live)
