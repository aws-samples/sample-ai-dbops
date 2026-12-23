"""결과와 실패 문구에서 식별자를 가리는 tool_policy.redact, 그리고 준비만 해 둔 error 키 바꾸기 시험.

입력은 실제 출력의 모양만 본뜬 합성 데이터다 (tests/shapes.py). 사설 주소와 DB 호스트 이름은 실행 시점에 조립한다.
표준 라이브러리만 사용.
"""

import asyncio
import json
import re

import pytest

import shapes
import tool_policy as tp
import trace_finder as tf

ACCOUNT = shapes.ACCOUNT
OTHER_ACCOUNT = "1234" + "5678" + "9012"   # 문서용 자리표시자. APPSIGNALS_ACCOUNT_ID 와 다른 계정
IP, IP_B, IP_C = shapes.private_ip(), shapes.private_ip_b(), shapes.private_ip_c()


class Boom(Exception):
    """시험용 error_cls."""


def run(coro):
    return asyncio.run(coro)


def dotted(*parts):
    return ".".join(str(part) for part in parts)


# ───────────────────────────── 규칙별 ─────────────────────────────

def test_account_id_values_of_known_keys_are_masked_whatever_the_account():
    text = json.dumps({"account_id": OTHER_ACCOUNT, "AccountId": OTHER_ACCOUNT, "AwsAccountId": OTHER_ACCOUNT,
                       "nested": {"account_id": ACCOUNT}, "other": "kept"}, indent=2)
    out = tp.redact(text, account_id="")
    assert json.loads(out) == {"account_id": "<account>", "AccountId": "<account>", "AwsAccountId": "<account>",
                               "nested": {"account_id": "<account>"}, "other": "kept"}
    compact = tp.redact('{"account_id":"%s","AccountId":%s,"x":1}' % (OTHER_ACCOUNT, OTHER_ACCOUNT), account_id="")
    assert json.loads(compact) == {"account_id": "<account>", "AccountId": "<account>", "x": 1}  # 숫자 값도
    assert tp.redact('{"account_id": ""}', account_id="") == '{"account_id": ""}'  # 빈 값은 그대로


def test_this_accounts_id_is_masked_wherever_it_appears(monkeypatch):
    text = f"role {ACCOUNT} / other {OTHER_ACCOUNT} / bucket logs-{ACCOUNT}-use1"
    assert tp.redact(text, account_id=ACCOUNT) == f"role <account> / other {OTHER_ACCOUNT} / bucket logs-<account>-use1"
    # 기본값은 환경변수 APPSIGNALS_ACCOUNT_ID (런타임에서는 template.yaml 이 넣는다)
    monkeypatch.setenv("APPSIGNALS_ACCOUNT_ID", ACCOUNT)
    assert tp.redact(f"id {ACCOUNT}") == "id <account>"
    monkeypatch.delenv("APPSIGNALS_ACCOUNT_ID")
    assert tp.redact(f"id {ACCOUNT}") == f"id {ACCOUNT}"  # 계정을 모르면 맨 숫자는 가릴 수 없다 (키·ARN 은 가린다)
    monkeypatch.setenv("APPSIGNALS_ACCOUNT_ID", "abc")
    assert tp.redact("abc stays") == "abc stays"  # 12자리 숫자가 아닌 값으로는 치환하지 않는다


def test_arns_and_printed_key_attributes_lose_the_account():
    arn = shapes.arn_prefix() + ":slo/order-api-availability"
    role = ":".join(("arn", "aws", "sts", "", OTHER_ACCOUNT, "assumed-role/ExampleRole/session"))
    china = ":".join(("arn", "aws-cn", "iam", "", OTHER_ACCOUNT, "role/Example"))
    out = tp.redact(f"ARN: {arn}\nUser: {role} / {china}\n  - AwsAccountId: {OTHER_ACCOUNT}\n", account_id="")
    assert out == ("ARN: arn:aws:application-signals:us-east-1:<account>:slo/order-api-availability\n"
                   "User: arn:aws:sts::<account>:assumed-role/ExampleRole/session / "
                   "arn:aws-cn:iam::<account>:role/Example\n  - AwsAccountId: <account>\n")
    assert tp.find_identifiers(out) == []


