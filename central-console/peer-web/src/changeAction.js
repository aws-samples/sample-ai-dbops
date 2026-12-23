import { t } from "./i18n.js";
// 변경 수명주기(approve/apply/deploy/rollback) 요청을 보내고, 게이트웨이 시간 초과로 응답을 못 받아도
// 서버의 실제 상태를 다시 조회해 화면에 보여 준다. 운영 반영(deploy)은 60초를 넘길 수 있어
// CloudFront/ALB 가 504 를 돌려줘도 서버에서는 계속 실행된다. 이때 실패로 표시하지 않는다.
const GATEWAY_STATUSES = new Set([502, 503, 504]);
// 응답을 받지 못한 경우: 상태 없음(fetch 예외), 0(통합 셸 ApiError 연결 끊김), 게이트웨이 오류.
const UNANSWERED = status => status === undefined || status === 0 || GATEWAY_STATUSES.has(status);
const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
export const RECOVERED_NOTICE = t("응답이 늦어 서버의 최신 상태를 다시 조회했습니다. 아래 결과를 확인하세요.");
export const UNCONFIRMED = t("응답을 받지 못했고, 다시 조회한 변경에서도 이 동작이 반영된 흔적을 찾지 못했습니다. 새로고침해 상태를 확인한 뒤 필요하면 다시 시도하세요.");
export const STILL_RUNNING = t("운영 반영이 아직 진행 중이거나 상태를 확인하지 못했습니다. 실패로 단정하지 말고 잠시 뒤 새로고침해 결과를 확인하세요.");

// 다시 조회한 변경에 이번 동작이 반영됐는지(done/running/none). previous(화면에 있던 변경)가 있으면 시각 필드가 새로 바뀌었는지로 판단한다.
function progress(action, previous, current) {
  const changed = field => Boolean(current[field]) && current[field] !== previous?.[field];
  // 서버가 상태를 바꿨다면(예: apply 의 recovery_required) 성공 여부와 무관하게 서버 판정을 그대로 보여 준다.
  const moved = Boolean(previous?.status) && Boolean(current.status) && current.status !== previous.status;
  if (action === "approve") return changed("approved_at") || moved ? "done" : "none";
  if (action === "apply") {
    if (current.status === "applying") return "running"; // 서버가 파일 적용 중: 확정(saved_local/recovery_required)까지 따라간다.
    return changed("applied_at") || moved || (!previous && current.status === "saved_local") ? "done" : "none";
  }
  if (action === "deploy") {
    const started = previous ? changed("deploy_started_at") : Boolean(current.deploy_started_at || current.deploy_result);
    if (current.live_status === "deploying" || (started && !current.deploy_finished_at && !current.deploy_result)) return "running";
    return started ? "done" : "none";
  }
  return "none"; // rollback 은 새 초안을 만들어 원래 변경으로는 확인할 수 없다.
}

function unconfirmed(error, change) {
  const detail = error?.message ? t(" (처음 받은 응답: {0})", [error.message]) : "";
  return Object.assign(new Error(UNCONFIRMED + detail), { status: error?.status, code: error?.code, cause: error, change });
}

export async function performChangeAction(api, id, action, reason, { sleep = wait, intervalMs = 5000, maxWaitMs = 600000, confirmWaitMs = 30000, previous = null } = {}) {
  try {
    const data = await api(`/api/changes/${id}/${action}`, { method: "POST", body: JSON.stringify({ reason }) });
    return { change: data.change, notice: "" };
  } catch (error) {
    // 서버가 판정한 오류(4xx, 500)는 그대로 보여 준다. 응답을 받지 못한 경우만 상태를 다시 조회한다.
    if (!UNANSWERED(error?.status)) throw error;
    if (action === "rollback") throw unconfirmed(error);
    let current = null, state = "none";
    for (let waited = 0; ; waited += intervalMs) {
      let read = null;
      try { read = (await api(`/api/changes/${id}`)).change || null; } catch { read = null; }
      // 조회가 잠깐 실패해도 이미 본 상태(예: 운영 반영 진행 중)는 잊지 않는다.
      if (read) { current = read; state = progress(action, previous, current); }
      if (state === "done") return { change: current, notice: RECOVERED_NOTICE };
      // 반영 흔적이 없으면 짧게만 기다린다. 운영 반영이 진행 중이면 maxWaitMs 까지 따라간다.
      const limit = state === "running" ? maxWaitMs : Math.min(confirmWaitMs, maxWaitMs);
      if (waited >= limit) break;
      await sleep(intervalMs);
    }
    if (state === "running") {
      const pending = new Error(STILL_RUNNING);
      pending.status = error?.status;
      pending.change = current;
      throw pending;
    }
    throw unconfirmed(error, current);
  }
}
