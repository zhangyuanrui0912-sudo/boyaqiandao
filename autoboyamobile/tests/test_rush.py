"""Opening-time automation with a fake clock and fake school client (no network)."""
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
import sys

import httpx
import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'app/src/main/python'))
import mobile_engine as engine
import mobile_rush as rush
import mobile_attendance
import autoboya.scheduler
from autoboya.bykc import parse_course
from autoboya.exceptions import CourseNotOpen, CourseFull, AlreadySelected, SelectionLimitReached, SessionExpired
from autoboya.models import AutomationDecision
from test_mobile import FakeBridge
from test_statistics import statistics, course_raw


class Clock:
    def __init__(self):
        self.current=datetime(2026,10,17,11,59)
        self.elapsed=1000.0
    def time(self): return self.current.timestamp()
    def monotonic(self): return self.elapsed
    def advance(self, seconds):
        self.current+=timedelta(seconds=seconds); self.elapsed+=seconds


@pytest.fixture
def live(tmp_path, monkeypatch):
    clock=Clock()
    class Dates(datetime):
        @classmethod
        def now(cls): return clock.current
    monkeypatch.setattr(engine,'time',clock)
    monkeypatch.setattr(engine,'datetime',Dates)
    monkeypatch.setattr(rush,'datetime',Dates)
    monkeypatch.setattr(mobile_attendance,'datetime',Dates)
    monkeypatch.setattr(autoboya.scheduler,'datetime',Dates)
    bridge=FakeBridge();bridge.values.update(login_ok=True,monitor_enabled=True)
    store=engine.AndroidStore(tmp_path)
    monkeypatch.setattr(engine,'_bridge',bridge);monkeypatch.setattr(engine,'_store',store)
    store.init();store.save_users([{'username':'25377121','enabled':True,'campus':'北京'}])
    runner=engine.MobileRunner(store);monkeypatch.setattr(engine,'_runner',runner)
    monkeypatch.setattr(engine,'_last_refresh',clock.monotonic())
    monkeypatch.setattr(engine,'_next_normal',clock.monotonic()+60)
    monkeypatch.setattr(engine,'_prepared',{})
    monkeypatch.setattr(engine,'_pulse_account','25377121')
    raw=course_raw(10,'德育')
    raw.update(courseSelectStartDate='2026-10-17 12:00:00',courseSelectEndDate='2026-10-17 12:10:00')
    raw['courseSignConfig'].update(signStartDate='2099-01-01 00:00:00',signOutStartDate='2099-01-01 00:00:00')
    pool=[parse_course(raw)]
    chosen=[];calls=[];behavior=[]
    stats=statistics([('德育',1,0)])
    term={'semesterStartDate':'2026-09-01 00:00:00','semesterEndDate':'2027-01-31 23:59:59'}
    class Client:
        def get_all_config(self):
            calls.append(('config',clock.time()));return {'data':{'semester':[term]}}
        def query_courses(self): calls.append(('courses',clock.time()));return pool
        def query_chosen_courses(self,*args): calls.append(('chosen',clock.time()));return chosen[:]
        def query_statistics(self): calls.append(('stats',clock.time()));return stats
        def select_course(self,id):
            calls.append(('select',id,clock.time()))
            if behavior:
                result=behavior.pop(0)
                if callable(result): return result(id)
                if isinstance(result,Exception): raise result
            chosen.append(next(c for c in pool if c.id==id));return {}
        def sign_course(self,*args): calls.append(('sign',clock.time()));return {}
    client=Client()
    monkeypatch.setattr(runner,'_with_reauth',lambda username,op:op(client))
    runner.cache.save_courses(pool);runner.cache.save_statistics('25377121',stats)
    store.save_json('cache/mobile_scopes.json',{'25377121':term['semesterStartDate']+'|'+term['semesterEndDate']})
    return SimpleNamespace(clock=clock,bridge=bridge,runner=runner,pool=pool,chosen=chosen,calls=calls,
                           behavior=behavior,stats=stats,client=client,mp=monkeypatch)


def posts(live): return [c for c in live.calls if c[0]=='select']