def test_user_name_values_are_masked():
    text = json.dumps({"user_name": "deployer@example.com", "UserName": "assumed-role/Example/alex",
                       "empty": {"user_name": ""}, "event_name": "UpdateDeployment"})
    assert json.loads(tp.redact(text)) == {"user_name": "<principal>", "UserName": "<principal>",
                                           "empty": {"user_name": ""}, "event_name": "UpdateDeployment"}
    quoted = json.dumps({"user_name": 'odd "name" \\ here', "next": "kept"})
    assert json.loads(tp.redact(quoted)) == {"user_name": "<principal>", "next": "kept"}


def test_values_inside_json_that_is_carried_as_a_string_are_masked_too():
    inner = json.dumps({"account_id": OTHER_ACCOUNT, "user_name": "alex", "AccountId": int(OTHER_ACCOUNT)})
    out = tp.redact(json.dumps({"detail": inner}), account_id="")
    assert json.loads(json.loads(out)["detail"]) == {"account_id": "<account>", "user_name": "<principal>",
                                                     "AccountId": "<account>"}


@pytest.mark.parametrize("host, expected", [
    (shapes.rds_host("shop-payments"), "shop-payments.rds"),
    (shapes.rds_host("shop-orders", "cluster"), "shop-orders.cluster.rds"),
    (shapes.rds_host("shop-orders", "cluster-ro"), "shop-orders.cluster-ro.rds"),
    (shapes.rds_host("shop-orders", "cluster-custom"), "shop-orders.cluster-custom.rds"),
    (shapes.rds_host("shop-proxy", "proxy"), "shop-proxy.proxy.rds"),
    (shapes.rds_host("Shop-Payments").upper(), "shop-payments.rds"),
    (shapes.rds_host("shop-payments") + ".cn", "shop-payments.rds"),
    (shapes.cache_host("shop-cache", "master"), "master.shop-cache.cache"),
    (shapes.cache_host("shop-cache", "replica"), "replica.shop-cache.cache"),
    (shapes.cache_host("shop-cache", "clustercfg"), "clustercfg.shop-cache.cache"),
    (shapes.cache_host("shop-cache", ""), "shop-cache.cache"),
])
def test_database_endpoints_keep_only_the_leading_labels(host, expected):
    assert tp.find_identifiers(host) == ["database endpoint host"]
    for template in ("{}", "tcp://{}:5432/inventory", "Unable to connect: ({}:1433)", '{{"url":"{}"}}',
                     "a > {} > b"):
        out = tp.redact(template.format(host))
        assert out == template.format(expected), out
        assert tp.find_identifiers(out) == []


@pytest.mark.parametrize("address", [IP, IP_B, IP_C, dotted(10, 255, 255, 254), dotted(172, 16, 0, 1),
                                     dotted(172, 31, 9, 9), dotted(192, 168, 0, 1)])
def test_private_addresses_are_masked(address):
    assert tp.find_identifiers(address) == ["private IPv4 address"]
    for template in ("{}", "http://{}:8080/orders", "peer={} port=5432", '{{"client_ip":"{}"}}',
                     "inventory-service > {}:8080", "from {}.", "({})"):
        out = tp.redact(template.format(address))
        assert out == template.format("<ip>"), out
        assert tp.find_identifiers(out) == []
    dashed = address.replace(".", "-")
    assert tp.redact(f"node ip-{dashed}.us-east-1.compute.internal") == "node ip-<ip>.us-east-1.compute.internal"


@pytest.mark.parametrize("value", [
    dotted(198, 51, 100, 9), dotted(172, 32, 0, 1), dotted(172, 15, 0, 1), dotted(192, 169, 1, 1),
    dotted(11, 0, 0, 1), dotted(110, 0, 0, 1), "version " + dotted(1, 10, 0, 0, 1),
    "1-6af6f319-aaaabbbbccccdddd00000001", "1794915601", "1794915601000", "2026-11-17T11:40:01Z",
    "p99: 1234.56 ms", "payment-service.shop.svc.cluster.local:8080", "sqs.us-east-1." + "amazonaws" + ".com",
    "event_name: UpdateDeployment", '{"name":"order-api","environment":"eks:shop-cluster/shop"}',
])
def test_other_values_are_left_alone(value):
    assert tp.redact(value, account_id=ACCOUNT) == value


