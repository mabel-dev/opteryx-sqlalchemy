"""A fake Opteryx service for cursor tests: the jobs service's /results and OData's /job/{id}."""

import json
from unittest.mock import MagicMock

import requests


def response(status_code=200, json_body=None, text=""):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_body
    resp.text = text
    if status_code >= 400:
        resp.raise_for_status.side_effect = requests.exceptions.HTTPError(response=resp)
    return resp


class FakeService:
    """GET side effect for `requests.Session.get`.

    /results long-polls answer 202 for each state in `running`, then the
    result's columns and total_rows with no rows (num_rows=0), as the jobs
    service does. OData's /api/v4/job/{id} serves `rows` as row objects, paged
    by a row-number $filter or by $skip.
    """

    def __init__(
        self,
        rows=None,
        columns=(("n", "INT64"),),
        running=(),
        include_total=True,
        row_numbers=True,
        odata_status=None,
    ):
        self.rows = list(rows or [])
        self.columns = list(columns)
        self.running = list(running)
        self.include_total = include_total
        self.row_numbers = row_numbers
        self.odata_status = odata_status
        self.calls = []

    @classmethod
    def counting(cls, total, **kwargs):
        """A service whose result is one INT64 column `n` holding 0..total-1."""
        return cls(rows=[{"n": i} for i in range(total)], **kwargs)

    def _columns(self):
        return [{"name": name, "type": type_} for name, type_ in self.columns]

    def get(self, url, params=None, timeout=None, **kwargs):
        params = dict(params or {})
        self.calls.append((url, params))
        if url.endswith("/status"):
            raise AssertionError("the long-poll path never calls /status")
        if url.endswith("/download"):
            raise AssertionError("/download is deprecated and must not be called")
        if url.endswith("/results"):
            return self._results(params)
        if "/api/v4/job/" in url:
            return self._odata(params)
        raise AssertionError(url)

    def _results(self, params):
        if params.get("wait") and self.running:
            return response(202, {"execution_id": "h", "status": self.running.pop(0)})
        if params["num_rows"]:
            raise AssertionError("rows are read from OData, never from the jobs service")
        body = {"data": self._columns()}
        if self.include_total:
            body["total_rows"] = len(self.rows)
        return response(200, body)

    def _odata(self, params):
        if self.odata_status:
            return response(self.odata_status, {"detail": "nope"})
        if "$filter" in params:
            if not self.row_numbers:
                return response(400, {"detail": "unknown column __opteryx_row_number"})
            column, op, value = params["$filter"].split()
            assert (column, op) == ("__opteryx_row_number", "ge")
            offset = int(value)
        else:
            offset = int(params.get("$skip", 0))
        page = self.rows[offset : offset + params["$top"]]
        if params.get("$format") == "jsonl":
            return response(200, text="".join(json.dumps(row) + "\n" for row in page))
        return response(200, {"@odata.context": "/api/v4/$metadata#job_h", "value": page})

    @property
    def odata_calls(self):
        return [(url, params) for url, params in self.calls if "/api/v4/job/" in url]

    @property
    def odata_offsets(self):
        offsets = []
        for _, params in self.odata_calls:
            if "$filter" in params:
                offsets.append(int(params["$filter"].split()[-1]))
            else:
                offsets.append(int(params.get("$skip", 0)))
        return offsets
