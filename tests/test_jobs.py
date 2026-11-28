from tps.actions import Result
from tps.jobs import Cancelled, JobRunner


def test_cancelled_job_keeps_its_partial_result():
    def fn(progress):
        c = Cancelled()
        c.result = Result("x")
        raise c

    job = JobRunner(inline=True).submit("t", fn)
    assert job.state == "cancelled"
    assert job.result.summary == "x"
