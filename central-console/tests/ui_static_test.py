"""중앙 콘솔 웹 UI 정적 계약 테스트.

브라우저도 네트워크도 AWS도 쓰지 않는다. central-console/web 의 세 파일만 읽어
CONTRACT.md 의 UI 측 약속을 검사한다.
"""
import io
import json
import re
import unittest
from pathlib import Path

WEB = Path(__file__).resolve().parents[1] / "web"


def read(name):
    with io.open(WEB / name, "r", encoding="utf-8") as handle:
        return handle.read()


HTML = read("index.html")
JS = read("app.js")
CSS = read("styles.css")


class FileShapeTests(unittest.TestCase):
    def test_only_three_owned_files_plus_optional_assets(self):
        self.assertTrue((WEB / "index.html").is_file())
        self.assertTrue((WEB / "app.js").is_file())
        self.assertTrue((WEB / "styles.css").is_file())

    def test_no_crlf_line_endings(self):
        for name in ("index.html", "app.js", "styles.css"):
            raw = (WEB / name).read_bytes()
            self.assertNotIn(b"\r\n", raw, name + " 에 CRLF 가 섞여 있다")

    def test_html_declares_korean_language(self):
        self.assertIn('<html lang="ko">', HTML)


class NoInjectionTests(unittest.TestCase):
    """서버 문자열을 HTML로 해석시키는 경로가 하나도 없어야 한다."""

    def test_no_innerhtml_assignment(self):
        self.assertIsNone(re.search(r"\.innerHTML\s*=", JS))
        self.assertIsNone(re.search(r"\.outerHTML\s*=", JS))

    def test_no_html_insertion_apis(self):
        for forbidden in ("insertAdjacentHTML", "document.write", "createContextualFragment",
                          "DOMParser", "new Function", "setTimeout(\"", "eval("):
            self.assertNotIn(forbidden, JS, forbidden + " 사용 금지")

    def test_no_template_injection_into_markup(self):
        self.assertNotIn("srcdoc", JS)
        self.assertNotIn("<script", JS)

    def test_text_is_inserted_through_textcontent(self):
        """서버 문자열은 전부 textContent 로만 들어간다. 정확한 횟수는 리팩터링마다 바뀌므로
        고정 숫자가 아니라 '널리 쓰이고, 마크업 싱크에 대입하지 않는다'를 검증한다."""
        self.assertGreater(JS.count("textContent"), 30)
        for sink in ("innerHTML =", "innerHTML=", "outerHTML =", "innerHTML +="):
            self.assertNotIn(sink, JS)


class NoExternalResourceTests(unittest.TestCase):
    def test_html_has_no_remote_references(self):
        self.assertEqual(re.findall(r'(?:src|href)="(?:https?:)?//[^"]*"', HTML), [])

    def test_css_has_no_import_or_remote_url(self):
        self.assertNotIn("@import", CSS)
        self.assertEqual(re.findall(r"url\(\s*['\"]?(?:https?:)?//", CSS), [])

    def test_only_local_assets_are_linked(self):
        self.assertIn('<link rel="stylesheet" href="styles.css">', HTML)
        self.assertIn('<script src="app.js"></script>', HTML)

    def test_no_font_download_directive(self):
        self.assertNotIn("@font-face", CSS)


class DomWiringTests(unittest.TestCase):
    def setUp(self):
        self.ids = set(re.findall(r'\bid="([^"]+)"', HTML))
        self.looked_up = set(re.findall(r'\$\("([^"]+)"\)', JS))

    def test_every_javascript_lookup_exists_in_markup(self):
        missing = sorted(key for key in self.looked_up if key not in self.ids)
        self.assertEqual(missing, [], "index.html 에 없는 id 를 app.js 가 찾는다")

    def test_no_duplicate_ids(self):
        all_ids = re.findall(r'\bid="([^"]+)"', HTML)
        duplicates = sorted({key for key in all_ids if all_ids.count(key) > 1})
        self.assertEqual(duplicates, [])

    def test_navigation_matches_panes(self):
        navs = set(re.findall(r'data-nav="([^"]+)"', HTML))
        panes = set(re.findall(r'id="pane-([^"]+)"', HTML))
        self.assertEqual(navs, panes)

    def test_all_contract_sections_are_present(self):
        expected = {"overview", "targets", "intervals", "scripts", "settings", "platform-health", "grafana-view",
                    "activities", "policies", "diagnosis", "executions", "changes", "connections"}
        self.assertEqual(set(re.findall(r'id="pane-([^"]+)"', HTML)), expected)

    def test_diagnosis_refresh_permission_has_browser_guard(self):
        self.assertRegex(JS, r"function canRefresh\(\)\s*\{[^}]*editor[^}]*approver[^}]*admin")
        self.assertIn("!canRefresh()", JS)

    def test_korean_navigation_labels(self):
        for label in ("개요", "DB 대상", "수집 주기", "커스텀 스크립트", "플랫폼 설정",
                      "진단·조치 전체 목록", "AI 조치 정책", "현재 DB AI 진단", "AI 실행", "변경·이력", "연결"):
            self.assertIn(label, HTML)