def test_redaction_is_idempotent_and_handles_empty_text():
    text = json.dumps({"account_id": ACCOUNT, "user_name": "alex", "url": f"http://{IP}:8080",
                       "db": shapes.rds_host(), "arn": shapes.arn_prefix() + ":slo/x"})
    once = tp.redact(text, account_id=ACCOUNT)
    assert tp.redact(once, account_id=ACCOUNT) == once
    assert tp.redact("") == "" and tp.redact("nothing to hide") == "nothing to hide"


def test_find_identifiers_names_what_is_left():
    assert tp.find_identifiers("clean text 12345") == []
    assert tp.find_identifiers(f"acct {OTHER_ACCOUNT}") == ["12-digit account id"]
    assert tp.find_identifiers(f"{OTHER_ACCOUNT} {IP} {shapes.cache_host()}") == [
        "12-digit account id", "private IPv4 address", "database endpoint host"]
    # 더 긴 토큰의 일부인 12자리는 계정 ID 로 보지 않는다 (trace id, 13자리 시각)
    assert tp.find_identifiers("1-6af6f319-000000000000000000000001 1794915601000") == []


# ───────────────────────────── 실제 출력의 모양 ─────────────────────────────

def upstream_change_events(count=33):
    """상위 list_change_events 가 돌려주는 글과 같은 모양 (change_tools._process_change_events + json.dumps(indent=2))."""
    events = [{"event_id": e["EventId"], "event_name": e["EventName"], "change_event_type": e["ChangeEventType"],
               "timestamp": e["Timestamp"].isoformat(), "seconds_since_event": 60 + n,
               "account_id": e["AccountId"], "region": e["Region"], "user_name": e["UserName"]}
              for n, e in enumerate(shapes.change_events(count)["ChangeEvents"])]
    return json.dumps({"change_events": events, "total_events": len(events),
                       "events_by_type": {"DEPLOYMENT": 22, "CONFIGURATION": 11}}, indent=2)


def test_change_events_leave_no_account_id_or_user_name():
    raw = upstream_change_events(33)
    assert raw.count(ACCOUNT) == 33 and raw.count('"user_name"') == 33
    assert tp.find_identifiers(raw) == ["12-digit account id"]
    text = run(tp.guard("list_change_events", lambda: raw, error_cls=Boom)())
    out = json.loads(text)
    assert len(out["change_events"]) == 33
    assert [e["account_id"] for e in out["change_events"]] == ["<account>"] * 33
    assert sorted({e["user_name"] for e in out["change_events"]}) == ["", "<principal>"]
    assert sum(e["user_name"] == "<principal>" for e in out["change_events"]) == 22
    assert tp.find_identifiers(text) == [] and not re.search(r"\d{12}", text)
    for leaked in ("deployer@example.com", "ExampleOperator", "alex"):
        assert leaked not in text
    # 가리는 것 말고는 그대로다
    assert [e["event_id"] for e in out["change_events"]] == [f"evt-{n:04d}" for n in range(1, 34)]
    assert out["events_by_type"] == {"DEPLOYMENT": 22, "CONFIGURATION": 11}


def test_long_change_event_output_is_masked_before_it_is_clipped():
    raw = upstream_change_events(33) * 4  # 상한을 넘는 출력
    text = run(tp.guard("list_change_events", lambda: raw, error_cls=Boom, max_chars=12000)())
    assert len(text) == 12000 and "[TRUNCATED by appsignals-mcp" in text
    assert tp.find_identifiers(text) == [] and "deployer@example.com" not in text


