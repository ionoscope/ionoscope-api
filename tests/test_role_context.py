from app.role_context import TaskProfile, enrich_role_context
import pytest
from pydantic import ValidationError


def context(role='geodesist', status='current', **profile):
    return enrich_role_context({'role':role,'data_status':status},TaskProfile(**profile))


def test_receiver_state_changes_allowed_check():
    assert context(solution='FLOAT')['allowed_actions']==['inspect_receiver_solution']
    assert context(solution='FIX')['allowed_actions']==['verify_control_point']
    assert context('drone_pilot',solution='FIX')['allowed_actions']==['collect_navigation_context']


@pytest.mark.parametrize('role',['hf_operator','geodesist','drone_pilot','aviation_emergency'])
@pytest.mark.parametrize('status',['historical','stale','unavailable'])
def test_old_or_missing_data_never_authorize_operational_action(role,status):
    assert context(role,status,solution='FIX')['allowed_actions']==['obtain_fresh_data']


def test_channels_require_propagation_context_not_llm_arithmetic():
    result=context('hf_operator',communication_mode='nvis',allowed_channels_mhz=[3.5,7.1])
    assert result['allowed_actions']==['collect_propagation_data']
    assert result['profile']['allowed_channels_mhz']==[3.5,7.1]
    assert any('Поглощение' in item for item in result['missing_inputs'])


def test_profile_cannot_inject_calculated_or_external_facts():
    with pytest.raises(ValidationError):
        TaskProfile(foF2=7,Kp=5)
    with pytest.raises(ValidationError):
        TaskProfile(allowed_channels_mhz=[float('nan')])


@pytest.mark.parametrize('role', ['hf_operator', 'geodesist', 'drone_pilot', 'aviation_emergency'])
def test_empty_profile_produces_explainable_context_without_fake_telemetry(role):
    result = context(role)
    assert result['allowed_actions']
    assert result['profile']['solution'] is None
    assert result['profile']['satellites'] is None
    assert result['profile']['latitude'] is None
    if role != 'aviation_emergency':
        assert result['assumed_profile_fields']


def test_explicit_profile_overrides_defaults_and_is_not_labelled_assumed():
    result = context(gnss_mode='PPP', required_accuracy_m=0.2)
    assert result['profile']['gnss_mode'] == 'PPP'
    assert result['profile']['required_accuracy_m'] == 0.2
    assert result['assumed_profile_fields'] == []


def test_defaults_do_not_mutate_user_profile():
    profile = TaskProfile()
    enrich_role_context({'role': 'geodesist', 'data_status': 'current'}, profile)
    assert profile.gnss_mode is None


@pytest.mark.parametrize('role',['hf_operator','geodesist','drone_pilot','aviation_emergency'])
@pytest.mark.parametrize('status',['current','historical','stale','unavailable'])
def test_future_window_action_respects_freshness_for_every_role(role,status):
    result=enrich_role_context(dict(role=role,data_status=status,
        forecast_outlook={'selection':'next_interval','predicted_mhz':5.4}),
        TaskProfile(solution='FIX',satellites=19))
    assert result['allowed_actions'] == (['review_forecast_window'] if status=='current'
                                        else ['obtain_fresh_data'])
    assert 'Сопоставимые соседние интервалы для оценки изменения' not in result['missing_inputs']