class AccessibilityTests(unittest.TestCase):
    def test_every_label_points_at_an_existing_control(self):
        ids = set(re.findall(r'\bid="([^"]+)"', HTML))
        targets = re.findall(r'<label[^>]*\bfor="([^"]+)"', HTML)
        self.assertTrue(targets)
        self.assertEqual(sorted(t for t in targets if t not in ids), [])

    def test_every_input_select_textarea_in_markup_has_a_label(self):
        labelled = set(re.findall(r'<label[^>]*\bfor="([^"]+)"', HTML))
        controls = re.findall(r'<(?:input|select|textarea)\b[^>]*\bid="([^"]+)"', HTML)
        self.assertTrue(controls)
        unlabelled = sorted(c for c in controls if c not in labelled)
        self.assertEqual(unlabelled, [], "라벨 없는 입력 요소")

    def test_skip_link_and_main_target(self):
        self.assertIn('class="skip-link" href="#main"', HTML)
        self.assertIn('id="main" tabindex="-1"', HTML)

    def test_status_and_alert_regions_exist(self):
        self.assertIn('id="live-region" role="status" aria-live="polite"', HTML)
        self.assertIn('id="global-msg" role="alert" aria-live="assertive"', HTML)
        self.assertIn('class="livebar" id="livebar" role="status"', HTML)

    def test_panes_are_labelled_by_their_heading(self):
        panes = re.findall(r'<section class="pane" id="pane-([^"]+)" aria-labelledby="([^"]+)"', HTML)
        expected = {"overview", "targets", "intervals", "scripts", "settings", "platform-health", "grafana-view",
                    "activities", "policies", "diagnosis", "executions", "changes", "connections"}
        self.assertEqual({pane for pane, _ in panes}, expected)
        self.assertEqual(len(panes), len(expected))
        ids = set(re.findall(r'\bid="([^"]+)"', HTML))
        for pane, labelled_by in panes:
            self.assertIn(labelled_by, ids)
            self.assertRegex(HTML, r'<section class="pane" id="pane-' + re.escape(pane)
                             + r'"[^>]*>[\s\S]*?<h1 id="' + re.escape(labelled_by) + r'">')

    def test_current_page_is_announced(self):
        self.assertIn('setAttribute("aria-current", "page")', JS)

    def test_focus_visible_is_styled_and_not_removed(self):
        self.assertIn(":focus-visible", CSS)
        flat = CSS.replace("\n", " ")
        for match in re.finditer(r"([^{}]*)\{[^{}]*outline\s*:\s*(?:0|none)\b", flat):
            selector = match.group(1)
            self.assertIn(":not(:focus-visible)", selector,
                          "키보드 포커스 표시를 제거하는 규칙: " + selector.strip())

    def test_required_fields_are_marked_in_markup(self):
        self.assertGreaterEqual(HTML.count('required'), 10)

    def test_reduced_motion_is_respected(self):
        self.assertIn("@media (prefers-reduced-motion: reduce)", CSS)

    def test_forced_colors_fallback(self):
        self.assertIn("@media (forced-colors: active)", CSS)

    def test_no_modal_dialog_is_used(self):
        self.assertNotIn("<dialog", HTML)
        self.assertNotIn("showModal", JS)
        self.assertNotIn("window.confirm", JS)
        self.assertNotIn("window.alert", JS)
        self.assertNotIn("alert(", JS)


class ResponsiveTests(unittest.TestCase):
    def test_viewport_meta(self):
        self.assertIn('name="viewport" content="width=device-width, initial-scale=1"', HTML)

    def test_breakpoints_cover_phone_tablet_desktop(self):
        widths = sorted(int(v) for v in re.findall(r"@media \(max-width: (\d+)px\)", CSS))
        self.assertTrue(any(w <= 480 for w in widths), "360~480 폭 대응 없음")
        self.assertTrue(any(600 < w <= 900 for w in widths), "768 폭 대응 없음")

    def test_hidden_attribute_always_wins(self):
        self.assertIn("[hidden] { display: none !important; }", CSS)

    def test_tables_scroll_instead_of_breaking_layout(self):
        self.assertIn(".tablewrap { overflow-x: auto;", CSS)


