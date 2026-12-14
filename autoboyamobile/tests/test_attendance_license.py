"""Regression tests for course settlement and hourly account-edit permission."""
from datetime import datetime, timedelta
from pathlib import Path
import importlib.util
import json
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app/src/main/python'))
from autoboya.bykc import parse_course
from autoboya.scheduler import journal_key
from mobile_attendance import attendance, course_key
from mobile_statistics import category_statistics, enrollment_exclusion
from mobile_license import current_code, verify_code
import mobile_engine as engine
from test_mobile import FakeBridge
from test_statistics import statistics, mobile, course_raw


def course():
    raw=course_raw(7, '美育')
    raw.update(courseStartDate='2026-10-16 23:00:00', courseEndDate='2026-10-16 23:40:00')
    raw['courseSignConfig'].update(signStartDate='2026-10-16 22:50:00', signEndDate='2026-10-16 23:20:00',
                                  signOutStartDate='2026-10-16 23:40:00', signOutEndDate='2026-10-17 00:10:00')
    return parse_course(raw)


def log(sign=True, out=True, user='25377121'):
    return {journal_key(user, 'sign', 7, datetime(2026,10,16,23)): 'signed' if sign else '',
            journal_key(user, 'signout', 7, datetime(2026,10,17,0)): 'signed' if out else ''}


@pytest.mark.parametrize('signed,out', [(True,True),(True,False),(False,True),(False,False)])
def test_local_actions_do_not_determine_school_attendance(signed,out):
    result=attendance(course(),'25377121',log(signed,out),now=datetime(2026,10,18))
    assert result['outcome']=='unknown' and result['credit'] is None
    assert (result['sign'],result['signout']) == (signed,out)


def test_course_end_does_not_replace_signout_end():
    c=course()
    assert attendance(c,'25377121',{},now=datetime(2026,10,16,23,50))['outcome']=='pending'
    assert attendance(c,'25377121',{},now=datetime(2026,10,17,0,10))['outcome']=='pending'
    assert attendance(c,'25377121',{},now=datetime(2026,10,17,0,10,1))['outcome']=='unknown'


def test_missing_deadline_never_guesses_failure():
    c=course(); c.sign_config.pop('signOutEndDate')
    assert attendance(c,'25377121',{},now=datetime(2026,10,18))['outcome']=='unknown'


def test_successes_survive_cross_day_restart_and_are_account_scoped(mobile):
    bridge,runner,_,_=mobile
    passed=course();passed.raw['checkin']=1
    runner.cache.save_selected('25377121',[passed])
    runner.cache.save_statistics('25377121',statistics([('美育',1,1)]))
    runner.store.save_json('cache/action_journal.json',log())
    first=engine.snapshot()
    assert first['selected'][0]['outcome']=='completed'
    runner.store.save_json('cache/action_journal.json',{})
    for _ in range(3):
        row=engine.snapshot()['category_statistics']['rows'][0]
        assert (row['completed'], row['failed'], row['effective'])==(1,0,1)
    bridge.values['username']='25377122'
    assert not engine._attendance_views([course()])[course_key(course())]['sign']


def test_old_or_other_account_journal_does_not_count():
    assert not attendance(course(),'25377122',log(),now=datetime(2026,10,18))['sign']
    old={key.replace('2026-10','2025-10'):value for key,value in log().items()}
    assert not attendance(course(),'25377121',old,now=datetime(2026,10,18))['sign']


def test_school_explicit_pair_and_partial_pair():
    c=course(); c.raw['signInfo']={'signTime':'2026-10-16 23:00:00','signOutTime':'2026-10-17 00:00:00'}
    result=attendance(c,'25377121',{},now=datetime(2026,10,18))
    assert result['sign'] and result['signout'] and result['outcome']=='unknown'
    c.raw['signInfo'].pop('signOutTime')
    result=attendance(c,'25377121',{},now=datetime(2026,10,18))
    assert result['sign'] and not result['signout'] and result['outcome']=='unknown'
    c.raw['signInfo']={'undocumented': 'value'}
    assert attendance(c,'25377121',{},now=datetime(2026,10,18))['outcome']=='unknown'


def views(*states):
    return [dict(id=i, category='美育', outcome=s) for i,s in enumerate(states)]


def test_failure_removes_reservation_and_deducts_once():
    raw=statistics([('美育',4,3)],valid=123)
    before=category_statistics(raw,views('completed','completed','pending'))['rows'][0]
    after=category_statistics(raw,views('completed','completed','failed'))['rows'][0]
    assert (before['effective'], before['remaining'])==(2,1)
    assert (after['effective'], after['remaining'])==(1,3)
    assert not after['met']
    assert category_statistics(raw,views('completed','completed','failed'))['rows'][0]==after


def test_negative_balance_and_duplicate_course_do_not_overwrite_penalty():
    raw=statistics([('美育',1,1)])
    data=views('failed')
    row=category_statistics(raw,data+data)['rows'][0]
    assert (row['failed'],row['effective'],row['remaining'])==(1,-1,2)
    assert enrollment_exclusion('美育',category_statistics(raw,data)) is None


def test_missing_course_blocks_but_school_completion_does_not_override_local_credit():
    raw=statistics([('美育',2,3)])
    assert not category_statistics(raw,views('pending'))['rows'][0]['known']
    raw=statistics([('美育',2,1)])
    next(iter(raw['statistical'].values()))['55|美育']['completeAssessmentCount']=1
    assert category_statistics(raw,views('failed'))['rows'][0]['known']
    assert category_statistics(raw,views('failed'))['rows'][0]['effective']==-1


