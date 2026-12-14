from datetime import datetime
from pathlib import Path
import hashlib
import json
import os
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app/src/main/python'))
from autoboya.models import AutomationDecision, BoyaCourse
from autoboya.rules import random_point_in_radius, sign_window_for
from autoboya.scheduler import decide_actions, SELECT_FAILURE_LIMIT
from mobile_engine import allowed_decisions


def test_upstream_sources_are_byte_identical():
    manifest = json.loads((ROOT / 'core-provenance.json').read_text(encoding='utf-8'))
    for name, expected in manifest['sha256'].items():
        mobile = ROOT / 'app/src/main/python/autoboya' / name
        original = ROOT.parent / 'AutoBoya/autoboya' / name
        assert hashlib.sha256(mobile.read_bytes()).hexdigest() == expected
        assert hashlib.sha256(original.read_bytes()).hexdigest() == expected


def test_pending_and_ignored_never_auto_enroll():
    decisions = [AutomationDecision('select', 1), AutomationDecision('select', 2), AutomationDecision('select', 3)]
    assert [d.course_id for d in allowed_decisions(decisions, {2}, True)] == [2]


def test_pause_enrollment_keeps_all_attendance_actions():
    decisions = [AutomationDecision('select', 1), AutomationDecision('sign', 2, '25377121'), AutomationDecision('signout', 3, '25377121')]
    assert [d.action for d in allowed_decisions(decisions, {1}, False)] == ['sign', 'signout']


def test_manual_enrollments_still_enter_sign_monitor():
    course = BoyaCourse(id=12, sign_config={'signPointList':[{'lat':40,'lng':116}], 'signStartDate':'2026-10-10 10:00:00','signEndDate':'2026-10-10 11:00:00'})
    now = datetime(2026,10,10,10,30)
    decisions = decide_actions([], {'25377121':[course]}, now)
    assert len(decisions) == 1 and decisions[0].action == 'sign'
    assert len(allowed_decisions(decisions, set(), False)) == 1


def test_original_random_point_and_limits_preserved():
    assert SELECT_FAILURE_LIMIT == 3
    a = random_point_in_radius(40,116,8,seed=17)
    b = random_point_in_radius(40,116,8,seed=17)
    assert a == b and a != (40,116)


def test_no_real_location_permissions_or_location_calls():
    manifest = (ROOT / 'app/src/main/AndroidManifest.xml').read_text(encoding='utf-8')
    assert 'ACCESS_FINE_LOCATION' not in manifest
    assert 'ACCESS_COARSE_LOCATION' not in manifest
    assert 'ACCESS_BACKGROUND_LOCATION' not in manifest
    for source in (ROOT / 'app/src/main/java').rglob('*.java'):
        assert 'LocationManager' not in source.read_text(encoding='utf-8')


class FakeBridge:
    def __init__(self):
        self.values = {'username':'25377121'}
        self.secrets = {}
        self.notices = []
    def text(self,k,default): return str(self.values.get(k,default))
    def flag(self,k,default): return self.values.get(k,default)
    def put(self,k,v): self.values[k]=v
    def loadSecure(self,k): return self.secrets.get(k,'')
    def saveSecure(self,k,v): self.secrets[k]=v
    def log(self,message): pass
    def intent(self,id): return self.values.get('intent_'+str(id),'want')
    def ignore(self,id): self.values['intent_'+str(id)]='ignore'
    def state(self,id,value=None):
        k='state_'+str(id)
        if value is not None: self.values[k]=value
        return self.values.get(k,'')
    def emit(self,*args): self.notices.append(args)
    def scheduleReminders(self,selected): self.values['reminders']=selected


def test_platform_store_encrypts_session_instead_of_plain_file(tmp_path, monkeypatch):
    import mobile_engine as engine
    bridge=FakeBridge()
    monkeypatch.setattr(engine,'_bridge',bridge)
    store=engine.AndroidStore(tmp_path)
    store.init()
    session={'bykc_token':'fake-test-token','cookies':[]}
    store.save_json('sessions/25377121.json',session)
    assert not (tmp_path/'sessions/25377121.json').exists()
    assert store.load_json('sessions/25377121.json') == session


def test_no_password_or_session_copied_from_desktop():
    copied = ROOT / 'app/src/main/python/autoboya'
    assert not list(copied.rglob('users.json'))
    assert not list(copied.rglob('secrets.json'))
    assert not list(copied.rglob('sessions/*.json'))


def test_default_auto_enrollment_enabled_in_shell():
    java = (ROOT / 'app/src/main/java/cn/autoboya/mobile/Store.java').read_text(encoding='utf-8')
    assert 'id,"want")' in java
    native = (ROOT / 'app/src/main/java/cn/autoboya/mobile/MainActivity.java').read_text(encoding='utf-8')
    assert 'flag("auto_select",false)' not in native


def test_external_drop_blocks_reenrollment(monkeypatch):
    import mobile_engine as engine
    from types import SimpleNamespace
    bridge = FakeBridge()
    runner = SimpleNamespace(cache=SimpleNamespace(load_selected=lambda account: []))
    monkeypatch.setattr(engine, '_bridge', bridge)
    monkeypatch.setattr(engine, '_runner', runner)
    monkeypatch.setattr(engine, '_store', SimpleNamespace(load_json=lambda *args: {}))
    engine._detect_external_drop([{'id':55,'course_start':'2099-10-10 15:00:00'}])
    assert bridge.intent(55) == 'ignore'
    assert allowed_decisions([AutomationDecision('select',55)],set(),True) == []