def test_prepares_once_then_submits_at_open_and_stops_after_success(live):
    result=engine.pulse()
    assert not posts(live)
    assert result['next_delay_ms']==60000
    requests=len(live.calls)
    live.clock.advance(59.9)
    result=engine.pulse()
    assert not posts(live) and len(live.calls)==requests
    assert 50<=result['next_delay_ms']<=101
    live.clock.advance(.1);engine.pulse()
    assert len(posts(live))==1
    assert posts(live)[0][2]==datetime(2026,10,17,12).timestamp()
    assert not any(c[0] in ('chosen','stats','config') for c in live.calls[requests:])
    live.clock.advance(1);engine.pulse()
    assert len(posts(live))==1


def test_not_open_retries_survive_old_three_failure_limit(live):
    live.runner.store.save_json('cache/action_journal.json',{'25377121:select_failed:10':{'attempts':99}})
    live.behavior[:]=[CourseNotOpen('未到选课时间')]*4
    engine.pulse();live.clock.advance(60);engine.pulse()
    live.clock.advance(.25);engine.pulse();assert len(posts(live))==1
    live.clock.advance(.75);engine.pulse()
    for _ in range(3): live.clock.advance(1);engine.pulse()
    assert len(posts(live))==5
    assert all(b[2]-a[2]>=1 for a,b in zip(posts(live),posts(live)[1:]))
    assert live.runner.gate('25377121').item(live.pool[0])['done']


def test_multiple_courses_share_one_request_per_second_and_stop_at_quota(live):
    raw=dict(live.pool[0].raw);raw['id']=11;live.pool.append(parse_course(raw))
    raw=dict(raw);raw['id']=12;live.pool.append(parse_course(raw))
    live.stats['statistical']['60|博雅课程']['55|德育']['assessmentCount']=2
    live.runner.cache.save_courses(live.pool)
    engine.pulse();live.clock.advance(60);engine.pulse()
    assert len(posts(live))==1
    live.clock.advance(.5);engine.pulse();assert len(posts(live))==1
    live.clock.advance(.5);engine.pulse();assert len(posts(live))==2
    live.clock.advance(1);engine.pulse();assert len(posts(live))==2


def test_full_course_backs_off_and_can_retry(live):
    live.behavior[:]=[CourseFull('容量已满')]
    engine.pulse();live.clock.advance(60);engine.pulse()
    live.clock.advance(9);engine.pulse();assert len(posts(live))==1
    live.clock.advance(1);engine.pulse();assert len(posts(live))==2


def test_rate_limit_waits_for_retry_after(live):
    response=httpx.Response(429,headers={'Retry-After':'17'},request=httpx.Request('POST','https://example.invalid'))
    live.behavior[:]=[httpx.HTTPStatusError('limited',request=response.request,response=response)]
    engine.pulse();live.clock.advance(60);engine.pulse()
    count=len(live.calls)
    live.clock.advance(16);engine.pulse();assert len(live.calls)==count
    live.clock.advance(1);engine.pulse();assert len(posts(live))==2


def test_timeout_reconciles_success_without_resubmitting(live):
    def accepted_but_timeout(id):
        live.chosen.append(live.pool[0]);raise httpx.ReadTimeout('fixture')
    live.behavior[:]=[accepted_but_timeout]
    engine.pulse();live.clock.advance(60);engine.pulse()
    live.clock.advance(2);engine.pulse()
    assert len(posts(live))==1
    assert live.runner.gate('25377121').item(live.pool[0])['done']
    assert [c.id for c in engine._chosen_courses()]==[10]


def test_restart_after_uncertain_post_requires_reconciliation(live):
    engine.pulse()
    gate=live.runner.gate('25377121');gate.begin(live.pool[0])
    live.chosen.append(live.pool[0])
    live.runner.gates.clear()
    live.clock.advance(60);engine.pulse()
    assert not posts(live)
    assert live.runner.gate('25377121').item(live.pool[0])['done']


def test_pause_and_ignore_cancel_prepared_enrollment(live):
    engine.pulse();live.clock.advance(60)
    live.bridge.values['auto_select']=False
    engine.pulse();assert not posts(live)
    live.bridge.values['auto_select']=True;live.bridge.ignore(10)
    live.clock.advance(1);engine.pulse();assert not posts(live)