def test_trace_results_leave_no_private_address_or_database_host():
    xray = shapes.FakeXRay()
    raw = tf.find_traces(xray, service_name="order-api", environment=shapes.ENVIRONMENT)
    assert set(tp.find_identifiers(raw)) == {"private IPv4 address", "database endpoint host"}  # 가리기 전
    text = run(tp.guard("find_traces", lambda: raw, error_cls=Boom)())
    out = json.loads(text)
    assert tp.find_identifiers(text) == [] and ACCOUNT not in text
    assert out["traces"][0]["http"]["url"] == "http://<ip>:8080/orders"
    assert out["traces"][3]["slow_root_cause"]["path"] == "inventory-service > <ip>:8080"

    # get_xray_trace: 상위 도구가 돌려주는 dict 모양 (세그먼트의 http.url, cause, sql)
    segments = [{"name": "order-api", "duration_ms": 5200.0, "fault": True,
                 "http": {"method": "POST", "url": f"http://{IP}:8080/orders", "status": 502},
                 "subsegments": [{"name": shapes.rds_host(), "namespace": "remote", "duration_ms": 5000.0,
                                  "cause": [{"type": "OperationalError",
                                             "message": f"timeout connecting to {shapes.rds_host()}:1433 from {IP_B}"}],
                                  "sql": {"query": "UPDATE dbo.accounts SET balance = ? WHERE id = ?",
                                          "database_type": "Microsoft SQL Server"}}]}]
    result = {"traces": [{"trace_id": shapes.TRACE_ALLOWED, "duration_s": 5.2, "segments": segments,
                          "has_errors": False, "has_faults": True}], "unprocessed_trace_ids": []}
    text = run(tp.guard("get_xray_trace", lambda: result, error_cls=Boom)())
    out = json.loads(text)
    sub = out["traces"][0]["segments"][0]["subsegments"][0]
    assert sub["name"] == "shop-payments.rds"
    assert sub["cause"][0]["message"] == "timeout connecting to shop-payments.rds:1433 from <ip>"
    assert sub["sql"]["query"] == "UPDATE dbo.accounts SET balance = ? WHERE id = ?"
    assert tp.find_identifiers(text) == []


def test_failure_texts_are_masked_and_keep_the_marker():
    role = ":".join(("arn", "aws", "sts", "", ACCOUNT, "assumed-role/ExampleRole/BedrockAgentCore-abc"))

    def denied():
        raise RuntimeError(f"AccessDeniedException: User: {role} is not authorized to perform: "
                           f"application-signals:ListServices (peer {IP})")

    cases = [denied,
             lambda: f"AWS Error: cannot reach {shapes.rds_host()} from {IP_C}",
             lambda: {"error": f"account {ACCOUNT} is not enabled"},
             lambda: json.dumps({"error": "AWS API error", "account_id": ACCOUNT, "user_name": "alex"})]
    for fn in cases:
        with pytest.raises(Boom) as info:
            run(tp.guard("x", fn, error_cls=Boom)())
        text = str(info.value)
        assert text.startswith(tp.FAILURE_PREFIX), text
        assert tp.find_identifiers(text) == [] and ACCOUNT not in text and "alex" not in text
    with pytest.raises(Boom, match=r"arn:aws:sts::<account>:assumed-role/ExampleRole") as info:
        run(tp.guard("x", denied, error_cls=Boom)())
    assert "(peer <ip>)" in str(info.value)
    assert tp.mark_failure(f"Unknown tool: x{IP}") == "APPSIGNALS_TOOL_ERROR: Unknown tool: x<ip>"


# ───────────────────────────── error 키 바꾸기 (준비만 해 둔 전환) ─────────────────────────────

def has_error_like_the_hook(tool_text):
    """Harness hook 의 판정: 저장한 결과 글의 앞 4,000자에 이스케이프되지 않은 "error" 가 있는가."""
    return '"error"' in tool_text[:4000]


def test_rename_is_switched_off_by_default():
    assert tp.RENAME_ERROR_KEYS is False
    assert tp.RENAME_ERROR_KEY_TOOLS == ("find_traces", "get_xray_trace") and tp.RENAMED_ERROR_KEY == "client_error"
    result = {"traces": [{"trace_id": "1-a", "segments": [{"name": "x", "error": True}]}]}
    text = run(tp.guard("get_xray_trace", lambda: result, error_cls=Boom)())
    assert json.loads(text) == result and has_error_like_the_hook(text)