class AuthAndCsrfTests(unittest.TestCase):
    def test_fetch_is_same_origin_with_credentials(self):
        self.assertIn('credentials: "same-origin"', JS)
        self.assertEqual(JS.count("fetch("), 1, "fetch 호출은 단일 request() 경로만 허용")

    def test_csrf_header_on_every_mutation_except_login(self):
        self.assertIn('init.headers["X-CSRF-Token"] = session.csrf', JS)
        self.assertIn('if (method !== "GET" && path !== "/api/login")', JS)

    def test_missing_csrf_token_blocks_the_request(self):
        self.assertIn('"csrf_missing"', JS)

    def test_session_is_probed_on_boot_and_401_routes_to_login(self):
        self.assertIn('session: function () { return request("GET", "/api/session"); }', JS)
        self.assertIn("if (error.status === 401) { toLogin(", JS)

    def test_password_is_cleared_after_submit(self):
        self.assertGreaterEqual(JS.count('$("login-password").value = ""'), 2)

    def test_no_credential_is_persisted(self):
        for forbidden in ("localStorage", "sessionStorage", "document.cookie", "indexedDB"):
            self.assertNotIn(forbidden, JS)


class ApiContractTests(unittest.TestCase):
    def test_declared_endpoints_match_contract(self):
        for path in ('"/api/login"', '"/api/logout"', '"/api/session"', '"/api/state"',
                     '"/api/refresh"', '"/api/changes"'):
            self.assertIn(path, JS)
        for suffix in ('"/approve"', '"/apply"', '"/deploy"', '"/rollback"'):
            self.assertIn(suffix, JS)

    def test_change_ids_are_url_encoded(self):
        self.assertIn("encodeURIComponent(String(id))", JS)

    def test_every_draft_carries_base_revision_and_reason(self):
        self.assertIn("base_revision: app.state.revision", JS)
        self.assertIn("reason: reason", JS)
        self.assertEqual(JS.count("section: section,"), 1)

    def test_draft_refuses_to_submit_without_a_known_revision(self):
        self.assertIn('"no_revision"', JS)

    def test_rollback_sends_reason_and_base_revision(self):
        self.assertIn("{ reason: reason, base_revision: baseRevision }", JS)

    def test_mutating_actions_require_a_reason_string(self):
        self.assertIn("변경 사유는 필수입니다.", JS)
        self.assertIn("사유를 입력해야 실행할 수 있습니다.", JS)

    def test_interval_payload_sends_only_contract_keys(self):
        block = JS[JS.index('formId: "intervals-form"'):]
        block = block[:block.index("after:")]
        keys = set(re.findall(r"\n\s{12}(\w+):", block))
        self.assertEqual(keys, {"realtime", "standard", "deep", "daily"})
        self.assertIn("daily: { enabled:", block)

    def test_target_payload_uses_register_and_remove_operations(self):
        self.assertIn('operation: "register"', JS)
        self.assertIn('operation: "remove"', JS)

    def test_remove_payload_has_exactly_operation_and_id(self):
        """service.py: set(payload) != {"operation","id"} 이면 invalid_target_operation 으로 거부된다."""
        self.assertIn('payload: { operation: "remove", id: id }', JS)
        self.assertNotIn('operation: "remove", target:', JS)
        block = JS[JS.index('formId: "target-remove-form"'):]
        block = block[:block.index("after:")]
        self.assertNotIn("defer", block)
        self.assertNotIn("target_id", block)

    def test_register_payload_has_exactly_operation_and_target(self):
        """service.py: 등록은 set(payload) != {"operation","target"} 이면 거부된다."""
        block = JS[JS.index('formId: "target-register-form"'):]
        block = block[:block.index("after:")]
        keys = set(re.findall(r"\n\s{10}(\w+):", block))
        self.assertEqual(keys, {"reason", "payload"})
        inner = block[block.index("payload: {"):]
        self.assertEqual(set(re.findall(r"\n\s{12}(\w+):", inner)), {"operation", "target"})

    def test_policy_result_is_written_through_a_stable_id_not_a_captured_node(self):
        """submitDraft 안의 reload() 가 정책 행을 교체하므로 닫아 둔 노드에 쓰면 화면이 안 바뀐다."""
        self.assertIn("function settleSubmit(tone, text)", JS)
        self.assertIn("var current = $(submitId);", JS)
        self.assertIn("setFormMsg(msgId, tone, text);", JS)
        self.assertIn("문서에서 떼어진 노드에 쓰는 것이 되어 화면이 변하지 않는다", JS)
        block = JS[JS.index('submitDraft("policies"'):]
        block = block[:block.index("row.appendChild(form);")]
        for stale in ("msg.className", "msg.textContent", "submit.disabled = false"):
            self.assertNotIn(stale, block, "%s 는 교체된 노드를 놓친다" % stale)

    def test_policy_ids_are_derived_from_engine_and_action(self):
        self.assertIn("function policyFieldId(prefix, policy, seen)", JS)
        self.assertIn("인덱스가 아니라 서버가 쓰는 신원(engine+action)에서 만든다", JS)
        self.assertIn('var modeId = "policy-mode" + rowKey;', JS)
        self.assertIn('var msgId = "policy-msg" + rowKey;', JS)
        self.assertIn('var submitId = "policy-submit" + rowKey;', JS)

    def test_policy_submit_is_still_disabled_during_the_request(self):
        self.assertIn("submit.disabled = true;", JS)
        self.assertIn('setFormMsg(msgId, "busy", "서버 검증 중…");', JS)

    def test_policy_presubmit_validation_still_reports_inline(self):
        self.assertIn('setFormMsg(msgId, "error", "변경 사유는 필수입니다.");', JS)
        self.assertIn('setFormMsg(msgId, "error", "현재 모드와 같습니다. 다른 모드를 선택하세요.");', JS)

    def test_settings_payload_is_values_map_of_changed_keys_only(self):
        self.assertIn('submitDraft("settings", { values: changed }', JS)
        self.assertIn("변경된 항목이 없습니다.", JS)

    def test_policy_payload_sends_engine_action_mode(self):
        self.assertIn("{ engine: policy.engine, action: policy.action, mode: select.value }", JS)

    def test_script_payload_sends_path_and_content(self):
        self.assertIn('payload: { path: path, content: keepContent }', JS)

    def test_error_envelope_is_read_from_error_code_message(self):
        self.assertIn("isObj(data.error) ? data.error", JS)
        self.assertIn("detail.code", JS)
        self.assertIn("detail.message", JS)