def test_end_of_rush_returns_to_normal_cadence(live):
    live.behavior[:]=[CourseNotOpen('not open')]*10
    engine.pulse();live.clock.advance(60);engine.pulse()
    live.clock.advance(59);engine.pulse()
    live.clock.advance(1);result=engine.pulse()
    count=len(posts(live))
    # The normal round may create a one-second local cooldown callback;
    # that callback must not make another request before the next normal round.
    live.clock.advance(1);result=engine.pulse()
    assert len(posts(live))==count
    # Attendance can now run after the first POST; verify the normal deadline
    # directly rather than depending on its former before-POST ordering.
    assert result['next_delay_ms']==round((engine._next_normal-live.clock.monotonic())*1000)
    assert result['next_delay_ms']>=58000
    assert live.bridge.values['enrollment_mode'].startswith('普通监测')


def test_early_or_expired_course_has_no_rush_phase(live):
    c=live.pool[0]
    assert rush.rush_phase(c,datetime(2026,10,17,11,58,59)) is None
    assert rush.rush_phase(c,datetime(2026,10,17,11,59))=='prepare'
    assert rush.rush_phase(c,datetime(2026,10,17,12))=='rush'
    assert rush.rush_phase(c,datetime(2026,10,17,12,1)) is None


def test_semester_is_selected_by_date_not_response_order():
    old={'semesterStartDate':'2026-03-01 00:00:00','semesterEndDate':'2026-06-21 00:00:00'}
    current={'semesterStartDate':'2026-09-01 00:00:00','semesterEndDate':'2027-01-31 00:00:00'}
    assert rush.semester_window({'data':{'semester':[old,current]}},datetime(2026,10,17))==tuple(current.values())
    with pytest.raises(ValueError):rush.semester_window({'data':{'semester':[old]}},datetime(2026,10,17))


def test_school_completion_ignores_absence_but_app_deducts_it():
    from mobile_statistics import category_statistics
    raw=statistics([('德育',2,2)])
    raw['statistical']['60|博雅课程']['55|德育'].update(completeAssessmentCount=1,failAssessmentCount=0)
    views=[{'id':1,'category':'德育','outcome':'completed'}, {'id':2,'category':'德育','outcome':'failed'}]
    row=category_statistics(raw,views)['rows'][0]
    assert row['known'] and row['effective']==0 and row['remaining']==2
    assert row['completed']==1 and row['failed']==1


def test_deadline_does_not_invent_absence_from_unknown_school_summary(live):
    raw=dict(live.pool[0].raw)
    raw['courseStartDate']='2026-10-16 10:00:00'
    raw['courseSignConfig']=dict(raw['courseSignConfig'],signOutEndDate='2026-10-16 12:00:00')
    raw.update(signInfo={'someUnrecognizedField':'absence'},score=0,**{'pass':False})
    result=mobile_attendance.attendance(parse_course(raw),'25377121',{},now=live.clock.current)
    assert result['outcome']=='unknown' and result['credit'] is None


def test_reused_http_client_and_session_expiry_close_old_connection(live):
    runner=engine.MobileRunner(live.runner.store)
    closed=[];created=[]
    def make(name):return SimpleNamespace(name=name,client=SimpleNamespace(close=lambda:closed.append(name)))
    def ensure(*args):created.append('first');return make('first')
    live.mp.setattr(engine,'ensure_bykc_client',ensure)
    live.mp.setattr(engine,'force_login_bykc_client',lambda *args:make('renewed'))
    assert runner._with_reauth('25377121',lambda c:c.name)=='first'
    assert runner._with_reauth('25377121',lambda c:c.name)=='first'
    assert created==['first']
    def op(c):
        if c.name=='first':raise SessionExpired('expired')
        return c.name
    assert runner._with_reauth('25377121',op)=='renewed'
    assert closed==['first']

def test_current_pause_is_rechecked_after_authentication(live):
    engine.pulse();live.clock.advance(60)
    original=live.runner._with_reauth
    def interrupted(username,operation):
        live.bridge.values['auto_select']=False
        return original(username,operation)
    live.mp.setattr(live.runner,'_with_reauth',interrupted)
    engine.pulse()
    assert not posts(live)


