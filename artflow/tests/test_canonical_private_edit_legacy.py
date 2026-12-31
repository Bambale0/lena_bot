import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from test_safe_image_repeat import FakeState, _call, _image_source

from api.miniapp_routes import FeedRemixRequest, _prepare_feed_remix_inputs
from bot.handlers import image_gen, repeat_safe
from core.canonical_private_edit import PRIVATE_REFS_MARKER


@pytest.mark.asyncio
async def test_legacy_owner_private_repeat_and_continue_block_before_launch():
    source = _image_source(input_params=json.dumps({PRIVATE_REFS_MARKER: []}))
    call = _call('repeat_image_img_abc')
    user = SimpleNamespace(id=5,tg_id=777,credits=10)
    with patch.object(repeat_safe,'get_repeat_task_by_any_id',AsyncMock(return_value=source)), patch.object(repeat_safe,'_source_session_snapshot',AsyncMock()) as snapshot:
        await repeat_safe.open_repeat(call,AsyncMock(),FakeState(),user,AsyncMock())
        snapshot.assert_not_awaited()
    assert 'приватные референсы' in call.answer.await_args.args[0].lower()
    with pytest.raises(HTTPException) as exc:
        _prepare_feed_remix_inputs(source,FeedRemixRequest(model='nano-banana-2'),user_id=5)
    assert exc.value.status_code==422
    message=SimpleNamespace(answer=AsyncMock())
    with patch.object(image_gen.repo,'get_generation_by_id',AsyncMock()) as lookup:
        assert not await image_gen._launch_session_generation(source_message=message,state=FakeState(),session=AsyncMock(),db_user=user,image_session=SimpleNamespace(prompt_provenance=PRIVATE_REFS_MARKER),prompt='fixture',action_type=None,reference_url=None,parent_generation_id=None,launching_text='',queued_text='')
        lookup.assert_not_awaited()
    assert 'Приватные референсы' in message.answer.await_args.args[0]


@pytest.mark.asyncio
async def test_parent_private_marker_blocks_before_billing_even_after_session_switch():
    source = _image_source(input_params=json.dumps({PRIVATE_REFS_MARKER: []}))
    user = SimpleNamespace(id=5,tg_id=777,credits=10)
    message=SimpleNamespace(answer=AsyncMock())
    session=AsyncMock()
    with patch.object(image_gen.repo,'get_generation_by_id',AsyncMock(return_value=source)) as lookup, patch.object(image_gen.repo,'charge_image_generation',AsyncMock()) as charge:
        assert not await image_gen._launch_session_generation(source_message=message,state=FakeState(),session=session,db_user=user,image_session=SimpleNamespace(prompt_provenance=None),prompt='fixture',action_type=image_gen.ImageGenerationAction.repeat,reference_url=None,parent_generation_id=42,launching_text='',queued_text='')
        lookup.assert_awaited_once_with(session,42)
        charge.assert_not_awaited()
    assert 'Приватные референсы' in message.answer.await_args.args[0]