def test_past_course_disappearing_does_not_create_fake_drop(monkeypatch):
    import mobile_engine as engine
    from types import SimpleNamespace
    bridge=FakeBridge()
    monkeypatch.setattr(engine,'_bridge',bridge)
    monkeypatch.setattr(engine,'_runner',SimpleNamespace(cache=SimpleNamespace(load_selected=lambda account: [])))
    monkeypatch.setattr(engine, '_store',SimpleNamespace(load_json=lambda *args:{}))
    engine._detect_external_drop([{'id':55,'course_start':'2000-10-10 15:00:00'}])
    assert bridge.intent(55) != 'ignore'


def test_app_drop_sets_persistent_optout_even_if_network_fails(monkeypatch):
    import mobile_engine as engine
    from types import SimpleNamespace
    bridge=FakeBridge()
    monkeypatch.setattr(engine,'_bridge',bridge)
    monkeypatch.setattr(engine,'_runner',SimpleNamespace(cache=SimpleNamespace(load_selected=lambda account: [])))
    import pytest
    with pytest.raises(ValueError): engine._manual('drop',66)
    assert bridge.intent(66) == 'ignore'


def test_live_tick_defaults_to_enroll_and_notifies_course_name(monkeypatch):
    import mobile_engine as engine
    import time
    from types import SimpleNamespace
    from autoboya.models import ActionResult
    bridge=FakeBridge()
    bridge.values.update(login_ok=True, monitor_enabled=True)
    course=BoyaCourse(id=77,name='测试课程',category='德育',course_start='2099-10-10 15:00:00')
    submitted=[]
    def execute(ds):
        submitted.extend(ds)
        return [ActionResult('25377121',d.action,d.course_id,True,'selected') for d in ds]
    stats={'statistical':{'60|博雅课程':{'55|德育':{'assessmentCount':2,'selectAssessmentCount':0}}}}
    runner=SimpleNamespace(cache=SimpleNamespace(parsed_courses=lambda:[course],load_statistics=lambda account:stats),scan_once=lambda:[AutomationDecision('select',77)],log_heartbeat=lambda ds:None,execute_decisions=execute)
    monkeypatch.setattr(engine,'_bridge',bridge)
    monkeypatch.setattr(engine,'_runner',runner)
    monkeypatch.setattr(engine,'_last_refresh',time.monotonic())
    monkeypatch.setattr(engine,'_refresh_statistics',lambda:True)
    monkeypatch.setattr(engine,'_publish',lambda:{'ok':True})
    monkeypatch.setattr(engine,'_category_summary',lambda:__import__('mobile_statistics').category_statistics(runner.cache.load_statistics(engine._account()), []))
    monkeypatch.setattr(engine,'_remember_selection',lambda course:None)
    engine.tick()
    assert len(submitted)==1 and submitted[0].course_id==77
    assert any('测试课程' in notice[1] for notice in bridge.notices)


def test_live_tick_pause_blocks_select_but_not_sign(monkeypatch):
    import mobile_engine as engine
    import time
    from types import SimpleNamespace
    bridge=FakeBridge()
    bridge.values.update(login_ok=True,monitor_enabled=True,auto_select=False)
    submitted=[]
    def execute(ds): submitted.extend(ds); return []
    runner=SimpleNamespace(cache=SimpleNamespace(parsed_courses=lambda:[BoyaCourse(id=1)],load_statistics=lambda account:{}),scan_once=lambda:[AutomationDecision('select',1),AutomationDecision('sign',2,'25377121')],log_heartbeat=lambda ds:None,execute_decisions=execute)
    monkeypatch.setattr(engine,'_bridge',bridge)
    monkeypatch.setattr(engine,'_runner',runner)
    monkeypatch.setattr(engine,'_last_refresh',time.monotonic())
    monkeypatch.setattr(engine,'_publish',lambda:{'ok':True})
    monkeypatch.setattr(engine,'_category_summary',lambda:__import__('mobile_statistics').category_statistics(runner.cache.load_statistics(engine._account()), []))
    monkeypatch.setattr(engine,'_remember_selection',lambda course:None)
    engine.tick()
    assert [d.action for d in submitted]==['sign']


def test_new_account_license_is_required_before_password_storage(monkeypatch):
    import mobile_engine as engine
    import pytest
    bridge=FakeBridge()
    monkeypatch.setattr(engine,'_bridge',bridge)
    with pytest.raises(engine.LicenseRequired):
        engine._begin_login({'username':'25377122','password':'test-not-a-real-password'})
    assert not bridge.secrets


def test_wrong_license_cannot_authorize_new_account(monkeypatch):
    import mobile_engine as engine
    import pytest
    monkeypatch.setattr(engine,'_bridge',FakeBridge())
    with pytest.raises(engine.LicenseRequired): engine.check_license('25377122','wrong')
    with pytest.raises(engine.LicenseRequired): engine.check_license('25377122','')
    engine.check_license('25377122', __import__('mobile_license').current_code())


def test_existing_licensed_account_can_relogin_without_code(monkeypatch):
    import mobile_engine as engine
    import pytest
    bridge=FakeBridge();bridge.values['licensed_25377121']=True
    monkeypatch.setattr(engine,'_bridge',bridge)
    engine.check_license('25377121','')
    with pytest.raises(engine.LicenseRequired): engine.check_license('25377122','')