def test_user_example_selects_exactly_two_replacements(live):
    from mobile_statistics import category_statistics
    old=[]
    for id,complete in [(1,True),(2,False)]:
        raw=course_raw(id,'德育')
        raw['checkin']=1 if complete else 4
        raw.update(courseStartDate='2026-10-16 10:00:00',courseEndDate='2026-10-16 12:00:00')
        raw['courseSignConfig'].update(signStartDate='2026-10-16 09:00:00',signEndDate='2026-10-16 10:00:00',
                                      signOutStartDate='2026-10-16 11:00:00',signOutEndDate='2026-10-16 12:00:00')
        if complete:raw['signInfo']={'signTime':'2026-10-16 09:30:00','signOutTime':'2026-10-16 11:30:00'}
        else:raw['signInfo']={'checkin':None}
        old.append(parse_course(raw))
    live.chosen[:]=old;live.runner.cache.save_selected('25377121',old)
    live.stats['statistical']['60|博雅课程']['55|德育'].update(assessmentCount=2,selectAssessmentCount=2,completeAssessmentCount=1,failAssessmentCount=0)
    live.runner.cache.save_statistics('25377121',live.stats)
    for id in (11,12):
        raw=dict(live.pool[0].raw);raw['id']=id;live.pool.append(parse_course(raw))
    live.runner.cache.save_courses(live.pool)
    row=engine.snapshot()['category_statistics']['rows'][0]
    assert (row['completed'],row['failed'],row['effective'],row['remaining'])==(1,1,0,2)
    engine.pulse();live.clock.advance(60);engine.pulse()
    live.clock.advance(1);engine.pulse()
    live.clock.advance(1);engine.pulse()
    assert len(posts(live))==2
    row=engine.snapshot()['category_statistics']['rows'][0]
    assert row['effective']==0 and row['pending']==2 and row['remaining']==0


def test_still_performs_attendance_when_enrollment_is_paused(live):
    raw=course_raw(3,'德育')
    raw['courseSignConfig'].update(signStartDate='2026-10-17 11:00:00',signEndDate='2026-10-17 13:00:00',
                                  signOutStartDate='2099-01-01 00:00:00')
    live.chosen.append(parse_course(raw));live.runner.cache.save_selected('25377121',live.chosen)
    live.bridge.values['auto_select']=False
    live.mp.setattr(engine,'_next_normal',0)
    engine.pulse()
    assert any(c[0]=='sign' for c in live.calls) and not posts(live)


def test_school_explicit_failed_timestamp_is_not_success(live):
    raw=dict(live.pool[0].raw)
    raw['courseStartDate']='2026-10-16 10:00:00'
    raw['courseSignConfig']=dict(raw['courseSignConfig'],signStartDate='2026-10-16 09:00:00',signEndDate='2026-10-16 10:00:00',
                                signOutStartDate='2026-10-16 11:00:00',signOutEndDate='2026-10-16 12:00:00')
    raw['signInfo']={'signTime':'2026-10-16 09:30:00','signOutTime':'2026-10-16 11:30:00','success':False}
    result=mobile_attendance.attendance(parse_course(raw),'25377121',{},now=live.clock.current)
    assert not result['sign'] and not result['signout'] and result['credit'] is None


def test_missing_course_diagnostic_is_specific():
    from mobile_statistics import category_statistics
    raw=statistics([('德育',2,2)])
    row=category_statistics(raw,[{'id':1,'category':'德育','outcome':'completed'}])['rows'][0]
    assert not row['known'] and '缺少 1 门已选课程记录' in row['status']


def test_date_retry_after_and_permanent_error_rules():
    from autoboya.exceptions import BoyaApiError
    stamp=datetime(2026,10,17,12).timestamp()
    from email.utils import formatdate
    assert rush.retry_after(formatdate(stamp+20,usegmt=True),stamp)==20
    assert rush.retry_policy(SelectionLimitReached('上限'),stamp)[1]
    assert rush.retry_policy(BoyaApiError(400,'不允许报名'),stamp)[1]
    assert rush.retry_policy(BoyaApiError(429,'频繁'),stamp)[3]
