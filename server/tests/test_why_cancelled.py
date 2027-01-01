"""Asking why an alarm was cancelled is a question, not another cancel."""
import pytest

from server import router
from server.timers import TimerManager


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "said",
    [
        "Why did you cancel the alarm? And that is not what I asked you to do.",
        "Why did you cancel the alarm?",
        "Why did you cancel my seven thirty alarm?",
        "Why'd you cancel the alarm?",
        "why did you cancel the alarm and that is not what i asked you to do",
        "Torva, why did you cancel the alarm?",
        "Hey Torva why did you cancel my alarm for 7:30",
        "What made you cancel the alarm?",
        "Who told you to cancel the alarm?",
        "How come you cancelled my alarm?",
        "You cancelled my alarm. I did not ask you to do that.",
        "I did not ask you to cancel the alarm.",
        "I did not ask you to cancel the alarm, why did you cancel it?",
        "I did not ask you to cancel the alarm, why did you cancel it",
        "Why was the alarm cancelled?",
        "So why did you cancel the alarm?",
        "Wait, why did you cancel my alarm?",
        "Why would you cancel the alarm?",
        "Why have you cancelled my alarm?",
        "Tell me why you cancelled the alarm.",
        "I didn't ask you to cancel the alarm.",
        "I never asked you to cancel the alarm.",
        "I did not tell you to stop the alarm.",
        "That is not what I asked you to do, why did you cancel the alarm?",
        "That is not what I asked. Why did you cancel the alarm?",
        "Why did you stop the alarm?",
        "Why did you delete my alarm?",
        "Did you cancel my alarm?",
        "Did you just cancel the alarm for 7:30?",
        "Why did you turn off the alarm?",
        "Why did you cancel it?",
        "You should not have cancelled the alarm.",
        "You shouldn't have cancelled my alarm.",
        "Don't cancel the alarm.",
        "Do not cancel my alarm.",
        "Why did you cancel the alarm, and set another one?",
    ],
)
async def test_a_question_about_a_cancelled_alarm_cancels_nothing(said: str) -> None:
    timers = TimerManager()
    await timers.add_alarm(7, 30)
    routed = await router.try_route(said, timers)
    assert routed is None or routed.intent != "cancel_alarm"
    assert len(timers.list_active("alarm")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("said", ["Cancel the alarm", "Please cancel my alarm", "Stop the alarm", "Cancel the alarm for 7:30"])
async def test_a_real_cancel_still_cancels(said: str) -> None:
    timers = TimerManager()
    await timers.add_alarm(7, 30)
    routed = await router.try_route(said, timers)
    assert routed is not None and routed.intent == "cancel_alarm"
    assert not timers.list_active("alarm")
