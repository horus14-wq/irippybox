"""Check that callers of the installed wheel can see sync and async types."""

from typing import assert_type

from irippybox import AsyncJob, AsyncSession, Job, JobReply, LanguageInfo, Session


def run(session: Session) -> None:
    assert_type(session.execute("6 * 7"), str)
    assert_type(session.execute("6 * 7", language="ts"), str)
    assert_type(session.languages("ts")["languages"]["typescript"], LanguageInfo)
    job = assert_type(session.start("printf ready"), Job)
    reply = assert_type(job.wait(timeout=10), JobReply)
    assert_type(reply["returncode"], int | None)
    if "notice" in reply:
        assert_type(reply["notice"]["attempts"], int)
        assert_type(reply["notice"]["report"], str | None)
    assert_type(session.job(job.id, run_id=reply["run_id"]), Job)


async def resume(session: AsyncSession, job_id: int, run_id: str) -> None:
    assert_type(await session.execute("6 * 7"), str)
    assert_type(await session.execute("6 * 7", language="js"), str)
    assert_type((await session.languages())["languages"]["rust"]["available"], bool)
    job = assert_type(session.job(job_id, run_id=run_id), AsyncJob)
    reply = assert_type(await job.wait(timeout=10), JobReply)
    assert_type(reply["run_id"], str)
