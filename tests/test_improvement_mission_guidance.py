"""Guidance is bounded data and cannot mutate mission authority."""
import copy
from types import SimpleNamespace

import pytest

from dream.evaluations import AGENT_CASES, EvaluationsService
from dream.mission_worker import MissionEngine, validate_manifest
from dream.missions import MissionError
from test_improvement_evaluation_runtime import GUIDANCE, SELECTION


@pytest.mark.asyncio
async def test_guidance_validation_and_solver_system_prompt_only(tmp_path):
    service = EvaluationsService(tmp_path / 'runs')
    try:
        plan = service._plan({'suite_id': 'frontier-files-v1', 'selection': SELECTION})
        run = {'id': 'guidance-test', 'selection': plan['selection'],
               'runtime_profile': plan['runtime_profile'], 'limits': plan['limits']}
        _, manifest = service._manifest(run, AGENT_CASES[0], guidance=GUIDANCE)
        validate_manifest(manifest)
        control = SimpleNamespace(mode='accept-edits', permission=lambda *_: None)
        plain = copy.deepcopy(manifest)
        plain.pop('evaluation_guidance')
        baseline = MissionEngine(plain, control)
        guided = MissionEngine(manifest, control)
        assert guided._assembled_system_prompt.startswith(baseline._assembled_system_prompt)
        assert 'SOLVER_ONLY_GUIDANCE_739' in guided._assembled_system_prompt
        assert guided.profile == baseline.profile
        assert guided.provider == baseline.provider
        assert manifest['options'] == plain['options']
        assert manifest['plan'] == plain['plan']
        for invalid in ({**GUIDANCE, 'permissions': 'auto'}, {**GUIDANCE, 'prompt': 'a' * 6001},
                        {**GUIDANCE, 'skills': {'code': 'bad'}}, {**GUIDANCE, 'prompt': '\0'}):
            with pytest.raises((MissionError, ValueError)):
                validate_manifest({**manifest, 'evaluation_guidance': invalid})
        with pytest.raises(ValueError, match='swarm or resumed'):
            validate_manifest({**manifest, 'resume': {}})
    finally:
        await service.close()