def test_rename_error_keys_changes_keys_and_exact_values_only():
    source = {"matched_counts": {"fault": 1, "error": 2}, "root_cause_summary": [{"kind": "error", "traces": 2}],
              "traces": [{"error": True, "error_root_cause": {"exception": 'said "error" twice: \\"error\\"'},
                          "fault": False, "note": "error", "path": "error > x"}]}
    text = tp.rename_error_keys(json.dumps(source, separators=(",", ":")))
    assert not has_error_like_the_hook(text)
    assert json.loads(text) == {
        "matched_counts": {"fault": 1, "client_error": 2},
        "root_cause_summary": [{"kind": "client_error", "traces": 2}],
        "traces": [{"client_error": True,
                    "error_root_cause": {"exception": 'said "error" twice: \\"error\\"'},  # 값 안의 글은 그대로
                    "fault": False, "note": "client_error", "path": "error > x"}]}
    assert tp.rename_error_keys(json.dumps(source, indent=2)).count('"client_error"') == 4
    clipped = json.dumps(source, separators=(",", ":"))[:60]  # 잘린 JSON 에도 쓸 수 있다
    assert '"error"' not in tp.rename_error_keys(clipped)
    assert tp.rename_error_keys("no json here") == "no json here"


def test_switch_renames_only_the_two_trace_tools(monkeypatch):
    monkeypatch.setattr(tp, "RENAME_ERROR_KEYS", True)
    xray = shapes.FakeXRay()
    raw = tf.find_traces(xray, service_name="order-api", environment=shapes.ENVIRONMENT, has_error=True)
    assert has_error_like_the_hook(raw)
    text = run(tp.guard("find_traces", lambda: raw, error_cls=Boom)())
    out = json.loads(text)
    assert not has_error_like_the_hook(text)
    assert list(out["matched_counts"]) == ["fault", "client_error", "throttle"]
    assert out["traces"][2]["client_error"] is True
    assert {g["kind"] for g in out["root_cause_summary"]} == {"fault", "client_error", "slow"}
    assert tuple(out) == tuple(k for k in tf.RESULT_KEY_ORDER if k != "omitted_for_size")  # 순서는 그대로
    assert tf.summary_end_in_preview(text) <= tf.PREVIEW_SUMMARY_END

    # 길게 꽉 찬 요약도 키를 바꾼 뒤에 미리보기 상한을 넘지 않는다 (trace_finder 가 그만큼 여유를 둔다)
    long_path = [{"Name": "order-api"}, {"Name": "dependency-" + "d" * 90,
                                         "Exceptions": [{"Name": "ClientError", "Message": "m" * 200}]}]
    summaries = [{"Id": f"1-6af6f319-{n:024x}", "ResponseTime": 0.2, "HasError": True,
                  "ErrorRootCauses": [{"Services": [{"Name": f"service-{n % 3}", "EntityPath": long_path}]}]}
                 for n in range(9)]
    raw = tf.find_traces(shapes.FakeXRay(summaries=summaries), service_name="order-api",
                         environment="eks:recording-style-cluster/shop", has_error=True)
    text = run(tp.guard("find_traces", lambda: raw, error_cls=Boom)())
    assert [g["kind"] for g in json.loads(text)["root_cause_summary"]] == ["client_error"] * 3
    assert tf.summary_end_in_preview(raw) < tf.summary_end_in_preview(text) <= tf.PREVIEW_SUMMARY_END

    trace = {"traces": [{"trace_id": "1-a", "segments": [{"name": "x", "error": True, "fault": True}],
                         "has_errors": True, "has_faults": True}], "unprocessed_trace_ids": []}
    text = run(tp.guard("get_xray_trace", lambda: trace, error_cls=Boom)())
    assert not has_error_like_the_hook(text)
    assert json.loads(text)["traces"][0]["segments"][0] == {"name": "x", "client_error": True, "fault": True}

    # 다른 도구의 결과와 실패 문구는 바뀌지 않는다
    other = '{"change_events": [], "error": null}'
    assert run(tp.guard("list_change_events", lambda: other, error_cls=Boom)()) == other
    with pytest.raises(Boom, match='"error": "boom"'):
        run(tp.guard("find_traces", lambda: '{"error": "boom"}', error_cls=Boom)())