class HonestStateTests(unittest.TestCase):
    """없는 데이터를 0이나 성공으로 바꾸지 않는다."""

    def test_unavailable_block_exists_and_says_so(self):
        self.assertIn("function unavailableBlock(", JS)
        self.assertIn("데이터 없음", JS)
        self.assertIn("콘솔은 추정값을 표시하지 않습니다", JS)

    def test_usage_values_are_shown_only_for_ok_items(self):
        self.assertIn('if (row.status !== "ok") { return el("span", "nodata", "데이터 없음"); }', JS)

    def test_usage_partial_keeps_healthy_rows(self):
        self.assertIn('if (status !== "ok" && status !== "partial")', JS)
        self.assertIn("정상 항목은 값을 그대로 표시하고", JS)

    def test_no_zero_is_substituted_for_missing_metrics(self):
        """'|| 0'은 상태별 건수 집계 카운터에서만 허용한다. 지표 값에는 쓰지 않는다."""
        allowed = ["counts[key] = (counts[key] || 0) + 1;",
                   "seen[key] = (seen[key] || 0) + 1;",
                   "this.status = status || 0;"]
        self.assertEqual(JS.count("|| 0"), sum(JS.count(line) for line in allowed))
        for pattern in ("value || 0", "value || \"0\"", "?? 0", "Number(row.value) || 0"):
            self.assertNotIn(pattern, JS)

    def test_execution_statuses_cover_the_contract_set(self):
        for status in ("received", "analyzing", "awaiting_approval", "approved_waiting_execution",
                       "executing", "verifying", "completed", "failed", "unknown"):
            self.assertIn(status + ":", JS)

    def test_approved_waiting_execution_is_not_called_pending_approval(self):
        self.assertIn('approved_waiting_execution: "승인 완료·실행 대기"', JS)
        self.assertIn('awaiting_approval: "승인 대기"', JS)

    def test_unknown_status_is_shown_verbatim_not_hidden(self):
        self.assertIn("서버가 보낸 미정의 상태값입니다", JS)
        self.assertIn('node.textContent = known ? labels[key] : (key ? key : "상태 없음")', JS)

    def test_result_text_comes_from_server_status_only(self):
        self.assertIn("서버가 상태를 보고하지 않았습니다", JS)
        self.assertNotIn("성공적으로 적용되었습니다", JS)
        self.assertNotIn("정상 반영되었습니다", JS)


