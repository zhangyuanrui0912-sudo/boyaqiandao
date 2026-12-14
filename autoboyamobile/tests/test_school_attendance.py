"""Verified checkin mapping and delayed teacher edits; no school requests."""
from datetime import datetime
import json
import pytest
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app/src/main/python'))

import mobile_engine as engine
from mobile_attendance import attendance, school_attendance, course_key
from autoboya.bykc import parse_chosen_course, parse_course
from test_attendance_license import course, log
from test_rush import live


@pytest.mark.parametrize('value,expected', [(1,'completed'),('1','completed'),(4,'failed'),('4','failed')])
def test_school_attendance_overrides_local_logs_and_assessment(value,expected):
    c=course();c.raw.update(checkin=value,score=100,**{'pass':1})
    result=attendance(c,'25377121',log(),saved={'sign':True,'signout':True},now=datetime(2026,10,20))
    assert result['outcome']==expected
    assert result['credit']==(1 if expected=='completed' else -1)
    assert result['sign'] and result['signout']


@pytest.mark.parametrize('value', [None,0,True,False,99,'bad',{},[],2,3,5,6,7,8,9,10,11])
def test_every_returned_nonpass_status_counts_as_absence_after_deadline(value):
    c=course();c.raw.update(checkin=value,score=100,**{'pass':1})
    result=attendance(c,'25377121',log(),now=datetime(2026,10,20))
    assert result['outcome']=='failed' and result['credit']==-1


def test_nested_chosen_course_uses_personal_checkin_not_course_or_pass():
    raw=dict(course().raw,checkin=1)
    chosen=parse_chosen_course({'id':321,'courseInfo':raw,'checkin':4,'pass':1})
    assert chosen.id==7 and chosen.raw['chosenCourseId']==321
    assert attendance(chosen,'25377121',log())['outcome']=='failed'
    chosen=parse_chosen_course({'courseInfo':raw,'checkin':None})
    assert attendance(chosen,'25377121',log(),now=datetime(2026,10,20))['outcome']=='failed'


def test_school_pass_does_not_require_missing_local_logs_or_deadline():
    c=course();c.raw['checkin']=1;c.sign_config.clear()
    result=attendance(c,'25377121',{})
    assert result['outcome']=='completed' and not result['sign']


@pytest.mark.parametrize('nonpass', [4,2,3,5,None,99])
def test_teacher_edit_days_later_recomputes_once_and_can_be_reversed(live,nonpass):
    old=course();old.raw['checkin']=1;old.category='德育';old.raw['courseNewKind2']={'kindName':'德育'}
    live.chosen[:]=[old]
    live.stats['statistical']['60|博雅课程']['55|德育'].update(assessmentCount=1,selectAssessmentCount=1)
    live.runner._refresh_user_cache('25377121')
    assert engine.snapshot()['category_statistics']['rows'][0]['effective']==1
    live.runner.store.save_json('cache/mobile_attendance.json',{'25377121':{
        course_key(old):{'sign':True,'signout':True,'last_confirmed_checkin':1}}})
    live.bridge.values['auto_select']=False
    live.clock.advance(3*86400)
    live.mp.setattr(engine,'_last_refresh',live.clock.monotonic())
    old.raw['checkin']=nonpass
    engine.tick()
    for _ in range(3):
        row=engine.snapshot()['category_statistics']['rows'][0]
        assert (row['completed'],row['failed'],row['effective'],row['remaining'])==(0,1,-1,2)
    assert len([n for n in live.bridge.notices if n[1]=='学校考勤已修改'])==1
    # Simulated process restart keeps the last confirmed state and can detect
    # a correction in the opposite direction without repeatedly adding credit.
    restarted=engine.MobileRunner(live.runner.store)
    live.mp.setattr(restarted,'_with_reauth',lambda user,op:op(live.client))
    live.mp.setattr(engine,'_runner',restarted)
    old.raw['checkin']=1
    engine.tick()
    row=engine.snapshot()['category_statistics']['rows'][0]
    assert row['effective']==1 and row['remaining']==0
    assert len([n for n in live.bridge.notices if n[1]=='学校考勤已修改'])==2
    changes=restarted.store.load_json('cache/mobile_attendance_changes.json',{})['25377121']
    assert [(c['before'],c['after']) for c in changes]==[(1,4),(4,1)]


def test_recheck_runs_every_five_minutes_even_after_quota_is_met(live):
    live.pool[0].raw['courseSelectStartDate']='2030-01-01 00:00:00'
    live.runner.cache.save_courses([parse_course(live.pool[0].raw)])
    old=course();old.raw.update(checkin=1,courseNewKind2={'kindName':'德育'});old.category='德育'
    live.chosen[:]=[old]
    live.stats['statistical']['60|博雅课程']['55|德育'].update(assessmentCount=1,selectAssessmentCount=1)
    live.runner._refresh_user_cache('25377121');engine.snapshot()
    before=sum(c[0]=='chosen' for c in live.calls)
    live.clock.advance(299);engine.tick()
    assert sum(c[0]=='chosen' for c in live.calls)==before
    old.raw['checkin']=4
    live.clock.advance(1);engine.tick()
    assert sum(c[0]=='chosen' for c in live.calls)==before+1
    assert engine.snapshot()['category_statistics']['rows'][0]['effective']==-1