def test_live_failure_triggers_two_replacement_courses(mobile):
    _,runner,calls,_=mobile
    absent=course();absent.raw['checkin']=4
    runner.cache.save_selected('25377121',[absent])
    runner.cache.save_statistics('25377121',statistics([('美育',1,1)]))
    runner.cache.save_courses([course_raw(10,'美育'),course_raw(11,'美育'),course_raw(12,'美育')])
    # Freeze the settlement clock beyond the sign-out cutoff.
    import mobile_attendance
    class Clock(datetime):
        @classmethod
        def now(cls): return cls(2026,10,18)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(mobile_attendance,'datetime',Clock)
        result=engine.tick()
    assert [id for action,id in calls if action=='select']==[10,11]
    assert result['category_statistics']['rows'][0]['effective']==-1


def test_persistent_reservation_survives_a_second_round_of_stale_school_data(mobile):
    _,runner,calls,mp=mobile
    from autoboya.models import ActionResult
    runner.cache.save_statistics('25377121',statistics([('美育',1,0)]))
    runner.cache.save_courses([course_raw(10,'美育'),course_raw(11,'美育')])
    def delayed(user,id):
        calls.append(('select',id))
        return ActionResult(user.username,'select',id,True,'accepted')
    mp.setattr(runner,'_select_for_user',delayed)
    engine.tick(); engine.tick()
    assert calls==[('select',10)]


def test_hourly_code_boundary_and_format():
    start=1792195200 // 3600 * 3600
    assert current_code(start)==current_code(start+3599.999)
    assert current_code(start)!=current_code(start+3600)
    assert verify_code(current_code(start),start+3599)
    assert not verify_code(current_code(start),start+3600)
    assert len(current_code(start))==8 and current_code(start).isascii() and current_code(start).isalnum()
    assert not verify_code('rayn8888',start)
    assert not verify_code('你好世界你好世界',start)
    assert not verify_code(current_code(start).swapcase(),start)


def test_admin_and_mobile_compute_identical_codes():
    import subprocess
    path=Path(__file__).resolve().parents[2]/'许可码工具/许可码窗口.ps1'
    for stamp in [0,3600,1792195200,2200000000,1792198799,1792198800]:
        result=subprocess.run(['powershell','-NoProfile','-ExecutionPolicy','Bypass',
                               '-File',str(path),'-PrintCode','-UnixTime',str(stamp)],
                              capture_output=True,text=True,check=True)
        assert result.stdout.strip()==current_code(stamp)


def test_code_only_required_for_changed_student_number(monkeypatch):
    bridge=FakeBridge();monkeypatch.setattr(engine,'_bridge',bridge)
    engine.check_license('25377121','')
    bridge.values['licensed_25377122']=True
    with pytest.raises(engine.LicenseRequired): engine.check_license('25377122','')
    engine.check_license('25377122',current_code())
    bridge.values.pop('username')
    assert engine._account()=='00000000'
    with pytest.raises(engine.LicenseRequired): engine.check_license('25377121','')

def test_disappearing_school_row_retains_history_but_requires_recheck(mobile):
    _,runner,_,_=mobile
    old=course()
    old.raw['checkin']=4
    old.course_start='2000-01-01 12:00:00'
    old.raw['courseStartDate']=old.course_start
    old.sign_config['signOutEndDate']='2000-01-01 13:00:00'
    runner.cache.save_selected('25377121',[old])
    runner.cache.save_statistics('25377121',statistics([('美育',1,1)]))
    assert engine.snapshot()['category_statistics']['rows'][0]['effective']==-1
    runner.cache.save_selected('25377121',[])
    runner.cache.save_statistics('25377121',statistics([('美育',1,0)]))
    for _ in range(2):
        view=engine.snapshot()
        assert len(view['selected'])==1 and view['selected'][0]['school_record_missing']
        assert not view['category_statistics']['rows'][0]['known']
    runner.store.save_json('cache/mobile_scopes.json',{'25377121':'new-semester'})
    assert engine.snapshot()['category_statistics']['rows'][0]['effective']==0


def test_accepted_attendance_is_not_lost_when_followup_read_fails(mobile):
    _,runner,_,mp=mobile
    from types import SimpleNamespace
    real=engine.MobileRunner(runner.store)
    mp.setattr(real,'_with_reauth',lambda username,op:op(SimpleNamespace(sign_course=lambda *args:{})))
    def fail(username): raise OSError('fixture refresh failure')
    mp.setattr(real,'_refresh_user_cache',fail)
    assert real._sign_for_user('25377121',course(),'sign').ok
    assert real._sign_for_user('25377121',course(),'signout').ok
    result=engine._attendance_views([course()])[course_key(course())]
    assert result['sign'] and result['signout'] and result['outcome']=='unknown'


def test_rejected_attendance_does_not_count(mobile):
    _,runner,_,mp=mobile
    real=engine.MobileRunner(runner.store)
    def fail(*args): raise OSError('fixture rejected')
    mp.setattr(real,'_with_reauth',fail)
    assert not real._sign_for_user('25377121',course(),'sign').ok
    assert not engine._attendance_views([course()])[course_key(course())]['sign']


def test_successful_registration_keeps_reservation_after_refresh_failure(mobile):
    _,runner,_,mp=mobile
    from types import SimpleNamespace
    from autoboya.models import UserRecord
    real=engine.MobileRunner(runner.store)
    real.cache.save_courses([course_raw(50,'美育')])
    mp.setattr(real,'_with_reauth',lambda username,op:op(SimpleNamespace(select_course=lambda *args:{})))
    def fail(username): raise OSError('fixture refresh failure')
    mp.setattr(real,'_refresh_user_cache',fail)
    assert real._select_for_user(UserRecord('25377121'),50).ok
    assert [c.id for c in engine._chosen_courses()]==[50]