class SaveVersusDeployTests(unittest.TestCase):
    def test_change_statuses_match_the_store(self):
        for status in ("draft", "approved", "applying", "saved_local",
                       "recovery_required", "recovered"):
            self.assertIn(status + ":", JS)

    def test_saved_local_is_never_called_live(self):
        self.assertIn('saved_local: "로컬 파일 저장됨"', JS)
        self.assertIn("로컬 파일에 저장되었습니다. 운영 환경 반영이 아닙니다.", JS)

    def test_apply_button_is_labelled_as_local_save(self):
        self.assertIn('label: "로컬 저장 (apply)"', JS)
        self.assertIn("로컬 파일까지만 반영합니다. 운영 환경은 변경되지 않습니다.", JS)

    def test_deploy_requires_live_enabled_and_live_writes_and_saved_local(self):
        self.assertIn("!session.liveEnabled || !session.liveWrites", JS)
        self.assertIn('status === "saved_local"', JS)
        self.assertIn('label: "운영 반영"', JS)

    def test_blocked_deploy_explains_startup_permission(self):
        self.assertIn("라이브 기동 권한으로 서버를 다시 시작해야 합니다", JS)
        self.assertIn("쓰기(운영 반영)가 서버 시작 옵션으로 비활성 상태입니다", JS)

    def test_live_status_values_are_server_reported_only(self):
        for status in ("verified", "partial", "published_pending", "failed",
                       "requires_redeploy", "not_applied"):
            self.assertIn(status + ":", JS)
        self.assertIn("서버가 live_status를 보고하지 않았습니다", JS)
        self.assertIn("운영 반영 보고 없음", JS)

    def test_partial_live_status_is_neither_success_nor_failure(self):
        """apply_config 는 부분 증거를 모아 verified 를 주장하지 않는다. UI도 경고 톤으로만 표시한다."""
        self.assertIn('partial: "일부만 확인됨"', JS)
        self.assertIn("partial: \"warn\"", JS)

    def test_published_pending_is_not_painted_as_success(self):
        """스크립트 발행만 끝난 상태. 운영 반영은 아직 아니므로 ok 톤을 쓰지 않는다."""
        self.assertIn('published_pending: "발행됨·반영 대기"', JS)
        self.assertIn('published_pending: "work"', JS)
        self.assertIn("아직 반영되지 않은 상태다. 성공(ok)으로 칠하지 않는다", JS)

    def test_deployment_banner_distinguishes_three_modes(self):
        self.assertIn('data-live="off"', CSS.replace("[", "[").replace("]", "]") or CSS)
        self.assertIn('bar.setAttribute("data-live", mode)', JS)
        self.assertIn("로컬 / 라이브 미연결", JS)
        self.assertIn("라이브 조회만 연결됨", JS)
        self.assertIn("라이브 쓰기 활성", JS)


class PlanAndSafetyTests(unittest.TestCase):
    def test_plan_reports_live_support_and_redeploy(self):
        self.assertIn('"live_supported"', JS)
        self.assertIn('"requires_redeploy"', JS)
        self.assertIn("저장만으로는 효력이 없습니다", JS)

    def test_tls_fields_match_the_server_shape(self):
        for key in ("proven_server_verified", "mode", "enforced_by",
                    "insecure_ack", "live_verification_required"):
            self.assertIn(key, JS)

    def test_tls_warning_is_driven_by_proven_server_verified(self):
        self.assertIn("tls.proven_server_verified !== true", JS)
        self.assertIn("서버 인증서 검증이 증명되지 않았습니다", JS)

    def test_no_legacy_tls_assumptions(self):
        self.assertNotIn("tls.enabled", JS)
        self.assertNotIn("tls.verify ", JS)


class PolicyGuardTests(unittest.TestCase):
    def test_only_allowed_modes_are_offered(self):
        self.assertIn("asArray(policy.allowed_modes)", JS)
        self.assertIn("서버가 허용 모드를 보고하지 않아 변경할 수 없습니다.", JS)

    def test_unimplemented_or_locked_actions_cannot_be_escalated(self):
        block = JS[JS.index("function policyEditable("):JS.index("function filterPolicyEngine(")]
        self.assertIn("policy.implemented === true", block)
        self.assertIn("asArray(policy.allowed_modes).length > 0", block)
        self.assertIn('!policy.locked_reason || policy.locked_reason === "mandatory_approval"', block)
        self.assertIn("var locked = !policyEditable(policy);", JS)
        self.assertIn("if (locked || !canDraft())", JS)
        self.assertIn("locked_reason", JS)
        self.assertIn("구현되지 않은 조치는 모드를 올릴 수 없습니다.", JS)

    def test_capability_modes_do_not_widen_a_policy(self):
        block = JS[JS.index("function renderPolicies("):]
        block = block[:block.index("function renderExecutions(")]
        self.assertIn("실제 선택 가능 범위는 각 조치의 허용 모드만 따릅니다", block)
        self.assertNotIn("allowedModes = optionList", block)


