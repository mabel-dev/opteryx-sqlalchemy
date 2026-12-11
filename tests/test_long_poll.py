"""The cursor long-polls /results for completion and reads rows from OData, in parallel."""

from unittest.mock import patch

import pytest

from sqlalchemy_dialect import dbapi
from tests.fakes import FakeService
from tests.fakes import response as _response


def _execute(service, sql="SELECT n FROM t", timeout=30.0, **cursor_attrs):
    with (
        patch("requests.Session.post") as post,
        patch("requests.Session.get", side_effect=service.get),
        patch("sqlalchemy_dialect.dbapi.time.sleep") as sleep,
    ):
        post.return_value = _response(201, {"execution_id": "h"})
        conn = dbapi.Connection(timeout=timeout)
        cursor = conn.cursor()
        for name, value in cursor_attrs.items():
            setattr(cursor, name, value)
        cursor.execute(sql)
        rows = cursor.fetchall()
        return cursor, rows, sleep


def test_completion_brings_columns_and_rows_come_from_odata():
    service = FakeService.counting(3, running=("SUBMITTED", "EXECUTING"))
    cursor, rows, _ = _execute(service)
    assert rows == [(0,), (1,), (2,)]
    assert cursor.description[0][:2] == ("n", "INT64")
    polls = [params for url, params in service.calls if url.endswith("/results")]
    # Two 202 polls and the completing poll, each asking for no rows.
    assert len(polls) == 3
    assert all(params["wait"] == 20.0 and params["num_rows"] == 0 for params in polls)
    # Then one OData read for the rows.
    assert service.odata_offsets == [0]


def test_wait_stays_inside_the_request_timeout():
    service = FakeService.counting(1)
    _execute(service, timeout=10.0)
    assert service.calls[0][1]["wait"] == 5.0
    service = FakeService.counting(1)
    _execute(service, timeout=3.0)
    assert service.calls[0][1]["wait"] == 0.0


def test_state_changes_are_followed_without_sleeping():
    service = FakeService.counting(3, running=("SUBMITTED", "EXECUTING"))
    _, _, sleep = _execute(service)
    sleep.assert_not_called()


def test_an_unheld_unchanged_answer_backs_off():
    """An older server answers at once; the cursor must not spin."""
    service = FakeService.counting(3, running=("EXECUTING", "EXECUTING", "EXECUTING"))
    _, rows, sleep = _execute(service)
    assert rows == [(0,), (1,), (2,)]
    # The first EXECUTING is news; the next two are repeats that were not held.
    assert [c.args[0] for c in sleep.call_args_list] == pytest.approx([0.05, 0.075])


def test_large_results_are_read_in_parallel_and_in_order():
    service = FakeService.counting(1_050)
    cursor, rows, _ = _execute(service, _opteryx_max_row_buffer=100)
    assert [r[0] for r in rows] == list(range(1_050))
    assert cursor.rowcount == 1_050
    # Each page read exactly once.
    assert sorted(service.odata_offsets) == list(range(0, 1_050, 100))


def test_streaming_reads_one_page_at_execute():
    service = FakeService.counting(250)
    with (
        patch("requests.Session.post") as post,
        patch("requests.Session.get", side_effect=service.get),
    ):
        post.return_value = _response(201, {"execution_id": "h"})
        cursor = dbapi.Connection().cursor()
        cursor._opteryx_stream_results_requested = True
        cursor._opteryx_max_row_buffer = 100
        cursor.execute("SELECT n FROM t")
        assert service.odata_offsets == [0]
        assert [r[0] for r in cursor.fetchall()] == list(range(250))
        assert service.odata_offsets == [0, 100, 200]


def test_ndjson_reads_json_lines_from_odata():
    service = FakeService.counting(2)
    _, rows, _ = _execute(service, _opteryx_result_format="ndjson")
    assert rows == [(0,), (1,)]
    (_, params), = service.odata_calls
    assert params["$format"] == "jsonl"


def test_unknown_statement_is_a_programming_error():
    with (
        patch("requests.Session.post") as post,
        patch("requests.Session.get", return_value=_response(404, {"detail": "job not found"})),
    ):
        post.return_value = _response(201, {"execution_id": "h"})
        with pytest.raises(dbapi.ProgrammingError):
            dbapi.Connection().cursor().execute("SELECT 1")


def test_failure_reported_by_a_poll_is_raised():
    def get(url, params=None, timeout=None):
        return _response(202, {"status": "FAILED", "error_message": "no such column"})

    with patch("requests.Session.post") as post, patch("requests.Session.get", side_effect=get):
        post.return_value = _response(201, {"execution_id": "h"})
        with pytest.raises(dbapi.ProgrammingError, match="no such column"):
            dbapi.Connection().cursor().execute("SELECT 1")
