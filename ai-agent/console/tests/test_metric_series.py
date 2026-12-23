"""저장된 점검 쿼리의 출처별 시계열 라우팅 (AWS 호출 없이)."""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent_api import AgentApi


def setup_api(query):
    api = AgentApi.__new__(AgentApi)
    api.amp_endpoint = None
    api.region = "us-east-1"
    api.session = Mock()
    api._amp_get = Mock(side_effect=AssertionError("CloudWatch 쿼리를 AMP 로 보내면 안 됨"))
    now = datetime.now(timezone.utc)
    incident = {"incident_id": "test", "meta": {"started_at": (now - timedelta(minutes=30)).isoformat(),
                "finished_at": (now - timedelta(minutes=20)).isoformat()},
                "hc": {"results": [{"id": "HC-PG-CPU", "title": "CPU", "unit": "%", "query": query}]}}
    return api, incident, now


QUERY = {"namespace": "AWS/RDS", "metric": "CPUUtilization", "stat": "Average",
         "dims": {"DBInstanceIdentifier": "recorded-writer"}}


def test_cloudwatch_uses_recorded_dimensions_without_amp_and_paginates():
    api, incident, now = setup_api(QUERY)
    api.session.client.return_value.get_metric_data.side_effect = [
        {"MetricDataResults": [{"StatusCode": "Complete", "Timestamps": [now], "Values": [75]}], "NextToken": "page2"},
        {"MetricDataResults": [{"StatusCode": "Complete", "Timestamps": [now - timedelta(minutes=1)], "Values": [20]}]},
    ]
    result = api.metric_series(incident, "HC-PG-CPU")
    assert result["source"] == "cloudwatch"
    assert [p[1] for p in result["series"][0]["points"]] == [20, 75]
    calls = api.session.client.return_value.get_metric_data.call_args_list
    assert calls[0].kwargs["MetricDataQueries"][0]["MetricStat"]["Metric"]["Dimensions"] == [
        {"Name": "DBInstanceIdentifier", "Value": "recorded-writer"}]
    assert calls[1].kwargs["NextToken"] == "page2"
    api._amp_get.assert_not_called()


def test_cloudwatch_empty_does_not_invent_zero_or_snapshot_points():
    api, incident, _ = setup_api(QUERY)
    api.session.client.return_value.get_metric_data.return_value = {"MetricDataResults": []}
    result = api.metric_series(incident, "HC-PG-CPU")
    assert result["series"] == [] and "데이터포인트가 없습니다" in result["note"]


def test_cloudwatch_partial_result_is_not_presented_as_complete():
    api, incident, _ = setup_api(QUERY)
    api.session.client.return_value.get_metric_data.return_value = {
        "MetricDataResults": [{"StatusCode": "PartialData", "Values": [], "Timestamps": []}]}
    with pytest.raises(ValueError, match="완료되지"):
        api.metric_series(incident, "HC-PG-CPU")


def test_legacy_promql_still_routes_to_amp():
    api, incident, now = setup_api("max(cpu)")
    api.amp_endpoint = "https://example.invalid"
    api._amp_get = Mock(return_value={"data": {"result": [{"metric": {}, "values": [[now.timestamp(), "12"]]}]}})
    result = api.metric_series(incident, "HC-PG-CPU")
    assert result["series"][0]["points"][0][1] == 12
    api.session.client.assert_not_called()


def test_malformed_cloudwatch_query_is_not_sent_to_either_service():
    api, incident, _ = setup_api({"metric": "CPUUtilization"})
    assert api.metric_series(incident, "HC-PG-CPU")["series"] == []
    api.session.client.assert_not_called()
    api._amp_get.assert_not_called()