class PermissionTests(unittest.TestCase):
    def test_four_roles_are_recognised(self):
        self.assertIn('viewer: "조회자"', JS)
        self.assertIn('editor: "편집자"', JS)
        self.assertIn('approver: "승인자"', JS)
        self.assertIn('admin: "관리자"', JS)

    def test_draft_approve_apply_capabilities(self):
        self.assertIn('function canDraft() { return role() === "editor" || role() === "admin"; }', JS)
        self.assertIn('function canApprove() { return role() === "approver" || role() === "admin"; }', JS)
        self.assertIn('function canApply() { return role() === "admin"; }', JS)

    def test_viewer_sees_readonly_notices_instead_of_forms(self):
        for marker in ("targets-readonly", "intervals-readonly", "scripts-readonly",
                       "settings-readonly", "connections-readonly"):
            self.assertIn(marker, HTML)
            self.assertIn(marker, JS)

    def test_server_remains_the_authority(self):
        self.assertIn("권한 판정은 모두 서버가 수행합니다", HTML)


class ApprovalPanelTests(unittest.TestCase):
    def test_execution_approval_panel_is_separate_from_change_approval(self):
        self.assertIn('id="approvals-panel"', HTML)
        self.assertIn("구성 변경 승인과는 별개입니다", HTML)

    def test_endpoint_comes_from_the_server_only(self):
        self.assertIn("return safeApiPath(executions.approvals_endpoint);", JS)
        self.assertIn("state.executions.approvals_endpoint 를 보고하지 않았습니다", JS)
        self.assertIn("콘솔은 승인 큐 경로를 추측하지 않으므로", JS)

    def test_no_hardcoded_approval_endpoint(self):
        self.assertNotIn("/api/execution-approvals", JS)
        self.assertNotIn("approvals_url", JS)

    def test_approve_and_deny_urls_must_be_server_provided(self):
        self.assertIn("safeApiPath(item.approve_url)", JS)
        self.assertIn("safeApiPath(item.deny_url)", JS)
        self.assertIn("라이브 쓰기가 활성화되고 요청이 승인 가능 상태일 때만 경로가 내려옵니다.", JS)

    def test_approvable_flag_gates_the_buttons(self):
        self.assertIn("if (item.approvable !== true) {", JS)
        self.assertIn("승인 가능(approvable) 상태로 보고하지 않았습니다", JS)

    def test_request_id_has_a_visible_fallback(self):
        self.assertIn("item.request_id !== undefined", JS)
        self.assertIn("요청 ID 미보고", JS)
        self.assertIn('kvRow(kv, "요청 ID", requestId)', JS)

    def test_blockers_and_expiry_are_shown(self):
        self.assertIn("asArray(item.blockers)", JS)
        self.assertIn("승인 차단 사유", JS)
        self.assertIn('kvRow(kv, "만료 시각", stamp(item.expires_at))', JS)
        self.assertIn('kvRow(kv, "파라미터 해시", dash(item.params_hash))', JS)

    def test_approval_body_binds_expected_hash_action_target(self):
        self.assertIn("expected_params_hash: item.params_hash", JS)
        self.assertIn("expected_action: item.action", JS)
        self.assertIn("expected_target: item.target", JS)
        self.assertIn("api.post(approveUrl, binding(reason))", JS)
        self.assertIn("api.post(denyUrl, binding(reason))", JS)

    def test_missing_binding_fields_block_approval(self):
        self.assertIn("params_hash·action·target 중 일부가 보고되지 않아", JS)
        self.assertIn("오래된 요청을 잘못 승인하지 않도록", JS)

    def test_approval_shows_exact_target_and_action(self):
        self.assertIn('var label = "대상 " + item.target + " / 조치 " + item.action', JS)
        self.assertIn('+ " / 파라미터 " + item.params_hash', JS)

    def test_missing_summary_warns_instead_of_inventing_one(self):
        self.assertIn("요약 없이 승인하지 마세요", JS)
        self.assertIn("item.summary || item.reason || item.evidence_summary", JS)

    def test_approval_path_is_validated_before_use(self):
        self.assertIn('value.indexOf("//") >= 0', JS)
        self.assertIn('if (decoded.indexOf("..") >= 0) { return ""; }', JS)