def test_failed_recheck_preserves_last_result_but_blocks_enrollment(live):
    old=course();old.raw['checkin']=1
    live.chosen[:]=[old];live.runner._refresh_user_cache('25377121')
    before=engine.snapshot()['selected'][0]
    live.bridge.values['auto_select']=False
    live.clock.advance(300)
    def fail(*args):raise OSError('offline simulated outage')
    live.mp.setattr(live.client,'query_chosen_courses',fail)
    result=engine.tick()
    assert result['selected'][0]['school_checkin']==1
    assert result['selected'][0]['school_checked_at']==before['school_checked_at']
    assert all(not r['known'] for r in result['category_statistics']['rows'])
    assert live.bridge.values['statistics_error']


def test_ended_course_disappears_only_from_catalog(live):
    c=course();c.raw['checkin']=1
    live.runner.cache.save_courses([c]);live.runner.cache.save_selected('25377121',[c])
    result=engine.snapshot()
    assert result['courses']==[] and len(result['selected'])==1
    assert len(live.runner.cache.parsed_courses())==1


def test_disappeared_school_row_is_rechecked_when_it_reappears(live):
    c=course();c.raw['checkin']=1
    live.chosen[:]=[c];live.runner._refresh_user_cache('25377121');engine.snapshot()
    live.chosen.clear();live.runner._refresh_user_cache('25377121')
    assert engine.snapshot()['selected'][0]['outcome']=='unknown'
    c.raw['checkin']=4;live.chosen.append(c);live.runner._refresh_user_cache('25377121')
    restored=engine.snapshot()['selected'][0]
    assert restored['outcome']=='failed' and not restored['school_record_missing']
    assert len([n for n in live.bridge.notices if n[1]=='学校考勤已修改'])==1


def test_configuration_fallback_cannot_restore_old_attendance(live):
    cached=course();cached.raw['checkin']=1
    fresh=parse_course(dict(cached.raw,checkin=None,courseSignConfig={}))
    live.runner.cache.save_courses([cached]);live.chosen[:]=[fresh]
    live.runner._refresh_user_cache('25377121')
    current=engine.snapshot()['selected'][0]
    assert current['sign_config']['signOutEndDate']
    assert current['school_checkin'] is None and current['outcome']=='failed'


@pytest.mark.parametrize('value', [None,0,2,3,5,6,7,8,9,10,11,99])
def test_nonpass_does_not_penalize_upcoming_or_still_open_course(value):
    c=course();c.raw['checkin']=value
    for when in (datetime(2026,10,16,12),datetime(2026,10,16,23,50),datetime(2026,10,17,0,10)):
        result=attendance(c,'25377121',{},now=when)
        assert result['outcome']=='pending' and result['credit']==0
    settled=attendance(c,'25377121',{},now=datetime(2026,10,17,0,10,1))
    assert settled['outcome']=='failed' and settled['credit']==-1


def test_missing_end_times_do_not_settle_at_course_start():
    c=course();c.raw['checkin']=None;c.course_end=None;c.sign_config.pop('signOutEndDate')
    assert attendance(c,'25377121',{},now=datetime(2026,10,18))['outcome']=='unknown'


def test_fresh_school_row_with_omitted_checkin_counts_as_nonpass():
    c=course();c.raw['_mobile_school_checked_at']=123456
    result=attendance(c,'25377121',{},now=datetime(2026,10,18))
    assert result['outcome']=='failed' and result['credit']==-1


def test_missing_school_row_never_becomes_absence_even_after_deadline():
    c=course();c.raw.update(checkin=2,_mobile_attendance_missing=True)
    result=attendance(c,'25377121',{},now=datetime(2026,10,18))
    assert result['outcome']=='unknown' and result['credit'] is None


def test_other_nonpass_changes_do_not_repeatedly_deduct(live):
    c=course();c.raw.update(checkin=2,courseNewKind2={'kindName':'德育'});c.category='德育'
    live.chosen[:]=[c]
    live.stats['statistical']['60|博雅课程']['55|德育'].update(selectAssessmentCount=1)
    for code in (2,3,5,None,4):
        c.raw['checkin']=code;live.runner._refresh_user_cache('25377121')
        row=engine.snapshot()['category_statistics']['rows'][0]
        assert row['failed']==1 and row['effective']==-1
    assert not [n for n in live.bridge.notices if n[1]=='学校考勤已修改']