class LinkSafetyTests(unittest.TestCase):
    def test_only_http_and_https_urls_become_links(self):
        self.assertIn('if (parsed.protocol !== "http:" && parsed.protocol !== "https:") { return null; }', JS)
        self.assertIn('/^https?:\\/\\/[^\\s]+$/i', JS)

    def test_rejected_urls_are_rendered_as_inert_text(self):
        self.assertIn('el("span", "link link--inert"', JS)
        self.assertIn("링크로 열 수 없는 값입니다", JS)

    def test_external_links_are_isolated(self):
        self.assertIn('anchor.target = "_blank"', JS)
        self.assertIn('anchor.rel = "noopener noreferrer"', JS)

    def test_referrer_policy_is_declared(self):
        self.assertIn('name="referrer" content="same-origin"', HTML)


class RecoveryTests(unittest.TestCase):
    def test_revision_conflict_triggers_a_reload(self):
        self.assertIn("if (error.status === 409) { reload(); }", JS)
        self.assertIn("기준 리비전이 맞지 않습니다", JS)

    def test_state_failure_after_login_is_surfaced_on_the_login_pane(self):
        self.assertIn("로그인은 성공했지만 서버 상태를 읽지 못했습니다", JS)
        self.assertIn('show($("login-retry"), true)', JS)
        self.assertIn('id="login-retry"', HTML)

    def test_state_failure_on_boot_shows_a_recoverable_view(self):
        self.assertIn("세션은 유효하지만 서버 상태를 읽지 못했습니다", JS)
        self.assertIn('id="boot-retry"', HTML)
        self.assertIn("function toBootError(", JS)

    def test_network_failure_has_a_plain_korean_message(self):
        self.assertIn("서버에 연결할 수 없습니다", JS)

    def test_non_json_response_is_rejected_not_guessed(self):
        self.assertIn('"bad_response"', JS)


class DiffTests(unittest.TestCase):
    def test_diff_supports_the_server_array_shape(self):
        self.assertIn("typeof item.path === \"string\" ? item.path : \"\"", JS)
        self.assertIn("typeof item.text === \"string\" ? item.text : \"\"", JS)

    def test_diff_lines_are_classified_without_markup(self):
        self.assertIn("diff__ln--add", JS)
        self.assertIn("diff__ln--del", JS)
        self.assertIn("diff__ln--meta", JS)
        self.assertIn("row.textContent = line", JS)

    def test_empty_diff_is_reported_honestly(self):
        self.assertIn("서버가 보고한 차이가 없습니다.", JS)


class DiagnosisNotesTests(unittest.TestCase):
    def test_notes_are_rendered_for_every_record(self):
        self.assertIn("renderDiagnosisNotes(node, result.notes)", JS)
        self.assertIn('el("ul", "diagnosis-notes")', JS)
        self.assertIn('el("li", "diagnosis-notes__item", text)', JS)

    def test_notes_are_text_only_and_capped(self):
        self.assertIn("var DIAGNOSIS_NOTE_MAX = 20;", JS)
        self.assertIn("var DIAGNOSIS_NOTE_LEN = 500;", JS)
        notes = JS.split("function renderDiagnosisNotes", 1)[1].split("\n  }", 1)[0]
        self.assertIsNone(re.search(r"innerHTML|outerHTML|insertAdjacentHTML", notes))
        self.assertIsNone(re.search(r"innerHTML|outerHTML|insertAdjacentHTML",
                                    JS.split("function diagnosisAnswerText", 1)[1].split("\n  }", 1)[0]))

    def test_missing_answer_states_that_no_data_is_not_healthy(self):
        self.assertIn("diagnosisAnswerText(result)", JS)
        self.assertIn("AI 요약을 호출하지 않았습니다", JS)
        self.assertEqual(JS.count("데이터 없음은 정상이라는 뜻이 아니므로"), 2)

    def test_no_ai_statuses_are_listed_explicitly(self):
        self.assertIn("var DIAGNOSIS_NO_AI_STATUS = {", JS)
        gate = JS.split("var DIAGNOSIS_NO_AI_STATUS = {", 1)[1].split("};", 1)[0]
        for status in ("down", "stale", "missing", "ambiguous_series", "insufficient_evidence"):
            self.assertIn(status + ": true", gate)

    def test_notes_have_styles(self):
        self.assertIn(".diagnosis-notes {", CSS)
        self.assertIn(".diagnosis-notes__item {", CSS)


class DesignTokenTests(unittest.TestCase):
    def test_ink_navy_sidebar_warm_surface_and_teal_accent(self):
        self.assertIn("--ink-800: oklch(", CSS)
        self.assertIn("--paper: oklch(", CSS)
        self.assertIn("--teal-600: oklch(", CSS)
        self.assertIn(".sidenav {", CSS)
        self.assertIn("background: var(--ink-800);", CSS)

    def test_no_pure_black_or_white(self):
        self.assertNotIn("#000", CSS)
        self.assertNotIn("#fff", CSS)
        self.assertNotIn("#ffffff", CSS)

    def test_generic_ai_fonts_are_not_used(self):
        for banned in ("Inter", "Roboto", "Open Sans", "Arial"):
            self.assertNotIn(banned, CSS)

    def test_numeric_columns_use_tabular_figures(self):
        self.assertIn("font-variant-numeric: tabular-nums", CSS)

    def test_tables_and_forms_rather_than_card_grids(self):
        self.assertIn(".table thead th", CSS)
        self.assertGreaterEqual(HTML.count("<form"), 6)
        self.assertNotIn("card-grid", CSS)


class SettingsCatalogTests(unittest.TestCase):
    """settings.catalog 의 실제 타입 이름(bool/int/enum/csv/tier_set/locked)을 그대로 받는다."""

    def test_server_type_names_are_normalized_not_assumed(self):
        self.assertIn('if (raw === "bool" || raw === "boolean") { return "boolean"; }', JS)
        self.assertIn('if (raw === "int" || raw === "integer") { return "integer"; }', JS)
        self.assertIn('if (raw === "locked") { return "locked"; }', JS)

    def test_collection_types_use_a_multi_select(self):
        self.assertIn('raw === "tier_set" || raw === "engine_set" || raw === "csv"', JS)
        self.assertIn("control.multiple = true;", JS)

    def test_set_values_accept_array_or_comma_string(self):
        self.assertIn("function settingSet(value)", JS)
        self.assertIn('else if (typeof value === "string") { items = value.split(","); }', JS)

    def test_reselecting_the_same_set_is_not_counted_as_a_change(self):
        self.assertIn("function sameSetting(type, next, before)", JS)
        self.assertIn("같은 집합을 다시 고른 것을 변경으로 세지 않는다", JS)

    def test_locked_rows_never_show_object_object(self):
        self.assertIn("(복합 값 - 콘솔에서 편집하지 않습니다)", JS)
        self.assertNotIn("[object Object]", JS)

    def test_noneditable_reason_is_shown_to_the_operator(self):
        self.assertIn("편집 불가 이유: ", JS)

    def test_multi_select_usage_is_explained(self):
        self.assertIn("Ctrl(또는 Cmd) 키로 여러 항목을 선택합니다", JS)

    def test_multi_select_has_its_own_style(self):
        self.assertIn("select[multiple]", CSS)

    def test_long_setting_keys_cannot_overflow_a_narrow_viewport(self):
        """설정 키는 공백이 없고 길다. 390px 폭에서 가로 스크롤을 만들지 않아야 한다."""
        for block in (".setting__key", ".setting__bounds", ".setting__desc",
                      ".setting__hint", ".setting__lockreason", ".changed-note", ".tag"):
            start = CSS.index(block + " {") if (block + " {") in CSS else CSS.index(block + ",")
            self.assertIn("overflow-wrap: anywhere", CSS[start:start + 400],
                          "%s 에 줄바꿈 기회가 없습니다" % block)

    def test_setting_grid_children_can_shrink_below_their_content(self):
        self.assertIn(".setting__body > *, .setting__control > * { min-width: 0; max-width: 100%; }", CSS)
        self.assertIn(".setting__head { flex-direction: column; align-items: flex-start; }", CSS)

    def test_narrow_viewport_controls_use_the_full_column(self):
        self.assertIn("@media (max-width: 480px)", CSS)
        self.assertIn('.setting__control select, .setting__control input[type="text"]', CSS)


class ApprovalPathEncodingTests(unittest.TestCase):
    """서버는 request_id 를 quote(id, safe="") 로 인코딩한다."""

    def test_percent_escapes_are_allowed_in_api_paths(self):
        self.assertIn('quote(id, safe="")', JS)
        self.assertIn('/^\\/api\\/[A-Za-z0-9._~%\\-\\/]*$/', JS)

    def test_malformed_escapes_are_rejected(self):
        self.assertIn('if (/%(?![0-9A-Fa-f]{2})/.test(value)) { return ""; }', JS)

    def test_each_segment_is_decoded_and_checked_for_separators(self):
        self.assertIn("decoded = decodeURIComponent(segments[i]);", JS)
        self.assertIn('if (decoded.indexOf("..") >= 0) { return ""; }', JS)
        self.assertIn('if (decoded.indexOf("/") >= 0 || decoded.indexOf("\\\\") >= 0) { return ""; }', JS)

    def test_same_origin_api_prefix_is_still_required(self):
        self.assertIn('if (value.slice(0, 5) !== "/api/") { return ""; }', JS)


if __name__ == "__main__":
    unittest.main()
