/* DBOps 중앙 콘솔 - 바닐라 JS 클라이언트.
   규칙 1: 서버에서 받은 문자열은 절대 innerHTML로 넣지 않는다. 모든 삽입은 textContent.
   규칙 2: 서버가 보고하지 않은 수치/상태/성공을 콘솔이 만들어내지 않는다.
   규칙 3: 로컬 저장(saved_local)과 운영 반영(deploy)은 끝까지 다른 것으로 표시한다. */
(function () {
  "use strict";

  /* ---------- DOM 유틸 ---------- */

  function $(id) { return document.getElementById(id); }

  function el(tag, cls, txt) {
    var node = document.createElement(tag);
    if (cls) { node.className = cls; }
    if (txt !== undefined && txt !== null) { node.textContent = String(txt); }
    return node;
  }

  function clear(node) {
    while (node && node.firstChild) { node.removeChild(node.firstChild); }
    return node;
  }

  function show(node, visible) {
    if (!node) { return; }
    if (visible) { node.removeAttribute("hidden"); } else { node.setAttribute("hidden", ""); }
  }

  /* 비어 있으면 '-'. 숫자 0과 false는 유효한 값으로 취급한다. */
  function dash(value) {
    if (value === 0) { return "0"; }
    if (value === false) { return "false"; }
    if (value === null || value === undefined || value === "") { return "-"; }
    return String(value);
  }

  function isObj(value) {
    return value !== null && typeof value === "object" && !Array.isArray(value);
  }

  function asArray(value) { return Array.isArray(value) ? value : []; }

  /* http/https 절대 URL만 링크가 된다. javascript:, data: 등은 링크로 만들지 않는다. */
  function safeUrl(value) {
    if (typeof value !== "string") { return null; }
    var trimmed = value.trim();
    if (!/^https?:\/\/[^\s]+$/i.test(trimmed)) { return null; }
    try {
      var parsed = new URL(trimmed);
      if (parsed.protocol !== "http:" && parsed.protocol !== "https:") { return null; }
      return parsed.href;
    } catch (e) { return null; }
  }

  /* 서버가 준 같은 출처 API 경로만 허용한다. 콘솔이 경로를 조립하지 않는다.
     서버는 식별자를 quote(id, safe="") 로 인코딩하므로 ':' '#' '@' 가 %3A %23 %40 으로 내려온다.
     따라서 %XX 이스케이프를 허용하되, 세그먼트를 하나씩 디코딩해서
     경로 구분자(/ \\)나 상위 경로(.. )가 되는 값은 거부한다. */
  function safeApiPath(value) {
    if (typeof value !== "string" || value === "") { return ""; }
    if (value.indexOf("\\") >= 0 || value.indexOf("//") >= 0) { return ""; }
    if (value.slice(0, 5) !== "/api/") { return ""; }
    if (!/^\/api\/[A-Za-z0-9._~%\-\/]*$/.test(value)) { return ""; }
    if (/%(?![0-9A-Fa-f]{2})/.test(value)) { return ""; }
    var segments = value.slice(1).split("/");
    for (var i = 0; i < segments.length; i += 1) {
      var decoded;
      try { decoded = decodeURIComponent(segments[i]); } catch (e) { return ""; }
      if (decoded.indexOf("..") >= 0) { return ""; }
      if (decoded.indexOf("/") >= 0 || decoded.indexOf("\\") >= 0) { return ""; }
      if (/[\u0000-\u001f\u007f]/.test(decoded)) { return ""; }
    }
    return value;
  }

  function linkOrText(label, url) {
    var href = safeUrl(url);
    var caption = dash(label === undefined || label === null || label === "" ? url : label);
    if (!href) {
      var plain = el("span", "link link--inert", caption);
      plain.title = "링크로 열 수 없는 값입니다";
      return plain;
    }
    var anchor = el("a", "link", caption);
    anchor.href = href;
    anchor.target = "_blank";
    anchor.rel = "noopener noreferrer";
    return anchor;
  }

  function stamp(value) {
    if (value === null || value === undefined || value === "") { return "-"; }
    return String(value);
  }

  /* ---------- 상태 라벨 ---------- */

  var EXEC_STATUS = {
    received: "접수됨",
    analyzing: "분석 중",
    awaiting_approval: "승인 대기",
    approved_waiting_execution: "승인 완료·실행 대기",
    executing: "실행 중",
    verifying: "검증 중",
    completed: "완료",
    failed: "실패",
    unknown: "알 수 없음"
  };

  var EXEC_TONE = {
    received: "neutral", analyzing: "work", awaiting_approval: "warn",
    approved_waiting_execution: "warn", executing: "work", verifying: "work",
    completed: "ok", failed: "bad", unknown: "neutral"
  };

  var CHANGE_STATUS = {
    draft: "초안",
    approved: "승인됨",
    applying: "적용 중",
    saved_local: "로컬 파일 저장됨",
    recovery_required: "복구 필요",
    recovered: "복구됨"
  };

  var CHANGE_TONE = {
    draft: "neutral", approved: "work", applying: "work",
    saved_local: "ok", recovery_required: "bad", recovered: "warn"
  };

  /* 운영 반영 결과. saved_local에서 추론하지 않고 서버가 보고한 값만 쓴다. */
  var LIVE_STATUS = {
    verified: "운영 반영 확인됨",
    partial: "일부만 확인됨",
    published_pending: "발행됨·반영 대기",
    failed: "운영 반영 실패",
    requires_redeploy: "재배포 필요",
    not_applied: "운영 미반영"
  };

  /* published_pending 은 아직 반영되지 않은 상태다. 성공(ok)으로 칠하지 않는다. */
  var LIVE_TONE = {
    verified: "ok", partial: "warn", published_pending: "work", failed: "bad",
    requires_redeploy: "warn", not_applied: "neutral"
  };

  var DATA_STATUS = {
    ok: "정상", partial: "부분 수집", unavailable: "데이터 없음", error: "수집 오류",
    stale: "오래된 값", disabled: "비활성", unknown: "알 수 없음"
  };

  var MODE_LABEL = { report_only: "보고만", approval: "승인 후 실행", auto: "자동 실행" };
  var MODE_TONE = { report_only: "neutral", approval: "warn", auto: "bad" };

  /* 알 수 없는 상태값은 숨기지 않고 원문 그대로 보여준다. */
  function chip(rawStatus, labels, tones) {
    var key = typeof rawStatus === "string" ? rawStatus : "";
    var known = Object.prototype.hasOwnProperty.call(labels, key);
    var tone = known && tones ? tones[key] : "unknown";
    var node = el("span", "chip chip--" + (tone || "neutral"));
    node.textContent = known ? labels[key] : (key ? key : "상태 없음");
    if (!known) {
      node.classList.add("chip--undefined");
      node.title = "서버가 보낸 미정의 상태값입니다";
    }
    return node;
  }

  /* ---------- API ---------- */

  function ApiError(code, message, status) {
    this.name = "ApiError";
    this.code = code || "unknown";
    this.message = message || "요청을 처리할 수 없습니다.";
    this.status = status || 0;
  }
  ApiError.prototype = Object.create(Error.prototype);

  function httpMessage(status) {
    if (status === 401) { return "세션이 만료되었습니다. 다시 로그인하세요."; }
    if (status === 403) { return "이 작업을 수행할 권한이 없습니다."; }
    if (status === 409) { return "다른 변경이 먼저 반영되어 기준 리비전이 맞지 않습니다."; }
    if (status === 400) { return "입력값을 서버가 거부했습니다."; }
    if (status === 404) { return "대상을 찾을 수 없습니다."; }
    if (status >= 500) { return "서버 내부 오류입니다. 서버 로그를 확인하세요."; }
    return "요청이 실패했습니다 (HTTP " + status + ")."; 
  }

  var session = { user: null, csrf: "", liveEnabled: false, liveWrites: false };

  function request(method, path, body) {
    var init = {
      method: method,
      credentials: "same-origin",
      cache: "no-store",
      headers: { Accept: "application/json" }
    };
    if (body !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(body);
    }
    if (method !== "GET" && path !== "/api/login") {
      if (!session.csrf) {
        return Promise.reject(new ApiError("csrf_missing", "CSRF 토큰이 없습니다. 다시 로그인하세요.", 0));
      }
      init.headers["X-CSRF-Token"] = session.csrf;
    }
    return fetch(path, init).then(function (res) {
      var type = res.headers.get("content-type") || "";
      var parse = type.indexOf("application/json") >= 0
        ? res.json().catch(function () { return null; })
        : Promise.resolve(null);
      return parse.then(function (data) {
        if (!res.ok) {
          var detail = isObj(data) && isObj(data.error) ? data.error : null;
          throw new ApiError(
            detail && typeof detail.code === "string" ? detail.code : String(res.status),
            detail && typeof detail.message === "string" ? detail.message : httpMessage(res.status),
            res.status
          );
        }
        if (!isObj(data)) {
          throw new ApiError("bad_response", "서버 응답을 JSON으로 해석할 수 없습니다.", res.status);
        }
        return data;
      });
    }, function () {
      throw new ApiError("network", "서버에 연결할 수 없습니다. 콘솔 서버가 실행 중인지 확인하세요.", 0);
    });
  }

  function changePath(id, suffix) {
    return "/api/changes/" + encodeURIComponent(String(id)) + suffix;
  }

  var api = {
    session: function () { return request("GET", "/api/session"); },
    login: function (body) { return request("POST", "/api/login", body); },
    logout: function () { return request("POST", "/api/logout", {}); },
    state: function () { return request("GET", "/api/state"); },
    refresh: function (reason) { return request("POST", "/api/refresh", { reason: reason }); },
    draft: function (body) { return request("POST", "/api/changes", body); },
    approve: function (id, reason) { return request("POST", changePath(id, "/approve"), { reason: reason }); },
    apply: function (id, reason) { return request("POST", changePath(id, "/apply"), { reason: reason }); },
    deploy: function (id, reason) { return request("POST", changePath(id, "/deploy"), { reason: reason }); },
    rollback: function (id, reason, baseRevision) {
      return request("POST", changePath(id, "/rollback"), { reason: reason, base_revision: baseRevision });
    },
    post: function (path, body) { return request("POST", path, body); },
    get: function (path) { return request("GET", path); }
  };

  /* ---------- 권한 (서버가 최종 판정, UI는 노출만 제한) ---------- */

  var ROLE_LABEL = { viewer: "조회자", editor: "편집자", approver: "승인자", admin: "관리자" };

  function role() { return session.user && session.user.role ? String(session.user.role) : ""; }
  function canDraft() { return role() === "editor" || role() === "admin"; }
  function canApprove() { return role() === "approver" || role() === "admin"; }
  function canApply() { return role() === "admin"; }
  function canRefresh() { return role() === "editor" || role() === "approver" || role() === "admin"; }

  /* ---------- 공통 블록 ---------- */

  function note(text, tone) {
    return el("p", "notice" + (tone ? " notice--" + tone : ""), text);
  }

  function emptyState(title, hint) {
    var box = el("div", "empty");
    box.appendChild(el("p", "empty__title", title));
    if (hint) { box.appendChild(el("p", "empty__hint", hint)); }
    return box;
  }

  /* 데이터가 없을 때 0을 만들지 않고 사유와 보고 시각을 보여준다. */
  function unavailableBlock(statusValue, updatedAt, hint) {
    var box = el("div", "unavail");
    var head = el("p", "unavail__head");
    head.appendChild(el("span", "unavail__label", "데이터 없음"));
    head.appendChild(chip(statusValue, DATA_STATUS, null));
    box.appendChild(head);
    box.appendChild(el("p", "unavail__meta", "서버 보고 시각: " + stamp(updatedAt)));
    box.appendChild(el("p", "unavail__hint", hint
      || "서버가 값을 보고하지 않았습니다. 수집기 상태를 확인하세요. 콘솔은 추정값을 표시하지 않습니다."));
    return box;
  }

  function buildTable(columns, rows) {
    var wrap = el("div", "tablewrap");
    wrap.setAttribute("tabindex", "0");
    wrap.setAttribute("role", "region");
    var table = el("table", "table");
    var thead = el("thead");
    var hrow = el("tr");
    columns.forEach(function (col) {
      var th = el("th", col.align === "right" ? "is-right" : null, col.label);
      th.scope = "col";
      hrow.appendChild(th);
    });
    thead.appendChild(hrow);
    table.appendChild(thead);
    var tbody = el("tbody");
    rows.forEach(function (row) {
      var tr = el("tr");
      columns.forEach(function (col) {
        var cell = el(col.header ? "th" : "td");
        if (col.header) { cell.scope = "row"; }
        var cls = [];
        if (col.align === "right") { cls.push("is-right"); }
        if (col.mono) { cls.push("is-mono"); }
        if (cls.length) { cell.className = cls.join(" "); }
        var produced = col.render ? col.render(row) : dash(row[col.key]);
        if (produced instanceof Node) { cell.appendChild(produced); }
        else { cell.textContent = dash(produced); }
        tr.appendChild(cell);
      });
      tbody.appendChild(tr);
    });
    table.appendChild(tbody);
    wrap.appendChild(table);
    return wrap;
  }

  function kvRow(list, label, value) {
    list.appendChild(el("dt", null, label));
    var dd = el("dd");
    if (value instanceof Node) { dd.appendChild(value); } else { dd.textContent = dash(value); }
    list.appendChild(dd);
  }

  function errorText(error) {
    if (error && error.code && error.message) { return error.message + " (" + error.code + ")"; }
    if (error && error.message) { return String(error.message); }
    return "알 수 없는 오류가 발생했습니다.";
  }

  /* 사유 입력 + 2단계 인라인 확인. 모달을 쓰지 않는다. */
  function actionRow(options) {
    var form = el("form", "inline-action");
    form.noValidate = true;
    var uid = "act-" + Math.random().toString(36).slice(2, 10);

    var field = el("div", "field field--inline");
    var label = el("label", null, "사유");
    label.htmlFor = uid;
    var input = el("input");
    input.type = "text";
    input.id = uid;
    input.required = true;
    input.placeholder = "감사 기록에 남습니다";
    field.appendChild(label);
    field.appendChild(input);
    form.appendChild(field);

    if (options.summary) {
      var summaryNode = el("p", "inline-action__summary", options.summary);
      summaryNode.id = uid + "-sum";
      input.setAttribute("aria-describedby", summaryNode.id);
      form.appendChild(summaryNode);
    }

    var submit = el("button", "btn " + (options.tone === "danger" ? "btn--danger" : "btn--primary"), options.label);
    submit.type = "submit";
    var confirmText = el("span", "inline-action__confirm", "");
    show(confirmText, false);
    form.appendChild(submit);
    form.appendChild(confirmText);

    var msg = el("p", "msg");
    msg.setAttribute("role", "alert");
    show(msg, false);
    form.appendChild(msg);

    var armed = false;
    function disarm() {
      armed = false;
      submit.textContent = options.label;
      submit.classList.remove("btn--armed");
      show(confirmText, false);
    }

    form.addEventListener("submit", function (event) {
      event.preventDefault();
      var reason = input.value.trim();
      if (!reason) {
        show(msg, true);
        msg.className = "msg msg--error";
        msg.textContent = "사유를 입력해야 실행할 수 있습니다.";
        input.focus();
        return;
      }
      if (options.confirm && !armed) {
        armed = true;
        submit.textContent = "한 번 더 눌러 실행";
        submit.classList.add("btn--armed");
        confirmText.textContent = options.confirm;
        show(confirmText, true);
        return;
      }
      disarm();
      show(msg, true);
      msg.className = "msg msg--busy";
      msg.textContent = "서버 처리 중…";
      submit.disabled = true;
      options.run(reason).then(function (text) {
        submit.disabled = false;
        msg.className = "msg msg--ok";
        msg.textContent = text || "서버가 요청을 처리했습니다.";
        input.value = "";
      }, function (error) {
        submit.disabled = false;
        msg.className = "msg msg--error";
        msg.textContent = errorText(error);
      });
    });
    input.addEventListener("input", disarm);
    return form;
  }

  /* ---------- diff: 서버는 [{path,text}] 배열을 준다 ---------- */

  function renderDiff(container, diff) {
    clear(container);
    var entries = [];
    if (typeof diff === "string") {
      entries.push({ path: "", text: diff });
    } else if (Array.isArray(diff)) {
      diff.forEach(function (item) {
        if (typeof item === "string") { entries.push({ path: "", text: item }); }
        else if (isObj(item)) {
          entries.push({
            path: typeof item.path === "string" ? item.path : "",
            text: typeof item.text === "string" ? item.text : ""
          });
        }
      });
    }
    entries = entries.filter(function (entry) { return entry.text !== "" || entry.path !== ""; });
    if (!entries.length) {
      container.appendChild(el("p", "diff-none", "서버가 보고한 차이가 없습니다."));
      return container;
    }
    entries.forEach(function (entry) {
      var block = el("div", "diffblock");
      block.appendChild(el("p", "diffblock__path", entry.path || "(경로 미지정)"));
      var pre = el("pre", "diff");
      pre.setAttribute("tabindex", "0");
      pre.setAttribute("role", "group");
      pre.setAttribute("aria-label", (entry.path || "변경") + " 차이");
      String(entry.text).split(/\r?\n/).forEach(function (line) {
        var cls = "diff__ln";
        if (/^\+\+\+|^---|^@@|^diff |^index /.test(line)) { cls += " diff__ln--meta"; }
        else if (line.charAt(0) === "+") { cls += " diff__ln--add"; }
        else if (line.charAt(0) === "-") { cls += " diff__ln--del"; }
        var row = el("span", cls);
        row.textContent = line === "" ? " " : line;
        pre.appendChild(row);
      });
      block.appendChild(pre);
      container.appendChild(block);
    });
    return container;
  }

  /* ---------- 앱 상태 ---------- */

  var app = {
    state: null,
    pane: "overview",
    scriptPath: "",
    scriptDirty: false,
    activityEngine: "all",
    activitySupport: "all",
    activitySearch: "",
    activityRequest: 0,
    policyEngine: "",
    policyGroups: [],
    diagnosisBusy: false,
    grafanaRequest: 0,
    platformHealth: { data: null, busy: false, request: 0, error: "" },
    approvals: { status: "", items: [], endpoint: "", loaded: false, error: null, updatedAt: "" }
  };

  var PANES = ["overview", "targets", "intervals", "scripts", "settings", "grafana-view", "platform-health",
    "activities", "policies", "diagnosis", "executions", "changes", "connections"];

  function announce(text) {
    var region = $("live-region");
    if (region) { region.textContent = text; }
  }

  function setGlobalError(error) {
    var box = $("global-msg");
    if (!box) { return; }
    if (!error) { show(box, false); box.textContent = ""; return; }
    box.textContent = errorText(error);
    show(box, true);
  }

  function setFormMsg(id, tone, text) {
    var box = $(id);
    if (!box) { return; }
    if (!text) { show(box, false); box.textContent = ""; return; }
    box.className = "msg msg--" + tone;
    box.textContent = text;
    show(box, true);
  }

  function project() {
    return app.state && isObj(app.state.project) ? app.state.project : {};
  }

  function sections() {
    return app.state && isObj(app.state.sections) ? app.state.sections : {};
  }

  /* ---------- 라우팅 ---------- */

  function paneFromHash() {
    var raw = (window.location.hash || "").replace(/^#/, "");
    return PANES.indexOf(raw) >= 0 ? raw : "overview";
  }

  function setPane(name) {
    var previousPane = app.pane;
    app.pane = PANES.indexOf(name) >= 0 ? name : "overview";
    if (previousPane !== app.pane) { app.grafanaRequest += 1; clear($("grafana-link-result")); }
    PANES.forEach(function (key) {
      show($("pane-" + key), key === app.pane);
      var link = document.querySelector('[data-nav="' + key + '"]');
      if (link) {
        if (key === app.pane) { link.setAttribute("aria-current", "page"); }
        else { link.removeAttribute("aria-current"); }
      }
    });
    if (app.pane === "executions" && !app.approvals.loaded) { loadApprovals(); }
    if (app.pane === "platform-health" && !app.platformHealth.data && !app.platformHealth.busy && session.user) { loadPlatformHealth(); }
    var heading = document.querySelector("#pane-" + app.pane + " h1");
    if (heading) { announce(heading.textContent + " 화면"); }
  }

  /* ---------- 상단 바 / 배포 배너 ---------- */

  function renderTopbar() {
    var info = project();
    var chipNode = $("env-chip");
    var variant = typeof info.variant === "string" ? info.variant : "";
    var name = typeof info.name === "string" && info.name ? info.name : "이름 미보고";
    chipNode.textContent = variant ? name + " · " + variant : name;
    chipNode.setAttribute("data-variant", variant);
    chipNode.title = "서버가 보고한 프로젝트 이름과 배포 구성(variant)";

    $("env-revision").textContent =
      typeof app.state.revision === "number" ? String(app.state.revision) : "-";

    session.liveEnabled = info.live_enabled === true;
    session.liveWrites = info.live_writes_enabled === true;

    var bar = $("livebar");
    var mode = !session.liveEnabled ? "off" : (session.liveWrites ? "writes" : "readonly");
    bar.setAttribute("data-live", mode);
    var text = "";
    if (mode === "off") {
      text = "로컬 / 라이브 미연결 · 적용은 로컬 파일 저장까지만 수행되며 운영 환경에는 반영되지 않습니다.";
    } else if (mode === "readonly") {
      text = "라이브 조회만 연결됨 · 운영 반영(쓰기)은 서버 시작 옵션으로 비활성 상태입니다.";
    } else {
      text = "라이브 쓰기 활성 · 운영 반영을 실행하면 실제 환경이 변경됩니다.";
    }
    $("livebar-text").textContent = text;

    $("whoami-name").textContent = session.user && session.user.name ? String(session.user.name) : "-";
    $("whoami-role").textContent = ROLE_LABEL[role()] || (role() || "-");

    var caps = [];
    if (canDraft()) { caps.push("변경안 작성"); }
    if (canApprove()) { caps.push("승인"); }
    if (canApply()) { caps.push("적용·운영 반영"); }
    $("sidenav-foot").textContent = caps.length ? caps.join(" · ") : "읽기 전용";

    var notice = $("changes-apply-notice");
    notice.textContent = "적용(apply)은 로컬 파일 저장이며 상태는 saved_local입니다. "
      + "운영 반영(deploy)은 별도 단계이고, 서버가 보고한 live_status만 반영 결과로 인정합니다.";
    show(notice, true);
  }

  /* ---------- 개요 ---------- */

  function sectionCount(value) {
    if (Array.isArray(value)) { return String(value.length) + "건"; }
    if (isObj(value)) { return "구성됨"; }
    return "-";
  }

  function renderOverview() {
    var part = sections();
    var info = project();
    var kv = clear($("overview-kv"));
    kvRow(kv, "프로젝트", info.name);
    kvRow(kv, "배포 구성", info.variant);
    kvRow(kv, "라이브 조회", info.live_enabled === true ? "연결됨" : "미연결 (로컬)");
    kvRow(kv, "운영 반영(쓰기)", info.live_writes_enabled === true ? "활성" : "비활성");
    kvRow(kv, "현재 리비전", typeof app.state.revision === "number" ? app.state.revision : "-");
    kvRow(kv, "DB 대상", sectionCount(part.targets));
    kvRow(kv, "커스텀 스크립트", sectionCount(part.scripts));
    kvRow(kv, "플랫폼 설정", sectionCount(part.settings));
    kvRow(kv, "AI 조치 정책", sectionCount(part.policies));

    renderUsage($("overview-usage"), app.state.usage);
    renderExecSummary($("overview-exec"), app.state.executions);

    var changesBox = clear($("overview-changes"));
    var changes = asArray(app.state.changes).filter(isObj);
    if (!changes.length) {
      changesBox.appendChild(emptyState("변경안이 없습니다.", "각 영역에서 변경안을 만들면 여기에 모입니다."));
      return;
    }
    var open = changes.filter(function (item) {
      return ["draft", "approved", "applying", "recovery_required"].indexOf(String(item.status)) >= 0;
    });
    var rows = open.length ? open : changes;
    changesBox.appendChild(buildTable([
      { label: "ID", key: "id", mono: true, header: true },
      { label: "영역", key: "section" },
      { label: "상태", render: function (row) { return chip(row.status, CHANGE_STATUS, CHANGE_TONE); } },
      { label: "운영 반영", render: function (row) {
        return typeof row.live_status === "string" && row.live_status
          ? chip(row.live_status, LIVE_STATUS, LIVE_TONE)
          : el("span", "nodata", "보고 없음");
      } },
      { label: "작성자", key: "created_by" },
      { label: "작성 시각", render: function (row) { return stamp(row.created_at); } }
    ], rows));
    if (!open.length) {
      changesBox.appendChild(note("진행 중인 변경안이 없어 최근 기록을 표시합니다.", null));
    }
    var link = el("p", "block__link");
    var anchor = el("a", "link", "변경·이력 전체 보기");
    anchor.href = "#changes";
    link.appendChild(anchor);
    changesBox.appendChild(link);
  }

  /* 부모 status가 ok/partial일 때 항목별 status로 수치 노출을 결정한다.
     partial에서도 정상 항목은 숨기지 않고, 비정상 항목만 '데이터 없음'으로 표시한다. */
  function renderUsage(container, usage) {
    clear(container);
    if (!isObj(usage)) {
      container.appendChild(unavailableBlock("unknown", "", "서버가 usage 섹션을 보고하지 않았습니다."));
      return;
    }
    var status = typeof usage.status === "string" ? usage.status : "unknown";
    if (status !== "ok" && status !== "partial") {
      container.appendChild(unavailableBlock(status, usage.updated_at, null));
      return;
    }
    var items = asArray(usage.items).filter(isObj);
    if (!items.length) {
      container.appendChild(unavailableBlock(status, usage.updated_at,
        "상태는 보고되었지만 항목이 비어 있습니다. 수집 항목 정의를 확인하세요."));
      return;
    }
    if (status === "partial") {
      container.appendChild(note("일부 항목만 수집되었습니다. 정상 항목은 값을 그대로 표시하고, 나머지는 사유를 표시합니다.", "warn"));
    }
    container.appendChild(buildTable([
      { label: "항목", header: true, render: function (row) { return dash(row.label || row.key); } },
      { label: "값", align: "right", mono: true, render: function (row) {
        if (row.status !== "ok") { return el("span", "nodata", "데이터 없음"); }
        if (row.value === null || row.value === undefined || row.value === "") {
          return el("span", "nodata", "값 미보고");
        }
        return String(row.value) + (row.unit ? " " + String(row.unit) : "");
      } },
      { label: "상태", render: function (row) { return chip(row.status, DATA_STATUS, null); } },
      { label: "출처", key: "source" },
      { label: "갱신 시각", render: function (row) { return stamp(row.updated_at); } }
    ], items));
    container.appendChild(el("p", "block__meta", "섹션 보고 시각: " + stamp(usage.updated_at)));
  }

  function renderExecSummary(container, executions) {
    clear(container);
    if (!isObj(executions)) {
      container.appendChild(unavailableBlock("unknown", "", "서버가 executions 섹션을 보고하지 않았습니다."));
      return;
    }
    var status = typeof executions.status === "string" ? executions.status : "unknown";
    if (status !== "ok" && status !== "partial") {
      container.appendChild(unavailableBlock(status, executions.updated_at, null));
      return;
    }
    var items = asArray(executions.items).filter(isObj);
    if (!items.length) {
      container.appendChild(emptyState("기록된 AI 실행이 없습니다.", "실행이 접수되면 상태별로 집계됩니다."));
      return;
    }
    var counts = {};
    var order = [];
    items.forEach(function (item) {
      var key = typeof item.status === "string" && item.status ? item.status : "unknown";
      if (order.indexOf(key) < 0) { order.push(key); }
      counts[key] = (counts[key] || 0) + 1;
    });
    var tally = el("ul", "tally");
    order.forEach(function (key) {
      var li = el("li", "tally__item");
      li.appendChild(chip(key, EXEC_STATUS, EXEC_TONE));
      li.appendChild(el("b", "tally__n", String(counts[key])));
      tally.appendChild(li);
    });
    container.appendChild(tally);
    if (status === "partial") {
      container.appendChild(note("조회된 실행 기록만 집계했습니다. 전체 건수가 아닐 수 있습니다.", "warn"));
    }
    container.appendChild(el("p", "block__meta", "섹션 보고 시각: " + stamp(executions.updated_at)));
  }

  /* ---------- DB 대상 ---------- */

  var ENGINE_FALLBACK = ["mysql", "postgresql", "sqlserver", "oracle", "valkey", "dynamodb"];
  var GRADE_FALLBACK = ["critical", "standard", "basic"];

  /* 문자열 배열과 {value,label} 배열을 모두 받는다. */
  function optionList(value) {
    if (!Array.isArray(value)) { return []; }
    var out = [];
    value.forEach(function (entry) {
      if (typeof entry === "string" && entry) { out.push({ value: entry, label: entry }); }
      else if (isObj(entry)) {
        var raw = entry.value !== undefined ? entry.value
          : (entry.id !== undefined ? entry.id : entry.name);
        if (raw === undefined || raw === null || raw === "") { return; }
        out.push({ value: String(raw), label: String(entry.label || entry.name || raw) });
      }
    });
    return out;
  }

  function capabilities(group) {
    var caps = app.state && isObj(app.state.capabilities) ? app.state.capabilities : {};
    return isObj(caps[group]) ? caps[group] : {};
  }

  /* 서버 capabilities가 있으면 그것만 쓰고, 없을 때만 기존 값에서 추론한다. */
  function capabilityOptions(group, keys, rows, rowKey, fallback) {
    var caps = capabilities(group);
    for (var i = 0; i < keys.length; i += 1) {
      var list = optionList(caps[keys[i]]);
      if (list.length) { return list; }
    }
    return optionList(uniqueValues(rows, rowKey, fallback));
  }

  function fillSelect(select, entries, current) {
    clear(select);
    entries.forEach(function (entry) {
      var option = el("option", null, entry.label);
      option.value = entry.value;
      if (entry.value === String(current)) { option.selected = true; }
      select.appendChild(option);
    });
  }

  function uniqueValues(rows, key, fallback) {
    var seen = [];
    rows.forEach(function (row) {
      var value = isObj(row) ? row[key] : null;
      if (typeof value === "string" && value && seen.indexOf(value) < 0) { seen.push(value); }
    });
    fallback.forEach(function (value) { if (seen.indexOf(value) < 0) { seen.push(value); } });
    return seen;
  }

  function targetList() {
    return asArray(sections().targets).filter(isObj);
  }

  function renderTargets() {
    var targets = targetList();
    var box = clear($("targets-table"));
    if (!targets.length) {
      box.appendChild(emptyState("등록된 DB 대상이 없습니다.",
        "아래 등록 양식으로 첫 대상을 변경안으로 제출하세요. 등록만으로 수집이 시작되지는 않습니다."));
    } else {
      box.appendChild(buildTable([
        { label: "대상 ID", key: "id", mono: true, header: true },
        { label: "엔진", key: "engine" },
        { label: "호스트", key: "host", mono: true },
        { label: "포트", key: "port", align: "right", mono: true },
        { label: "DB", key: "database" },
        { label: "시크릿", key: "secret_name", mono: true },
        { label: "등급", key: "grade" },
        { label: "상태", render: function (row) { return chip(row.status, DATA_STATUS, null); } },
        { label: "Exporter", key: "exporter_deployment", mono: true },
        { label: "대시보드", render: function (row) {
          var url = safeUrl(row.grafana_url) || safeUrl(row.dashboard_url);
          return url ? linkOrText("Grafana", url) : "-";
        } }
      ], targets));
    }

    fillSelect($("t-engine"),
      capabilityOptions("targets", ["engines", "engine", "engine_options"], targets, "engine", ENGINE_FALLBACK), "");
    fillSelect($("t-grade"),
      capabilityOptions("targets", ["grades", "grade", "grade_options"], targets, "grade", GRADE_FALLBACK), "");

    var removeSelect = clear($("t-remove-id"));
    if (!targets.length) {
      var none = el("option", null, "해제할 대상이 없습니다");
      none.value = "";
      removeSelect.appendChild(none);
      removeSelect.disabled = true;
    } else {
      removeSelect.disabled = false;
      targets.forEach(function (row) {
        var option = el("option", null, dash(row.id) + " · " + dash(row.engine) + " · " + dash(row.host));
        option.value = String(row.id === undefined ? "" : row.id);
        removeSelect.appendChild(option);
      });
    }
    show($("targets-forms"), canDraft());
    show($("targets-readonly"), !canDraft());
  }

  /* ---------- 수집 주기 ---------- */

  function renderIntervals() {
    var kv = clear($("intervals-current"));
    var box = clear($("intervals-unavail"));
    var intervals = isObj(sections().intervals) ? sections().intervals : null;
    if (!intervals) {
      box.appendChild(unavailableBlock("unknown", "", "서버가 intervals 섹션을 보고하지 않았습니다."));
      show($("intervals-form-block"), false);
      return;
    }
    var daily = isObj(intervals.daily) ? intervals.daily : {};
    kvRow(kv, "실시간", intervals.realtime === undefined ? "-" : String(intervals.realtime) + "초");
    kvRow(kv, "표준", intervals.standard === undefined ? "-" : String(intervals.standard) + "분");
    kvRow(kv, "심층", intervals.deep === undefined ? "-" : String(intervals.deep) + "시간");
    kvRow(kv, "일일 수집", daily.enabled === true ? "사용" : "미사용");
    kvRow(kv, "일일 실행 시각", daily.time);
    kvRow(kv, "일일 타임존", daily.timezone);
    kvRow(kv, "주기 의미", "설정값은 SQL 실행(캐시) 간격입니다. 표본 저장(scrape) 간격과 다르며, 갱신 간격의 명목 기대값은 설정값을 scrape 배수로 올림한 값이며 관측 범위는 대략 설정 ~ 설정+scrape 입니다(실측 아님, 지터 있음).");
    (Array.isArray(intervals.engines) ? intervals.engines : []).forEach(function (e) {
      if (!isObj(e) || !isObj(e.tiers)) return;
      (e.kind === "collector" ? ["realtime"] : ["realtime", "standard", "deep"]).forEach(function (tn) {
      var rt = isObj(e.tiers[tn]) ? e.tiers[tn] : null;
      if (!rt) return;
      if (rt.nominal_seconds === null || rt.nominal_seconds === undefined) {
        var sb = isObj(rt.source_block_cache) && Array.isArray(rt.source_block_cache.values) && rt.source_block_cache.values.length
          ? " 원본 파일 블록별 cache_seconds: " + rt.source_block_cache.values.join("/") + "초." : "";
        kvRow(kv, String(e.label) + " " + tn + " 유효 주기", "단일 값 확인 불가 — " + String(rt.reason || "블록/지표별 상이") + sb +
          " 소스 기준 scrape " + e.scrape_seconds + "초(실측 아님).");
        return;
      }
      kvRow(kv, String(e.label) + " 실시간 유효 주기",
        "설정 " + rt.setting_seconds + (rt.engine_override ? "초(엔진별 덮어쓰기)" : "초") + " → 명목 기대 갱신 " + rt.nominal_seconds + "초(관측 범위 " + rt.min_seconds + "~" + rt.max_seconds + "초, 실측 아님), 소스 기준 scrape " +
        e.scrape_seconds + "초, 방식 " + e.cache_mechanism);
      });
    });

    $("i-realtime").value = intervals.realtime === undefined ? "" : String(intervals.realtime);
    $("i-standard").value = intervals.standard === undefined ? "" : String(intervals.standard);
    $("i-deep").value = intervals.deep === undefined ? "" : String(intervals.deep);
    $("i-daily-enabled").checked = daily.enabled === true;
    $("i-daily-time").value = typeof daily.time === "string" ? daily.time : "";
    $("i-daily-tz").value = typeof daily.timezone === "string" ? daily.timezone : "";
    show($("intervals-form-block"), canDraft());
    show($("intervals-readonly"), !canDraft());
  }

  /* ---------- 커스텀 스크립트 ---------- */

  function scriptList() {
    return asArray(sections().scripts).filter(isObj);
  }

  function findScript(path) {
    var found = null;
    scriptList().forEach(function (item) {
      if (String(item.path) === String(path)) { found = item; }
    });
    return found;
  }

  function loadScriptIntoEditor(path, overwriteContent) {
    app.scriptPath = path;
    var script = findScript(path);
    var meta = clear($("script-meta"));
    if (!script) { return; }
    kvRow(meta, "엔진", script.engine);
    kvRow(meta, "티어", script.tier);
    kvRow(meta, "sha256", script.sha256);
    kvRow(meta, "검증 메모", script.validation_note);
    if (overwriteContent) {
      $("s-content").value = typeof script.content === "string" ? script.content : "";
      app.scriptDirty = false;
    }
  }

  function renderScripts() {
    var scripts = scriptList();
    var box = clear($("scripts-table"));
    if (!scripts.length) {
      box.appendChild(emptyState("편집 가능한 커스텀 스크립트가 없습니다.",
        "서버가 스크립트 카탈로그를 보고하면 목록이 표시됩니다."));
    } else {
      box.appendChild(buildTable([
        { label: "경로", key: "path", mono: true, header: true },
        { label: "엔진", key: "engine" },
        { label: "티어", key: "tier" },
        { label: "편집", render: function (row) { return row.editable === true ? "가능" : "불가"; } },
        { label: "sha256", mono: true, render: function (row) {
          return typeof row.sha256 === "string" ? row.sha256.slice(0, 12) : "-";
        } },
        { label: "검증 메모", key: "validation_note" }
      ], scripts));
    }

    var select = clear($("s-path"));
    var editable = scripts.filter(function (item) { return item.editable === true; });
    if (!editable.length) {
      var none = el("option", null, "편집 가능한 파일이 없습니다");
      none.value = "";
      select.appendChild(none);
      select.disabled = true;
      $("s-content").value = "";
      $("s-content").disabled = true;
      clear($("script-meta"));
      clear($("script-diff"));
    } else {
      select.disabled = false;
      $("s-content").disabled = false;
      editable.forEach(function (item) {
        var option = el("option", null, String(item.path));
        option.value = String(item.path);
        select.appendChild(option);
      });
      var keep = app.scriptPath && findScript(app.scriptPath) ? app.scriptPath : String(editable[0].path);
      select.value = keep;
      loadScriptIntoEditor(keep, !app.scriptDirty);
    }
    show($("scripts-editor-block"), canDraft());
    show($("scripts-readonly"), !canDraft());
  }

  /* ---------- 플랫폼 설정 ---------- */

  function settingsList() {
    return asArray(sections().settings).filter(isObj);
  }

  /* 서버 카탈로그의 타입 이름(bool/int/enum/csv/tier_set/locked)을 컨트롤 종류로 바꾼다.
     이름이 하나라도 어긋나면 bool 이 텍스트로, 집합이 단일 선택으로 렌더링되어
     모든 저장이 서버 검증에서 거부되므로 양쪽 표기를 모두 받는다. */
  function settingKind(setting) {
    var raw = typeof setting.type === "string" ? setting.type : "";
    if (raw === "bool" || raw === "boolean") { return "boolean"; }
    if (raw === "int" || raw === "integer") { return "integer"; }
    if (raw === "number" || raw === "float") { return "number"; }
    if (raw === "tier_set" || raw === "engine_set" || raw === "csv" || raw === "set") { return "set"; }
    if (raw === "enum") { return "enum"; }
    if (raw === "locked") { return "locked"; }
    if (Array.isArray(setting.options) && setting.options.length) { return "enum"; }
    return "string";
  }

  /* 집합 타입의 현재값은 배열(tier_set)로도 쉼표 문자열(csv)로도 내려온다. */
  function settingSet(value) {
    var items = [];
    if (Array.isArray(value)) { items = value; }
    else if (typeof value === "string") { items = value.split(","); }
    var out = [];
    items.forEach(function (item) {
      if (typeof item !== "string") { return; }
      var text = item.trim();
      if (text !== "" && out.indexOf(text) < 0) { out.push(text); }
    });
    return out;
  }

  /* 사람이 읽을 수 있는 현재값. 편집 불가 항목의 복합 값을 JS 기본 문자열화로 보여주지 않는다. */
  function settingDisplay(value) {
    if (Array.isArray(value)) {
      return value.length ? value.map(String).join(", ") : "(빈 목록)";
    }
    if (isObj(value)) { return "(복합 값 - 콘솔에서 편집하지 않습니다)"; }
    if (value === null || value === undefined) { return ""; }
    return String(value);
  }

  function settingControl(setting, index) {
    var kind = settingKind(setting);
    var editable = setting.editable === true;
    var control;
    if (!editable) {
      control = el("input");
      control.type = "text";
      control.spellcheck = false;
      control.value = settingDisplay(setting.value);
      kind = "locked";
    } else if (kind === "boolean") {
      control = el("input");
      control.type = "checkbox";
      control.checked = setting.value === true;
    } else if (kind === "set") {
      control = el("select");
      control.multiple = true;
      var chosen = settingSet(setting.value);
      var allowed = asArray(setting.options).filter(function (value) { return typeof value === "string"; });
      chosen.forEach(function (value) {
        if (allowed.indexOf(value) < 0) { allowed.push(value); }
      });
      control.size = Math.min(Math.max(allowed.length, 2), 8);
      allowed.forEach(function (value) {
        var option = el("option", null, value);
        option.value = value;
        if (chosen.indexOf(value) >= 0) { option.selected = true; }
        control.appendChild(option);
      });
    } else if (kind === "enum") {
      control = el("select");
      var options = asArray(setting.options);
      if (!options.length) { options = [setting.value]; }
      options.forEach(function (value) {
        var option = el("option", null, String(value));
        option.value = String(value);
        if (String(value) === String(setting.value)) { option.selected = true; }
        control.appendChild(option);
      });
    } else if (kind === "integer" || kind === "number") {
      control = el("input");
      control.type = "number";
      control.step = kind === "integer" ? "1" : "any";
      control.inputMode = "numeric";
      if (typeof setting.min === "number") { control.min = String(setting.min); }
      if (typeof setting.max === "number") { control.max = String(setting.max); }
      control.value = setting.value === null || setting.value === undefined ? "" : String(setting.value);
    } else {
      control = el("input");
      control.type = "text";
      control.spellcheck = false;
      control.value = setting.value === null || setting.value === undefined ? "" : String(setting.value);
    }
    control.id = "setting-" + index;
    control.setAttribute("data-key", String(setting.key));
    control.setAttribute("data-type", kind);
    if (!editable) { control.disabled = true; }
    return control;
  }

  function readControl(control) {
    var type = control.getAttribute("data-type");
    if (type === "locked") { return null; }
    if (type === "boolean") { return control.checked; }
    if (type === "set") {
      var picked = [];
      Array.prototype.forEach.call(control.options, function (option) {
        if (option.selected) { picked.push(option.value); }
      });
      return picked;
    }
    if (type === "integer") {
      if (control.value === "") { return null; }
      var int = Number(control.value);
      return Number.isInteger(int) ? int : control.value;
    }
    if (type === "number") {
      if (control.value === "") { return null; }
      var num = Number(control.value);
      return Number.isFinite(num) ? num : control.value;
    }
    return control.value;
  }

  /* 같은 집합을 다시 고른 것을 변경으로 세지 않는다. 다중 선택에는 순서 개념이 없다. */
  function sameSetting(type, next, before) {
    if (type === "boolean") { return next === (before === true); }
    if (type === "set") {
      return settingSet(next).slice().sort().join("\u0000")
        === settingSet(before).slice().sort().join("\u0000");
    }
    var a = next === null || next === undefined ? "" : next;
    var b = before === null || before === undefined ? "" : before;
    return String(a) === String(b);
  }

  function renderSettings() {
    var settings = settingsList();
    var box = clear($("settings-list"));
    if (!settings.length) {
      box.appendChild(emptyState("노출된 플랫폼 설정이 없습니다.",
        "서버가 설정 카탈로그를 보고하면 여기에서 편집할 수 있습니다."));
      show($("settings-foot-block"), false);
      return;
    }
    show($("settings-foot-block"), canDraft());
    show($("settings-readonly"), !canDraft());

    if (!settings.some(function (row) { return typeof row.key === "string" && row.key.indexOf("ai_trigger.targets[") === 0 && row.editable === true; })) {
      box.appendChild(el("p", "notice", "AI 발동 조건 편집행이 없습니다. 등록된 targets[].metrics[].rule의 선언된 키만 편집합니다. 대상이 비어 있으면 자동분석도 실행되지 않습니다."));
    }
    settings.forEach(function (setting, index) {
      var row = el("div", "setting");
      var control = settingControl(setting, index);

      var head = el("div", "setting__head");
      var label = el("label", "setting__label", dash(setting.label || setting.key));
      label.htmlFor = control.id;
      head.appendChild(label);
      var tags = el("div", "setting__tags");
      if (typeof setting.apply_mode === "string" && setting.apply_mode) {
        tags.appendChild(el("span", "tag", "적용 방식: " + setting.apply_mode));
      }
      if (typeof setting.source === "string" && setting.source) {
        tags.appendChild(el("span", "tag tag--quiet", "출처: " + setting.source));
      }
      if (setting.editable !== true) { tags.appendChild(el("span", "tag tag--lock", "읽기 전용")); }
      head.appendChild(tags);
      row.appendChild(head);

      var body = el("div", "setting__body");
      var ctrlWrap = el("div", "setting__control" + (control.type === "checkbox" ? " setting__control--check" : ""));
      ctrlWrap.appendChild(control);
      if (control.type === "checkbox") {
        var inlineLabel = el("label", "setting__checklabel", control.checked ? "사용 중" : "사용 안 함");
        inlineLabel.htmlFor = control.id;
        ctrlWrap.appendChild(inlineLabel);
        control.addEventListener("change", function () {
          inlineLabel.textContent = control.checked ? "사용 중" : "사용 안 함";
        });
      }
      if (control.getAttribute("data-type") === "set") {
        ctrlWrap.appendChild(el("p", "setting__hint",
          "Ctrl(또는 Cmd) 키로 여러 항목을 선택합니다. 선택한 집합 전체가 그대로 전송됩니다."));
      }
      body.appendChild(ctrlWrap);

      var info = el("div", "setting__info");
      info.appendChild(el("p", "setting__key", String(setting.key)));
      if (setting.description) { info.appendChild(el("p", "setting__desc", String(setting.description))); }
      if (setting.note) { info.appendChild(el("p", "notice", String(setting.note))); }
      if (setting.editable !== true && typeof setting.noneditable_reason === "string"
          && setting.noneditable_reason) {
        info.appendChild(el("p", "setting__lockreason", "편집 불가 이유: " + setting.noneditable_reason));
      }
      var bounds = [];
      bounds.push("타입 " + (typeof setting.type === "string" && setting.type ? setting.type : "string"));
      if (typeof setting.min === "number") { bounds.push("최소 " + setting.min); }
      if (typeof setting.max === "number") { bounds.push("최대 " + setting.max); }
      if (Array.isArray(setting.options) && setting.options.length) {
        bounds.push("허용값 " + setting.options.map(String).join(", "));
      }
      info.appendChild(el("p", "setting__bounds", bounds.join(" · ")));
      body.appendChild(info);
      row.appendChild(body);
      box.appendChild(row);

      if (setting.editable === true) {
        var eventName = control.tagName === "SELECT" || control.type === "checkbox" ? "change" : "input";
        control.addEventListener(eventName, updateSettingsChanged);
      }
    });
    updateSettingsChanged();
  }

  function collectChangedSettings() {
    var changed = {};
    var byKey = {};
    settingsList().forEach(function (setting) { byKey[String(setting.key)] = setting; });
    Array.prototype.forEach.call(document.querySelectorAll("#settings-list [data-key]"), function (control) {
      if (control.disabled) { return; }
      var key = control.getAttribute("data-key");
      var setting = byKey[key];
      if (!setting) { return; }
      var next = readControl(control);
      var before = setting.value === undefined ? null : setting.value;
      if (!sameSetting(control.getAttribute("data-type"), next, before)) { changed[key] = next; }
    });
    return changed;
  }

  function updateSettingsChanged() {
    var keys = Object.keys(collectChangedSettings());
    var node = $("settings-changed");
    node.textContent = keys.length
      ? "변경된 항목 " + keys.length + "개: " + keys.join(", ")
      : "변경된 항목 없음";
    node.className = keys.length ? "changed-note changed-note--on" : "changed-note";
  }

  /* ---------- 문서 기준 전체 활동: 읽기 전용 ---------- */
  function activityItems() { return asArray((app.state && app.state.diagnostic_catalog || {}).items).filter(isObj); }
  function activityEngine(item) { return item.engine_key || (item.engine === "valkey_redis" ? "redis" : item.engine); }
  function activityText(value) {
    if (value === null || value === undefined || value === "") { return "자료 없음"; }
    return typeof value === "object" ? JSON.stringify(value, null, 2) : String(value);
  }
  function activityDetailBlock(parent, title, value, expanded) {
    var section = el("details", "activity-evidence");
    if (expanded) { section.setAttribute("open", ""); }
    section.appendChild(el("summary", null, title));
    section.appendChild(el("pre", null, activityText(value)));
    parent.appendChild(section);
  }
  function loadActivity(item) {
    var box = clear($("activity-detail")), generation = ++app.activityRequest;
    show(box, true); box.appendChild(note("활동 상세 근거를 읽는 중입니다."));
    var path = safeApiPath(item.detail_endpoint);
    if (!/^\/api\/activities\/[A-Za-z0-9_-]+$/.test(path)) {
      clear(box).appendChild(note("서버의 활동 상세 경로가 올바르지 않습니다.", "bad")); return;
    }
    request("GET", path).then(function (data) {
      if (generation !== app.activityRequest || !session.user) { return; }
      var detail = data.activity;
      if (!isObj(detail) || detail.action_id !== item.action_id) { throw new Error("요청한 활동과 상세 응답이 다릅니다."); }
      clear(box);
      var close = el("button", "btn btn--quiet", "상세 닫기"); close.type = "button";
      close.addEventListener("click", function () { app.activityRequest += 1; clear(box); show(box, false); });
      box.appendChild(close);
      box.appendChild(el("h2", null, detail.action_id + " · " + (detail.title || detail.action)));
      box.appendChild(note("문서상 지원 단계는 현재 운영 검증 결과가 아닙니다. 이 화면은 SQL이나 조치를 실행하지 않습니다."));
      var facts = el("dl", "kv");
      kvRow(facts, "엔진", policyEngineLabel(activityEngine(detail)));
      kvRow(facts, "장애 사례", detail.case_id + " · " + detail.case_title);
      kvRow(facts, "문서상 지원 단계", (detail.support || {}).display_label_ko);
      kvRow(facts, "원문 슬라이드", asArray(detail.source_slides).join(", "));
      box.appendChild(facts);
      activityDetailBlock(box, "조치 내용과 적용 조건", {action:detail.action, corrected_action:detail.corrected_action, revised_action:detail.revised_action, reason:detail.reason, limitations:detail.limitations}, true);
      activityDetailBlock(box, "수집 지표와 스크립트", {metric_ids:detail.metric_ids, metric_names:detail.metric_names, case_metric_ids:detail.case_metric_ids, metric_id_status:detail.metric_id_status, metric_id_note:detail.metric_id_note, script_paths:detail.script_paths, custom_classification:detail.custom_classification, collection_mode:detail.collection_mode, exclusive_custom:detail.exclusive_custom}, true);
      activityDetailBlock(box, "실행 경로와 현재 정책 연결", detail.execution_linkage, true);
      activityDetailBlock(box, "문서의 지원 근거와 남은 제약", detail.historical_support, false);
      activityDetailBlock(box, "사례 근거 전체", detail.evidence, false);
      activityDetailBlock(box, "기존 활동 보완 및 수집 확장", {improvements:detail.improvements, collection_extensions:detail.collection_extensions}, false);
      box.focus();
    }).catch(function (error) {
      if (generation !== app.activityRequest) { return; }
      if (error.status === 401) { toLogin("세션이 만료되었습니다. 다시 로그인하세요."); return; }
      clear(box).appendChild(note(errorText(error), "bad"));
    });
  }
  function filterActivities() {
    app.activityEngine = $("activity-engine").value;
    app.activitySupport = $("activity-support").value;
    app.activitySearch = $("activity-search").value;
    app.activityRequest += 1; clear($("activity-detail")); show($("activity-detail"), false);
    var all = activityItems(), search = app.activitySearch.trim().toLowerCase();
    var rows = all.filter(function (item) {
      return (app.activityEngine === "all" || activityEngine(item) === app.activityEngine)
        && (app.activitySupport === "all" || (item.support || {}).display_class === app.activitySupport)
        && (!search || [item.action_id,item.case_id,item.case_title,item.title,item.action].join(" ").toLowerCase().indexOf(search) >= 0);
    });
    $("activity-count").textContent = "현재 조건 " + rows.length + "개 / 전체 " + all.length + "개";
    var box = clear($("activity-list"));
    if (!rows.length) { box.appendChild(emptyState("현재 조건에 맞는 활동이 없습니다.", "엔진·지원 단계·검색어를 확인하세요.")); return; }
    box.appendChild(buildTable([
      {label:"활동",render:function (item) { var button = el("button", "btn btn--quiet activity-open", item.action_id); button.type="button"; button.addEventListener("click",function () { loadActivity(item); }); return button; }},
      {label:"엔진",render:function (item) { return policyEngineLabel(activityEngine(item)); }},
      {label:"장애 사례 / 조치",render:function (item) { var cell=el("div"); cell.appendChild(el("strong",null,item.case_title)); cell.appendChild(el("p",null,item.title || item.action)); return cell; }},
      {label:"문서상 지원 단계",render:function (item) { return (item.support || {}).display_label_ko || "분류 미확인"; }},
      {label:"원문 슬라이드",render:function (item) { return asArray(item.source_slides).join(", "); }}
    ], rows));
  }
  function renderActivities() {
    if (!$("activity-list")) { return; }
    var data = app.state && app.state.diagnostic_catalog || {}, items=activityItems();
    $("activity-summary").textContent = data.status === "ok"
      ? "문서 기준 전체 " + items.length + "개 활동입니다. 문서의 지원 단계와 현재 실행 정책은 다릅니다. 상세에서 근거와 연결 상태를 확인하세요."
      : "전체 활동 목록을 읽지 못했습니다. 활동이 없다는 뜻은 아닙니다. 카탈로그 파일 배치와 형식을 확인하세요.";
    var picker = clear($("activity-engine")), engines=["mysql","postgresql","redis","sqlserver","oracle","dynamodb"];
    items.forEach(function (item) { var key=activityEngine(item); if (engines.indexOf(key)<0) { engines.push(key); } });
    var opt=el("option",null,"전체 엔진"); opt.value="all"; picker.appendChild(opt);
    engines.forEach(function (key) { var o=el("option",null,policyEngineLabel(key)+" ("+items.filter(function (i) { return activityEngine(i)===key; }).length+")"); o.value=key; picker.appendChild(o); });
    picker.value=app.activityEngine;
    var support=clear($("activity-support")), seen={}; opt=el("option",null,"모든 단계"); opt.value="all"; support.appendChild(opt);
    items.forEach(function (item) { var s=item.support || {}; if (s.display_class && !seen[s.display_class]) { seen[s.display_class]=true; var o=el("option",null,s.display_label_ko);o.value=s.display_class;support.appendChild(o); } });
    if (app.activitySupport!=="all" && !seen[app.activitySupport]) { app.activitySupport="all"; }
    support.value=app.activitySupport; $("activity-search").value=app.activitySearch;
    filterActivities();
  }
  function wireActivities() {
    $("activity-engine").addEventListener("change",filterActivities);
    $("activity-support").addEventListener("change",filterActivities);
    $("activity-search").addEventListener("input",filterActivities);
    $("policy-activities-link").addEventListener("click",function () {
      var engine=$("policy-engine").value;
      app.activityEngine=(engine==="__all__" || engine==="any") ? "all" : engine;
      app.activitySupport="all"; app.activitySearch=""; renderActivities();
    });
  }

  /* ---------- AI 조치 정책 ---------- */

  /* 정책 행의 안정적인 DOM id. 인덱스가 아니라 서버가 쓰는 신원(engine+action)에서 만든다.
     reload() 가 정책 목록을 재렌더링해도 같은 정책은 같은 id 를 다시 받는다. */
  function policyFieldId(prefix, policy, seen) {
    var raw = String(policy.engine === undefined ? "" : policy.engine) + "--"
      + String(policy.action === undefined ? "" : policy.action);
    var key = raw.replace(/[^A-Za-z0-9_-]/g, "_");
    if (seen) {
      seen[key] = (seen[key] || 0) + 1;
      if (seen[key] > 1) { key += "--" + seen[key]; }
    }
    return prefix + "-" + key;
  }

  var POLICY_ENGINE_LABELS = {
    mysql: "MySQL", postgresql: "PostgreSQL", redis: "Valkey / Redis",
    sqlserver: "SQL Server", oracle: "Oracle", dynamodb: "DynamoDB",
    any: "공통·엔진 미지정"
  };
  function policyEngineLabel(engine) {
    return POLICY_ENGINE_LABELS[engine] || dash(engine);
  }
  function policyEditable(policy) {
    return policy.implemented === true && asArray(policy.allowed_modes).length > 0
      && (!policy.locked_reason || policy.locked_reason === "mandatory_approval");
  }
  function filterPolicyEngine() {
    var selected = $("policy-engine").value;
    app.policyEngine = selected;
    var count = 0, editable = 0;
    app.policyGroups.forEach(function (group) {
      var visible = selected === "__all__" || group.engine === selected;
      show(group.node, visible);
      if (visible) { count += group.count; editable += group.editable; }
    });
    var scope = selected === "__all__" ? "전체 엔진" : policyEngineLabel(selected);
    $("policy-scope").textContent = scope + " · 정책 " + count + "개 · 변경 가능한 조치 " + editable + "개"
      + (selected === "any" ? " · 엔진 미지정 정책은 특정 DB 엔진의 지원 조치로 보지 않습니다." : "");
    var activities = activityItems().filter(function (item) { return selected === "__all__" || activityEngine(item) === selected; });
    $("policy-activities-count").textContent = activities.length ? " (" + activities.length + "개)." : " (목록 상태 확인 필요).";
    var missing = $("policy-engine-empty");
    if (missing) {
      missing.textContent = scope + "에 서버가 보고한 조치 정책이 없습니다. 지원 여부를 임의로 가정하지 않습니다.";
      show(missing, count === 0);
    }
  }

  function renderPolicies() {
    var policies = asArray(sections().policies).filter(isObj);
    var box = clear($("policies-list"));
    var picker = clear($("policy-engine"));
    var engines = ["mysql", "postgresql", "redis", "sqlserver", "oracle", "dynamodb"];
    policies.forEach(function (policy) {
      if (typeof policy.engine === "string" && engines.indexOf(policy.engine) < 0) { engines.push(policy.engine); }
    });
    var allOption = el("option", null, "전체 엔진 보기");
    allOption.value = "__all__"; picker.appendChild(allOption);
    engines.forEach(function (engine) {
      var count = policies.filter(function (policy) { return policy.engine === engine; }).length;
      var option = el("option", null, policyEngineLabel(engine) + " (" + count + ")");
      option.value = engine; picker.appendChild(option);
    });
    if (!app.policyEngine || (app.policyEngine !== "__all__" && engines.indexOf(app.policyEngine) < 0)) {
      app.policyEngine = engines.filter(function (engine) {
        return engine !== "any" && policies.some(function (policy) { return policy.engine === engine; });
      })[0] || "__all__";
    }
    picker.value = app.policyEngine;
    app.policyGroups = [];
    var seenKeys = {};
    var caps = optionList(capabilities("policies").modes);
    if (caps.length) {
      box.appendChild(note("서버가 지원하는 모드: "
        + caps.map(function (entry) { return MODE_LABEL[entry.value] || entry.label; }).join(", ")
        + ". 실제 선택 가능 범위는 각 조치의 허용 모드만 따릅니다.", null));
    }
    if (!policies.length) {
      box.appendChild(emptyState("정의된 AI 조치 정책이 없습니다.",
        "서버가 정책 카탈로그를 보고하면 모드를 조정할 수 있습니다."));
      filterPolicyEngine();
      return;
    }
    engines.forEach(function (engine) {
      var rows = policies.filter(function (policy) { return policy.engine === engine; });
      if (!rows.length) { return; }
      var section = el("section", "policy-engine-group");
      section.setAttribute("aria-label", policyEngineLabel(engine) + " 조치 정책");
      section.appendChild(el("h2", "block__subhead", policyEngineLabel(engine)));
      box.appendChild(section);
      app.policyGroups.push({engine: engine, node: section, count: rows.length,
        editable: rows.filter(function (policy) {
          return canDraft() && policyEditable(policy);
        }).length});
    });
    policies.forEach(function (policy) {
      var group = app.policyGroups.filter(function (entry) { return entry.engine === policy.engine; })[0];
      if (!group) { return; }
      var policyBox = group.node;
      var locked = !policyEditable(policy);
      var row = el("article", "policy" + (locked ? " policy--locked" : ""));

      var head = el("div", "policy__head");
      head.appendChild(el("h3", "policy__title", dash(policy.label || policy.action)));
      head.appendChild(chip(policy.mode, MODE_LABEL, MODE_TONE));
      row.appendChild(head);

      var meta = el("p", "policy__meta");
      meta.appendChild(el("span", "tag tag--quiet", "엔진 " + policyEngineLabel(policy.engine)));
      meta.appendChild(el("span", "tag tag--quiet", "조치 " + dash(policy.action)));
      meta.appendChild(el("span", policy.implemented === true ? "tag" : "tag tag--lock",
        policy.implemented === true ? "구현됨" : "미구현"));
      var allowedModes = asArray(policy.allowed_modes).filter(function (mode) { return typeof mode === "string"; });

      if (allowedModes.length) {
        meta.appendChild(el("span", "tag tag--quiet", "허용 모드 "
          + allowedModes.map(function (mode) { return MODE_LABEL[mode] || mode; }).join(", ")));
      }
      row.appendChild(meta);

      if (policy.locked_reason === "mandatory_approval" && !locked) {
        row.appendChild(note("승인 필수: 승인 후 실행 또는 보고만 선택할 수 있습니다. 자동 실행으로 변경할 수 없습니다.", "warn"));
      }
      if (locked) {
        row.appendChild(note("잠김: " + (policy.locked_reason && String(policy.locked_reason)
          ? String(policy.locked_reason)
          : "구현되지 않은 조치는 모드를 올릴 수 없습니다."), "lock"));
      }

      if (locked || !canDraft()) {
        if (!locked && !canDraft()) {
          row.appendChild(note("모드 변경은 편집자 또는 관리자 권한이 필요합니다.", "lock"));
        }
        policyBox.appendChild(row);
        return;
      }
      if (!allowedModes.length) {
        row.appendChild(note("서버가 허용 모드를 보고하지 않아 변경할 수 없습니다.", "lock"));
        policyBox.appendChild(row);
        return;
      }

      var form = el("form", "form form--tight");
      form.noValidate = true;
      var rowKey = policyFieldId("", policy, seenKeys);
      var modeId = "policy-mode" + rowKey;
      var reasonId = "policy-reason" + rowKey;
      var msgId = "policy-msg" + rowKey;
      var submitId = "policy-submit" + rowKey;

      var modeField = el("div", "field field--narrow");
      var modeLabel = el("label", null, "모드");
      modeLabel.htmlFor = modeId;
      var select = el("select");
      select.id = modeId;
      allowedModes.forEach(function (mode) {
        var option = el("option", null, MODE_LABEL[mode] || mode);
        option.value = mode;
        if (mode === policy.mode) { option.selected = true; }
        select.appendChild(option);
      });
      modeField.appendChild(modeLabel);
      modeField.appendChild(select);

      var reasonField = el("div", "field");
      var reasonLabel = el("label", null, "변경 사유");
      reasonLabel.htmlFor = reasonId;
      var reasonInput = el("input");
      reasonInput.type = "text";
      reasonInput.id = reasonId;
      reasonInput.required = true;
      reasonField.appendChild(reasonLabel);
      reasonField.appendChild(reasonInput);

      var grid = el("div", "form__grid");
      grid.appendChild(modeField);
      grid.appendChild(reasonField);
      form.appendChild(grid);

      var foot = el("div", "form__foot");
      var submit = el("button", "btn btn--primary", "정책 변경안 만들기");
      submit.type = "submit";
      submit.id = submitId;
      foot.appendChild(submit);
      var base = el("span", "form__base", "기준 리비전 ");
      base.appendChild(el("b", "rev-badge", "-"));
      foot.appendChild(base);
      form.appendChild(foot);

      var msg = el("p", "msg");
      msg.id = msgId;
      msg.setAttribute("role", "alert");
      show(msg, false);
      form.appendChild(msg);

      /* 제출이 끝나면 submitDraft 안의 reload() 가 이 행을 이미 새 노드로 교체했을 수 있다.
         닫아 둔 msg/submit 노드에 쓰면 문서에서 떼어진 노드에 쓰는 것이 되어 화면이 변하지 않는다.
         그래서 결과는 반드시 안정적인 id 로 현재 노드를 다시 찾아서 쓴다.
         제출 전 동기 검증은 교체가 일어나기 전이므로 닫아 둔 노드를 그대로 써도 안전하다. */
      function settleSubmit(tone, text) {
        var current = $(submitId);
        if (current) { current.disabled = false; }
        setFormMsg(msgId, tone, text);
      }

      form.addEventListener("submit", function (event) {
        event.preventDefault();
        var reasonValue = reasonInput.value.trim();
        if (!reasonValue) {
          setFormMsg(msgId, "error", "변경 사유는 필수입니다.");
          reasonInput.focus();
          return;
        }
        if (select.value === policy.mode) {
          setFormMsg(msgId, "error", "현재 모드와 같습니다. 다른 모드를 선택하세요.");
          return;
        }
        setFormMsg(msgId, "busy", "서버 검증 중…");
        submit.disabled = true;
        submitDraft("policies",
          { engine: policy.engine, action: policy.action, mode: select.value }, reasonValue
        ).then(function (text) {
          settleSubmit("ok", text);
        }, function (error) {
          settleSubmit("error", errorText(error));
        });
      });

      row.appendChild(form);
      policyBox.appendChild(row);
    });
    filterPolicyEngine();
  }

  /* ---------- AI 실행 ---------- */

  function renderExecutions() {
    var executions = isObj(app.state.executions) ? app.state.executions : null;
    var box = clear($("executions-list"));
    var filter = $("exec-filter");
    if (!executions) {
      box.appendChild(unavailableBlock("unknown", "", "서버가 executions 섹션을 보고하지 않았습니다."));
      filter.disabled = true;
      return;
    }
    var status = typeof executions.status === "string" ? executions.status : "unknown";
    if (status !== "ok" && status !== "partial") {
      box.appendChild(unavailableBlock(status, executions.updated_at, null));
      filter.disabled = true;
      return;
    }
    var items = asArray(executions.items).filter(isObj);
    var statuses = [];
    items.forEach(function (item) {
      var key = typeof item.status === "string" && item.status ? item.status : "unknown";
      if (statuses.indexOf(key) < 0) { statuses.push(key); }
    });
    var previous = filter.value;
    clear(filter);
    filter.disabled = false;
    var all = el("option", null, "전체 (" + items.length + ")");
    all.value = "";
    filter.appendChild(all);
    statuses.forEach(function (key) {
      var option = el("option", null, EXEC_STATUS[key] || key);
      option.value = key;
      filter.appendChild(option);
    });
    filter.value = statuses.indexOf(previous) >= 0 ? previous : "";

    if (status === "partial") {
      box.appendChild(note("일부 실행 기록만 조회되었습니다. 조회된 항목만 표시합니다.", "warn"));
    }
    if (!items.length) {
      box.appendChild(emptyState("표시할 AI 실행 기록이 없습니다.",
        "실행이 접수되면 근거와 함께 시간순으로 표시됩니다."));
      return;
    }

    var selected = filter.value;
    var visible = selected ? items.filter(function (item) {
      return (typeof item.status === "string" && item.status ? item.status : "unknown") === selected;
    }) : items;

    if (!visible.length) {
      box.appendChild(emptyState("선택한 상태의 실행 기록이 없습니다.", "필터를 전체로 돌리면 모든 기록을 볼 수 있습니다."));
    } else {
      var timeline = el("ol", "timeline");
      visible.forEach(function (item) { timeline.appendChild(executionItem(item)); });
      box.appendChild(timeline);
    }
    box.appendChild(el("p", "block__meta", "섹션 보고 시각: " + stamp(executions.updated_at)));
  }

  function evidenceList(evidence) {
    var list = el("dl", "kv kv--compact");
    evidence.forEach(function (entry) {
      if (isObj(entry)) {
        var value = entry.value === undefined || entry.value === null ? "-" : String(entry.value);
        if (entry.unit) { value += " " + String(entry.unit); }
        if (entry.source) { value += " (" + String(entry.source) + ")"; }
        kvRow(list, dash(entry.label || entry.key), value);
      } else {
        kvRow(list, "근거", String(entry));
      }
    });
    return list;
  }

  function executionItem(item) {
    var li = el("li", "tl");
    var head = el("div", "tl__head");
    head.appendChild(chip(item.status, EXEC_STATUS, EXEC_TONE));
    head.appendChild(el("span", "tl__id", dash(item.id)));
    head.appendChild(el("span", "tl__target", dash(item.target) + " · " + dash(item.engine)));
    li.appendChild(head);

    var times = el("p", "tl__times");
    times.appendChild(el("span", null, "접수 " + stamp(item.started_at)));
    times.appendChild(el("span", null, "갱신 " + stamp(item.updated_at)));
    li.appendChild(times);

    if (item.summary) { li.appendChild(el("p", "tl__summary", String(item.summary))); }
    else { li.appendChild(el("p", "tl__summary tl__summary--none", "서버가 요약을 보고하지 않았습니다.")); }

    var evidence = asArray(item.evidence);
    var details = el("details", "tl__details");
    details.appendChild(el("summary", null, "근거 " + evidence.length + "건"));
    if (!evidence.length) {
      details.appendChild(el("p", "tl__none", "근거가 보고되지 않았습니다. 상태 판단은 서버 보고에만 근거합니다."));
    } else {
      details.appendChild(evidenceList(evidence));
    }
    li.appendChild(details);

    var actions = asArray(item.actions);
    if (actions.length) {
      var actionList = el("ul", "tl__actions");
      actions.forEach(function (entry) {
        var row = el("li");
        if (isObj(entry)) {
          row.appendChild(el("span", "tl__action-name", dash(entry.label || entry.name || entry.action)));
          row.appendChild(chip(entry.status, EXEC_STATUS, EXEC_TONE));
          if (entry.mode) { row.appendChild(el("span", "tag tag--quiet", "모드 " + String(entry.mode))); }
          if (entry.result) { row.appendChild(el("span", "tl__action-result", String(entry.result))); }
        } else {
          row.appendChild(el("span", "tl__action-name", String(entry)));
        }
        actionList.appendChild(row);
      });
      li.appendChild(actionList);
    }

    var links = asArray(item.links);
    if (links.length) {
      var linkRow = el("p", "tl__links");
      links.forEach(function (entry) {
        if (isObj(entry)) { linkRow.appendChild(linkOrText(entry.label || entry.title, entry.url || entry.href)); }
        else { linkRow.appendChild(linkOrText(null, entry)); }
      });
      li.appendChild(linkRow);
    }
    return li;
  }

  /* ---------- 실행 승인 패널 (조치 승인/거부, 구성 변경 승인과 별개) ---------- */

  /* 승인 큐 경로는 서버가 state.executions.approvals_endpoint 로 알려준 값만 쓴다.
     콘솔이 경로를 추론하거나 조립하지 않는다. */
  function approvalsEndpoint() {
    var executions = isObj(app.state && app.state.executions) ? app.state.executions : {};
    return safeApiPath(executions.approvals_endpoint);
  }

  function loadApprovals() {
    var endpoint = approvalsEndpoint();
    app.approvals.endpoint = endpoint;
    app.approvals.loaded = true;
    app.approvals.items = [];
    if (!endpoint) {
      app.approvals.status = "no_endpoint";
      renderApprovals();
      return;
    }
    app.approvals.status = "loading";
    renderApprovals();
    api.get(endpoint).then(function (data) {
      app.approvals.items = asArray(data.items).filter(isObj);
      app.approvals.status = typeof data.status === "string" ? data.status : "ok";
      app.approvals.updatedAt = typeof data.updated_at === "string" ? data.updated_at : "";
      app.approvals.error = null;
      renderApprovals();
    }, function (error) {
      app.approvals.status = "error";
      app.approvals.items = [];
      app.approvals.error = error;
      renderApprovals();
      if (error.status === 401) { toLogin("세션이 만료되었습니다. 다시 로그인하세요."); }
    });
  }

  function renderApprovals() {
    var box = $("approvals-panel");
    if (!box) { return; }
    clear(box);
    var status = app.approvals.status;

    if (status === "no_endpoint") {
      box.appendChild(unavailableBlock("unavailable", "",
        "서버가 state.executions.approvals_endpoint 를 보고하지 않았습니다. "
        + "콘솔은 승인 큐 경로를 추측하지 않으므로, 엔드포인트가 보고되면 이 패널이 그대로 연결됩니다."));
      return;
    }
    if (status === "loading") {
      box.appendChild(el("p", "msg msg--busy", "승인 대기 목록을 읽는 중…"));
      return;
    }
    if (status === "error") {
      box.appendChild(unavailableBlock("error", "", errorText(app.approvals.error)));
      var retry = el("button", "btn btn--ghost", "다시 시도");
      retry.type = "button";
      retry.addEventListener("click", loadApprovals);
      box.appendChild(retry);
      return;
    }
    if (status && status !== "ok" && status !== "partial") {
      box.appendChild(unavailableBlock(status, "", null));
      return;
    }

    var items = app.approvals.items;
    if (!items.length) {
      box.appendChild(emptyState("승인 대기 중인 실행이 없습니다.",
        "AI가 승인을 요청하면 대상과 조치 요약이 함께 표시됩니다."));
      return;
    }
    if (status === "partial") { box.appendChild(note("조회된 승인 요청만 표시합니다.", "warn")); }
    if (app.approvals.updatedAt) {
      box.appendChild(el("p", "block__meta", "승인 큐 보고 시각: " + stamp(app.approvals.updatedAt)));
    }
    if (!canApprove()) {
      box.appendChild(note("승인·거부는 승인자 또는 관리자 권한이 필요합니다. 아래 내용은 조회용입니다.", "lock"));
    }
    items.forEach(function (item) { box.appendChild(approvalCard(item)); });
  }

  function approvalCard(item) {
    var card = el("article", "approval");
    var requestId = item.request_id !== undefined && item.request_id !== null && item.request_id !== ""
      ? String(item.request_id)
      : (item.id !== undefined && item.id !== null && item.id !== "" ? String(item.id) : "");

    var head = el("div", "approval__head");
    head.appendChild(chip(item.status, EXEC_STATUS, EXEC_TONE));
    head.appendChild(el("span", "approval__id", requestId || "요청 ID 미보고"));
    if (item.approvable === true) { head.appendChild(el("span", "tag", "승인 가능")); }
    else { head.appendChild(el("span", "tag tag--lock", "승인 불가")); }
    card.appendChild(head);

    var kv = el("dl", "kv kv--compact");
    kvRow(kv, "요청 ID", requestId);
    kvRow(kv, "대상", dash(item.target));
    kvRow(kv, "조치", dash(item.action));
    kvRow(kv, "엔진", dash(item.engine));
    kvRow(kv, "파라미터 해시", dash(item.params_hash));
    kvRow(kv, "실행 ID", dash(item.execution_id));
    kvRow(kv, "요청 시각", stamp(item.requested_at || item.created_at));
    kvRow(kv, "요청 주체", dash(item.requested_by));
    kvRow(kv, "만료 시각", stamp(item.expires_at));
    card.appendChild(kv);

    var summaryText = item.summary || item.reason || item.evidence_summary;
    if (typeof summaryText === "string" && summaryText) {
      card.appendChild(el("p", "approval__summary", summaryText));
    } else {
      card.appendChild(el("p", "approval__summary approval__summary--none",
        "서버가 조치 요약(summary/reason/evidence_summary)을 보고하지 않았습니다. 요약 없이 승인하지 마세요."));
    }

    var blockers = asArray(item.blockers);
    if (blockers.length) {
      var blockerBox = el("div", "approval__blockers");
      blockerBox.appendChild(el("h4", "plan__title", "승인 차단 사유"));
      blockers.forEach(function (entry) {
        blockerBox.appendChild(note(isObj(entry)
          ? dash(entry.message || entry.detail || entry.code)
          : String(entry), "bad"));
      });
      card.appendChild(blockerBox);
    }

    var evidence = asArray(item.evidence);
    if (evidence.length) {
      var details = el("details", "tl__details");
      details.appendChild(el("summary", null, "근거 " + evidence.length + "건"));
      details.appendChild(evidenceList(evidence));
      card.appendChild(details);
    }

    if (!canApprove()) { return card; }

    var approveUrl = safeApiPath(item.approve_url);
    var denyUrl = safeApiPath(item.deny_url);
    if (!approveUrl || !denyUrl) {
      card.appendChild(note("서버가 승인·거부 경로를 제공하지 않았습니다. "
        + "라이브 쓰기가 활성화되고 요청이 승인 가능 상태일 때만 경로가 내려옵니다.", "lock"));
      return card;
    }
    if (item.approvable !== true) {
      card.appendChild(note("서버가 이 요청을 승인 가능(approvable) 상태로 보고하지 않았습니다.", "lock"));
      return card;
    }
    /* 승인 본문은 서버가 보고한 값으로만 바인딩한다. 하나라도 없으면 승인하지 않는다. */
    if (typeof item.params_hash !== "string" || !item.params_hash
      || typeof item.action !== "string" || !item.action
      || typeof item.target !== "string" || !item.target) {
      card.appendChild(note("params_hash·action·target 중 일부가 보고되지 않아 승인 요청을 바인딩할 수 없습니다. "
        + "오래된 요청을 잘못 승인하지 않도록 이 화면에서는 처리하지 않습니다.", "lock"));
      return card;
    }

    function binding(reason) {
      return {
        reason: reason,
        expected_params_hash: item.params_hash,
        expected_action: item.action,
        expected_target: item.target
      };
    }

    var label = "대상 " + item.target + " / 조치 " + item.action
      + " / 파라미터 " + item.params_hash;
    var actions = el("div", "approval__actions");
    actions.appendChild(actionRow({
      label: "승인",
      confirm: "승인하면 " + label + " 이(가) 실행 대기로 넘어갑니다.",
      summary: label,
      run: function (reason) {
        return api.post(approveUrl, binding(reason)).then(function (data) {
          var record = isObj(data) && isObj(data.approval) ? data.approval : (isObj(data) ? data : {});
          loadApprovals();
          return "서버가 승인을 기록했습니다. 상태: " + dash(record.status);
        });
      }
    }));
    actions.appendChild(actionRow({
      label: "거부",
      tone: "danger",
      confirm: "거부하면 " + label + " 은(는) 실행되지 않습니다.",
      summary: label,
      run: function (reason) {
        return api.post(denyUrl, binding(reason)).then(function (data) {
          var record = isObj(data) && isObj(data.approval) ? data.approval : (isObj(data) ? data : {});
          loadApprovals();
          return "서버가 거부를 기록했습니다. 상태: " + dash(record.status);
        });
      }
    }));
    card.appendChild(actions);
    return card;
  }

  /* ---------- 변경·이력 ---------- */

  var CHANGE_FIELDS = [
    ["section", "영역"],
    ["base_revision", "기준 리비전"],
    ["reason", "사유"],
    ["created_at", "작성 시각"],
    ["created_by", "작성자"],
    ["approved_at", "승인 시각"],
    ["approved_by", "승인자"],
    ["applied_at", "로컬 저장 시각"],
    ["applied_by", "로컬 저장 수행자"],
    ["deployed_at", "운영 반영 시각"],
    ["deployed_by", "운영 반영 수행자"],
    ["updated_at", "갱신 시각"]
  ];

  /* 감사 값은 텍스트로만 렌더링한다. 객체를 문자열 강제변환해 버리지 않는다. */
  function auditDetailText(value) {
    if (value !== null && typeof value === "object") {
      try { return JSON.stringify(value); }
      catch (error) { return "감사 상세 형식을 표시할 수 없습니다."; }
    }
    return dash(value);
  }

  /* requires_approval은 정책이고 현재 대기 상태가 아니다. */
  function approvalBadgeInfo(change) {
    if (change.requires_approval === false) { return { text: "승인 불필요", tone: "quiet" }; }
    if (change.requires_approval !== true) { return null; }
    if (change.status === "draft") { return { text: "승인 필요", tone: "warn" }; }
    if (typeof change.approved_at === "string" && change.approved_at
      && typeof change.approved_by === "string" && change.approved_by) {
      return { text: "승인 기록 있음", tone: "quiet" };
    }
    return { text: "승인 기록 미확인", tone: "warn" };
  }

  function renderChanges() {
    var changes = asArray(app.state.changes).filter(isObj);
    var box = clear($("changes-list"));
    if (!changes.length) {
      box.appendChild(emptyState("기록된 변경안이 없습니다.",
        "각 영역의 양식에서 변경안을 만들면 여기에서 승인·적용할 수 있습니다."));
    } else {
      changes.forEach(function (change) { box.appendChild(changeCard(change)); });
    }

    var auditBox = clear($("audit-list"));
    var audit = asArray(app.state.audit).filter(isObj);
    if (!audit.length) {
      auditBox.appendChild(emptyState("감사 기록이 없습니다.", "로그인·변경안·승인·적용·운영 반영이 모두 기록됩니다."));
    } else {
      auditBox.appendChild(buildTable([
        { label: "순번", key: "sequence", align: "right", mono: true, header: true },
        { label: "시각", render: function (row) { return stamp(row.at); } },
        { label: "행위자", key: "actor" },
        { label: "이벤트", key: "event", mono: true },
        { label: "상세", render: function (row) { return auditDetailText(row.detail); } }
      ], audit));
    }
  }

  var TLS_FIELDS = [
    ["proven_server_verified", "서버 인증서 검증 증명"],
    ["mode", "TLS 모드"],
    ["enforced_by", "강제 주체"],
    ["insecure_ack", "비보안 접속 승인"],
    ["live_verification_required", "라이브 검증 필요"]
  ];
  var TLS_KNOWN = TLS_FIELDS.map(function (pair) { return pair[0]; });

  function scalarText(value) {
    if (value === true) { return "true"; }
    if (value === false) { return "false"; }
    return dash(value);
  }

  /* 계획(plan)의 안전 정보는 서버가 보고한 값만 표시한다. */
  function planBlock(plan) {
    if (!isObj(plan)) { return null; }
    var box = el("div", "plan");
    box.appendChild(el("h4", "plan__title", "적용 계획"));
    var kv = el("dl", "kv kv--compact");
    if (Object.prototype.hasOwnProperty.call(plan, "live_supported")) {
      kvRow(kv, "운영 반영 지원", plan.live_supported === true ? "지원" : "미지원 (파일 저장까지만)");
    }
    if (Object.prototype.hasOwnProperty.call(plan, "requires_redeploy")) {
      kvRow(kv, "재배포 필요", plan.requires_redeploy === true ? "필요" : "불필요");
    }
    if (typeof plan.summary === "string" && plan.summary) { kvRow(kv, "요약", plan.summary); }

    var tls = plan.tls;
    var tlsWarnings = [];
    if (isObj(tls)) {
      TLS_FIELDS.forEach(function (pair) {
        if (Object.prototype.hasOwnProperty.call(tls, pair[0])) {
          kvRow(kv, pair[1], scalarText(tls[pair[0]]));
        }
      });
      Object.keys(tls).forEach(function (key) {
        if (TLS_KNOWN.indexOf(key) >= 0) { return; }
        var value = tls[key];
        if (isObj(value) || Array.isArray(value)) { return; }
        kvRow(kv, "TLS " + key, scalarText(value));
      });
      if (tls.proven_server_verified !== true) {
        tlsWarnings.push(["TLS 서버 인증서 검증이 증명되지 않았습니다(proven_server_verified가 true가 아님). "
          + "이 계획대로 접속하면 서버 신원을 보장할 수 없습니다.", "bad"]);
      }
      if (tls.insecure_ack === true) {
        tlsWarnings.push(["비보안 접속이 명시적으로 승인(insecure_ack)된 계획입니다. 승인 사유가 감사 기록에 남습니다.", "warn"]);
      }
      if (tls.live_verification_required === true) {
        tlsWarnings.push(["운영 반영 전에 라이브 TLS 검증이 필요합니다. 로컬 저장만으로는 검증되지 않습니다.", "warn"]);
      }
    } else if (typeof tls === "string" && tls) {
      kvRow(kv, "TLS", tls);
    }
    if (kv.childNodes.length) { box.appendChild(kv); }
    tlsWarnings.forEach(function (pair) { box.appendChild(note(pair[0], pair[1])); });

    asArray(plan.steps).forEach(function (step, index) {
      if (index === 0) { box.appendChild(el("h5", "plan__subtitle", "단계")); }
      var line = el("p", "plan__step");
      line.textContent = isObj(step)
        ? dash(step.label || step.name || step.action) + (step.detail ? " — " + String(step.detail) : "")
        : String(step);
      box.appendChild(line);
    });

    var warnings = asArray(plan.warnings).concat(asArray(plan.safety_notes));
    warnings.forEach(function (entry) {
      box.appendChild(note(isObj(entry) ? dash(entry.message || entry.detail) : String(entry), "warn"));
    });

    if (plan.live_supported === false) {
      box.appendChild(note("이 변경은 운영 반영 경로가 없습니다. 로컬 파일 저장 후 배포 파이프라인으로 처리하세요.", "lock"));
    }
    if (plan.requires_redeploy === true) {
      box.appendChild(note("저장만으로는 효력이 없습니다. 수집기/워크로드 재배포가 필요합니다.", "warn"));
    }
    return box.childNodes.length > 1 ? box : null;
  }

  function changeCard(change) {
    var card = el("article", "change");
    var changeId = String(change.id === undefined ? "" : change.id);
    var status = String(change.status);

    var head = el("div", "change__head");
    head.appendChild(chip(change.status, CHANGE_STATUS, CHANGE_TONE));
    head.appendChild(el("span", "change__id", dash(change.id)));
    if (typeof change.live_status === "string" && change.live_status) {
      head.appendChild(chip(change.live_status, LIVE_STATUS, LIVE_TONE));
    } else {
      head.appendChild(el("span", "chip chip--neutral", "운영 반영 보고 없음"));
    }
    var approvalBadge = approvalBadgeInfo(change);
    if (approvalBadge) { head.appendChild(el("span", "tag tag--" + approvalBadge.tone, approvalBadge.text)); }
    card.appendChild(head);

    if (status === "saved_local") {
      card.appendChild(note("로컬 파일에 저장되었습니다. 운영 환경 반영이 아닙니다.", "warn"));
    }
    if (status === "recovery_required") {
      card.appendChild(note("적용이 끝까지 진행되지 않았습니다. 서버 복구 절차를 확인하세요.", "bad"));
    }

    var kv = el("dl", "kv kv--compact");
    CHANGE_FIELDS.forEach(function (pair) {
      if (Object.prototype.hasOwnProperty.call(change, pair[0])) { kvRow(kv, pair[1], change[pair[0]]); }
    });
    card.appendChild(kv);

    if (typeof change.notes === "string" && change.notes) {
      card.appendChild(el("p", "change__notes", change.notes));
    }

    var plan = planBlock(change.plan);
    if (plan) { card.appendChild(plan); }

    var details = el("details", "change__diff");
    details.appendChild(el("summary", null, "변경 내용 보기"));
    var diffBox = el("div", "change__diffbody");
    renderDiff(diffBox, change.diff);
    details.appendChild(diffBox);
    card.appendChild(details);

    var actions = el("div", "change__actions");
    var summaryText = "변경안 " + dash(change.id) + " / 영역 " + dash(change.section);

    if (changeId && status === "draft" && canApprove()) {
      actions.appendChild(actionRow({
        label: "승인",
        summary: summaryText,
        run: function (reason) {
          return api.approve(changeId, reason).then(function (data) { return afterChange(data, "승인 결과"); });
        }
      }));
    }

    if (changeId && status === "approved" && canApply()) {
      actions.appendChild(actionRow({
        label: "로컬 저장 (apply)",
        confirm: "로컬 파일까지만 반영합니다. 운영 환경은 변경되지 않습니다.",
        summary: summaryText,
        run: function (reason) {
          return api.apply(changeId, reason).then(function (data) { return afterChange(data, "로컬 저장 결과"); });
        }
      }));
    }

    if (changeId && status === "saved_local") {
      if (!canApply()) {
        actions.appendChild(note("운영 반영은 관리자 권한이 필요합니다.", "lock"));
      } else if (!session.liveEnabled || !session.liveWrites) {
        var blocked = el("div", "blocked");
        var disabledBtn = el("button", "btn btn--primary", "운영 반영");
        disabledBtn.type = "button";
        disabledBtn.disabled = true;
        disabledBtn.setAttribute("aria-describedby", "deploy-blocked-" + changeId);
        blocked.appendChild(disabledBtn);
        var why = note(!session.liveEnabled
          ? "서버가 라이브 연결 없이 시작되어 운영 반영을 실행할 수 없습니다. 라이브 기동 권한으로 서버를 다시 시작해야 합니다."
          : "라이브 조회는 연결되었지만 쓰기(운영 반영)가 서버 시작 옵션으로 비활성 상태입니다. 별도 기동 권한이 필요합니다.",
          "lock");
        why.id = "deploy-blocked-" + changeId;
        blocked.appendChild(why);
        actions.appendChild(blocked);
      } else {
        actions.appendChild(actionRow({
          label: "운영 반영",
          tone: "danger",
          confirm: "실제 운영 환경을 변경합니다. 되돌리려면 별도 변경안이 필요합니다.",
          summary: summaryText,
          run: function (reason) {
            return api.deploy(changeId, reason).then(function (data) {
              var record = isObj(data) && isObj(data.change) ? data.change : (isObj(data) ? data : {});
              var liveText = typeof record.live_status === "string" && record.live_status
                ? (LIVE_STATUS[record.live_status] || record.live_status) + " (" + record.live_status + ")"
                : "서버가 live_status를 보고하지 않았습니다";
              return reload().then(function () { return "운영 반영 결과: " + liveText; },
                function () { return "운영 반영 결과: " + liveText + " · 상태 재조회 실패"; });
            });
          }
        }));
      }
    }

    if (changeId && canDraft()
      && ["saved_local", "recovered", "recovery_required"].indexOf(status) >= 0) {
      actions.appendChild(actionRow({
        label: "되돌리기 초안 만들기",
        tone: "danger",
        confirm: "이전 값을 복원하는 새 변경안을 만듭니다. 즉시 반영되지 않습니다.",
        summary: summaryText,
        run: function (reason) {
          var base = typeof app.state.revision === "number" ? app.state.revision : null;
          return api.rollback(changeId, reason, base).then(function (data) {
            return afterChange(data, "되돌리기 초안");
          });
        }
      }));
    }

    if (actions.childNodes.length) { card.appendChild(actions); }
    else if (status === "draft" || status === "approved") {
      card.appendChild(note("이 변경안을 진행할 권한이 없습니다.", "lock"));
    }
    return card;
  }

  /* 서버가 보고한 status만 신뢰한다. 성공을 낙관적으로 표시하지 않는다. */
  function afterChange(data, label) {
    var change = isObj(data) && isObj(data.change) ? data.change : (isObj(data) ? data : {});
    var statusText = typeof change.status === "string" && change.status
      ? (CHANGE_STATUS[change.status] || change.status) + " (" + change.status + ")"
      : "서버가 상태를 보고하지 않았습니다";
    return reload().then(function () { return label + ": " + statusText; },
      function () {
        return label + ": " + statusText + " · 상태 재조회에 실패했습니다. 상단에서 다시 읽기를 누르세요.";
      });
  }

  /* ---------- Grafana 차트 링크: 서버가 등록 인덱스와 시간/대상을 다시 검증한다. ---------- */

  function grafanaHttpsUrl(value) {
    if (typeof value !== "string" || value.length > 2048 || /[\s\\]/.test(value)) { return null; }
    var href = safeUrl(value);
    if (!href) { return null; }
    var parsed = new URL(href);
    if (parsed.protocol !== "https:" || parsed.username || parsed.password || parsed.port) { return null; }
    var denied = ["token", "apikey", "api_key", "password", "secret", "x-amz-signature", "authorization"];
    var hasSecret = false;
    parsed.searchParams.forEach(function (_value, key) { if (denied.indexOf(key.toLowerCase()) >= 0) { hasSecret = true; } });
    return hasSecret ? null : parsed.href;
  }

  function renderGrafanaView() {
    app.grafanaRequest += 1;
    var conn = isObj(sections().connections) ? sections().connections : {};
    var dashboards = asArray(conn.grafana_dashboards);
    var select = $("grafana-dashboard");
    var previous = Array.prototype.find.call(select.options, function (option) { return option.value === select.value; });
    var previousUrl = previous ? previous._dashboardUrl : null;
    var previousTarget = $("grafana-target").value;
    clear(select);
    dashboards.forEach(function (entry, index) {
      var label = isObj(entry) && typeof entry.title === "string" ? entry.title : "대시보드 " + (index + 1);
      var option = el("option", null, label);
      option.value = String(index);
      option._dashboardUrl = isObj(entry) && typeof entry.url === "string" ? entry.url : null;
      select.appendChild(option);
    });
    var retained = previousUrl && Array.prototype.find.call(select.options, function (option) { return option._dashboardUrl === previousUrl; });
    select.value = retained ? retained.value : (select.options.length ? select.options[0].value : "");
    var target = clear($("grafana-target"));
    var all = el("option", null, "대시보드 기본 대상");
    all.value = "";
    target.appendChild(all);
    targetList().forEach(function (row) {
      if (!isObj(row) || typeof row.id !== "string" || !/^[A-Za-z0-9_.:-]{1,128}$/.test(row.id)) { return; }
      var choice = el("option", null, row.id);
      choice.value = row.id;
      target.appendChild(choice);
    });
    target.value = Array.prototype.some.call(target.options, function (option) { return option.value === previousTarget; }) ? previousTarget : "";
    $("grafana-link-request").disabled = dashboards.length === 0;
    $("grafana-link-status").textContent = dashboards.length
      ? "등록된 대시보드 " + dashboards.length + "개. 조회 기간과 대상을 선택하세요."
      : "등록된 대시보드가 없습니다. 연결 화면에서 HTTPS 대시보드 주소를 등록하세요.";
    clear($("grafana-link-result"));
  }

  function requestGrafanaLink() {
    var index = $("grafana-dashboard").value;
    var target = $("grafana-target").value;
    var start = $("grafana-period").value;
    var result = clear($("grafana-link-result"));
    var status = $("grafana-link-status");
    var stamp = ++app.grafanaRequest;
    if (!/^[0-9]{1,3}$/.test(index) || !/^[A-Za-z0-9_.:-]{0,128}$/.test(target) ||
        ["now-1h", "now-6h", "now-24h", "now-7d"].indexOf(start) < 0) {
      status.textContent = "대시보드, DB 대상, 조회 기간을 확인하세요.";
      return Promise.resolve(null);
    }
    status.textContent = "등록된 대시보드 링크를 검증 중입니다.";
    // Query paths use validated components plus encodeURIComponent, not safeApiPath.
    var path = "/api/dashboard-link?index=" + encodeURIComponent(index) + "&target="
      + encodeURIComponent(target) + "&from=" + encodeURIComponent(start) + "&to=now";
    return api.get(path).then(function (response) {
      if (app.pane !== "grafana-view" || !session.user || app.grafanaRequest !== stamp) { return null; }
      var href = isObj(response) ? grafanaHttpsUrl(response.url) : null;
      var conn = isObj(sections().connections) ? sections().connections : {};
      var rows = asArray(conn.grafana_dashboards);
      var entry = rows[Number(index)];
      var entryUrl = isObj(entry) ? grafanaHttpsUrl(entry.url) : null;
      var origin = conn.grafana_url ? grafanaHttpsUrl(conn.grafana_url) : entryUrl;
      if (!href || !entryUrl || !origin ||
          new URL(href).origin !== new URL(origin).origin ||
          new URL(entryUrl).origin !== new URL(origin).origin ||
          new URL(href).pathname !== new URL(entryUrl).pathname) {
        status.textContent = "검증할 수 없는 Grafana 주소입니다. 연결 설정을 확인하세요.";
        return null;
      }
      result.appendChild(linkOrText("Grafana에서 차트 열기 (새 탭)", href));
      status.textContent = "링크를 만들었습니다. 차트 표시와 실제 데이터는 Grafana에서 확인하세요.";
      return href;
    }, function (error) {
      if (app.pane === "grafana-view" && app.grafanaRequest === stamp) { status.textContent = errorText(error); }
      return null;
    });
  }

  /* ---------- EKS / Prometheus: explicit view or refresh only ---------- */
  function renderPlatformHealth() {
    var h = app.platformHealth;
    var result = h.data;
    var status = $("platform-health-status");
    clear(status);
    $("platform-health-reload").disabled = h.busy;
    var findings = clear($("platform-health-findings"));
    var items = clear($("platform-health-items"));
    if (h.busy) { status.textContent = "관리 상태를 읽고 있습니다. 노드나 Pod는 변경하지 않습니다."; }
    else if (h.error) { status.textContent = h.error; }
    else if (!result) { status.textContent = "화면을 열거나 다시 읽기를 눌러 조회합니다. 미조회는 정상이 아닙니다."; }
    if (!isObj(result)) { return; }
    var coverage = isObj(result.coverage) ? result.coverage : {};
    status.appendChild(el("p", null, "상태: " + dash(result.status) + " · 조회시각: " + dash(result.updated_at)));
    if (coverage.gate_note) { status.appendChild(el("p", null, String(coverage.gate_note))); }
    if (coverage.note) { status.appendChild(el("p", null, String(coverage.note))); }
    if (isObj(result.origin) && result.origin.note) { status.appendChild(el("p", null, String(result.origin.note))); }
    if (isObj(result.verification) && result.verification.note) { status.appendChild(el("p", null, String(result.verification.note))); }
    asArray(result.findings).filter(isObj).forEach(function (finding) {
      var block = el("div", "block");
      block.appendChild(el("h3", null, dash(finding.title)));
      block.appendChild(el("p", null, dash(finding.statement)));
      var checks = el("ul");
      asArray(finding.recommended_check).forEach(function (text) { checks.appendChild(el("li", null, String(text))); });
      block.appendChild(checks);
      if (finding.not_concluded) { block.appendChild(el("p", "hint", String(finding.not_concluded))); }
      findings.appendChild(block);
    });
    asArray(result.items).filter(isObj).forEach(function (row) {
      var block = el("div", "setting");
      block.appendChild(el("h3", null, dash(row.label)));
      var dimensions = isObj(row.dimensions) ? Object.keys(row.dimensions).sort().map(function (key) { return key + "=" + row.dimensions[key]; }).join(", ") : "";
      if (dimensions) { block.appendChild(el("p", null, dimensions)); }
      var usable = row.status === "ok" && typeof row.value === "number" && Number.isFinite(row.value);
      block.appendChild(el("p", null, usable ? String(row.value) + " " + dash(row.unit) : "미확인: " + dash(row.unknown_reason || row.status)));
      block.appendChild(el("p", "hint", "원본 수집 시각: " + dash(row.observed_at_utc)));
      asArray(row.notes).forEach(function (text) { block.appendChild(el("p", "hint", String(text))); });
      items.appendChild(block);
    });
  }
  function loadPlatformHealth() {
    if (!session.user || app.platformHealth.busy) { return Promise.resolve(null); }
    var h = app.platformHealth;
    var stamp = ++h.request;
    h.busy = true; h.error = ""; h.data = null;
    renderPlatformHealth();
    return api.get("/api/platform-health").then(function (data) {
      if (!session.user || app.platformHealth !== h || h.request !== stamp) { return null; }
      if (!isObj(data) || data.schema_version !== "dbops.console.platform_health/v1") { throw new Error("관리 상태 응답 형식을 확인할 수 없습니다."); }
      h.data = data; return data;
    }).catch(function (error) {
      if (app.platformHealth === h && h.request === stamp) { h.error = errorText(error); }
      if (error.status === 401) { toLogin("세션이 만료되었습니다. 다시 로그인하세요."); }
      return null;
    }).finally(function () {
      if (app.platformHealth === h && h.request === stamp) { h.busy = false; renderPlatformHealth(); }
    });
  }

  /* ---------- 연결 ---------- */

  function renderConnections() {
    var box = clear($("connections-links"));
    var connections = isObj(sections().connections) ? sections().connections : null;
    if (!connections) {
      box.appendChild(unavailableBlock("unknown", "", "서버가 connections 섹션을 보고하지 않았습니다."));
      show($("connections-form-block"), false);
      return;
    }
    var list = el("ul", "linklist");
    [["Grafana", connections.grafana_url], ["CloudWatch", connections.cloudwatch_url],
      ["Prometheus", connections.prometheus_url], ["AgentCore", connections.agentcore_url]
    ].forEach(function (pair) {
      var li = el("li");
      li.appendChild(el("span", "linklist__label", pair[0]));
      if (typeof pair[1] === "string" && pair[1]) { li.appendChild(linkOrText(pair[1], pair[1])); }
      else { li.appendChild(el("span", "nodata", "미설정")); }
      list.appendChild(li);
    });
    var regionItem = el("li");
    regionItem.appendChild(el("span", "linklist__label", "AWS 리전"));
    regionItem.appendChild(el("span", "is-mono", dash(connections.aws_region)));
    list.appendChild(regionItem);
    box.appendChild(list);

    var dashboards = asArray(connections.grafana_dashboards);
    box.appendChild(el("h3", "block__subhead", "Grafana 대시보드"));
    if (!dashboards.length) {
      box.appendChild(emptyState("등록된 대시보드 링크가 없습니다.", "아래 양식에서 제목과 URL을 등록할 수 있습니다."));
    } else {
      var dashList = el("ul", "linklist linklist--dense");
      dashboards.forEach(function (entry) {
        var li = el("li");
        if (isObj(entry)) { li.appendChild(linkOrText(entry.title || entry.label, entry.url)); }
        else { li.appendChild(linkOrText(null, entry)); }
        dashList.appendChild(li);
      });
      box.appendChild(dashList);
    }

    $("c-grafana").value = typeof connections.grafana_url === "string" ? connections.grafana_url : "";
    $("c-region").value = typeof connections.aws_region === "string" ? connections.aws_region : "";
    $("c-agentcore").value = typeof connections.agentcore_url === "string" ? connections.agentcore_url : "";
    $("c-cloudwatch").value = typeof connections.cloudwatch_url === "string" ? connections.cloudwatch_url : "";
    $("c-prometheus").value = typeof connections.prometheus_url === "string" ? connections.prometheus_url : "";
    $("c-dashboards").value = dashboards.map(function (entry) {
      if (isObj(entry)) {
        var title = entry.title || entry.label || "";
        return title ? title + " | " + dash(entry.url) : dash(entry.url);
      }
      return String(entry);
    }).join("\n");
    show($("connections-form-block"), canDraft());
    show($("connections-readonly"), !canDraft());
  }

  function parseDashboards(text) {
    return String(text).split(/\r?\n/).map(function (line) { return line.trim(); })
      .filter(function (line) { return line !== ""; })
      .map(function (line) {
        var parts = line.split("|");
        if (parts.length >= 2) { return { title: parts[0].trim(), url: parts.slice(1).join("|").trim() }; }
        return { title: "", url: line };
      });
  }

  /* ---------- 변경안 제출 ---------- */

  function submitDraft(section, payload, reason) {
    if (typeof app.state.revision !== "number") {
      return Promise.reject(new ApiError("no_revision",
        "현재 리비전을 알 수 없어 변경안을 만들 수 없습니다. 상태를 다시 읽으세요.", 0));
    }
    return api.draft({
      section: section,
      payload: payload,
      base_revision: app.state.revision,
      reason: reason
    }).then(function (data) {
      var change = isObj(data) && isObj(data.change) ? data.change : {};
      var statusText = typeof change.status === "string" ? change.status : "상태 미보고";
      var approvalText = change.requires_approval === true ? " · 승인 필요" : "";
      var tail = "변경안 " + dash(change.id) + " 생성 (" + statusText + ")" + approvalText
        + ". 아직 파일도 운영 환경도 변경되지 않았습니다.";
      return reload().then(function () { return tail + " 변경·이력에서 진행하세요."; },
        function () { return tail + " 상태 재조회 실패 — 상단에서 다시 읽기를 누르세요."; });
    });
  }

  function wireDraftForm(options) {
    var form = $(options.formId);
    if (!form) { return; }
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      var built;
      try { built = options.build(); }
      catch (error) {
        setFormMsg(options.msgId, "error", error && error.message ? error.message : "입력값을 확인하세요.");
        return;
      }
      var reason = String(built.reason || "").trim();
      if (!reason) { setFormMsg(options.msgId, "error", "변경 사유는 필수입니다."); return; }
      setFormMsg(options.msgId, "busy", "서버 검증 중…");
      var submit = form.querySelector('button[type="submit"]');
      if (submit) { submit.disabled = true; }
      submitDraft(options.section, built.payload, reason).then(function (text) {
        if (submit) { submit.disabled = false; }
        setFormMsg(options.msgId, "ok", text);
        if (options.after) { options.after(form); }
      }, function (error) {
        if (submit) { submit.disabled = false; }
        setFormMsg(options.msgId, "error", errorText(error));
        if (error.status === 409) { reload(); }
      });
    });
  }

  function intField(id, label) {
    var raw = $(id).value.trim();
    if (raw === "") { throw new Error(label + " 값을 입력하세요."); }
    var value = Number(raw);
    if (!Number.isInteger(value) || value <= 0) { throw new Error(label + "은(는) 1 이상의 정수여야 합니다."); }
    return value;
  }

  /* ---------- 실제 수집 지표 기반 수동 진단 ---------- */
  /* 근거가 없거나 모호하면 AI 요약을 호출하지 않는다. UI는 이를 정상으로 보이게 해서는 안 된다. */
  var DIAGNOSIS_NO_AI_STATUS = {
    down: true, stale: true, missing: true, ambiguous_series: true, insufficient_evidence: true
  };
  var DIAGNOSIS_NOTE_MAX = 20;
  var DIAGNOSIS_NOTE_LEN = 500;

  function diagnosisText(value) {
    if (typeof value === "string") { return value.trim(); }
    if (value === null || value === undefined) { return ""; }
    if (typeof value === "object") {
      try { return String(JSON.stringify(value)).trim(); } catch (err) { return ""; }
    }
    return String(value).trim();
  }

  function diagnosisAnswerText(result) {
    var answer = typeof result.answer === "string" ? result.answer.trim() : "";
    if (answer !== "") { return answer; }
    var reason = diagnosisText(result.reason);
    if (reason !== "") { return reason; }
    var status = typeof result.status === "string" ? result.status : "";
    if (DIAGNOSIS_NO_AI_STATUS[status] === true) {
      return "근거 상태가 " + status + " 이므로 AI 요약을 호출하지 않았습니다. "
        + "데이터 없음은 정상이라는 뜻이 아니므로 아래 참고 사항과 실제 수집 근거를 확인하세요.";
    }
    return "분석 응답이 없습니다. 데이터 없음은 정상이라는 뜻이 아니므로 아래 참고 사항과 실제 수집 근거를 확인하세요.";
  }

  function diagnosisNoteList(raw) {
    var items = [];
    if (typeof raw === "string") { items = [raw]; } else if (Array.isArray(raw)) { items = raw; } else if (raw !== null && raw !== undefined && typeof raw === "object") { items = [raw]; }
    var out = [];
    items.forEach(function (item) {
      var text = diagnosisText(item);
      if (text === "") { return; }
      if (text.length > DIAGNOSIS_NOTE_LEN) { text = text.slice(0, DIAGNOSIS_NOTE_LEN) + "…"; }
      out.push(text);
    });
    return out;
  }

  /* textContent 전용. innerHTML 을 사용하지 않는다. */
  function renderDiagnosisNotes(node, raw) {
    var notes = diagnosisNoteList(raw);
    if (!notes.length) { return; }
    node.appendChild(el("h4", "block__subhead", "참고 사항"));
    var list = el("ul", "diagnosis-notes");
    notes.slice(0, DIAGNOSIS_NOTE_MAX).forEach(function (text) {
      list.appendChild(el("li", "diagnosis-notes__item", text));
    });
    if (notes.length > DIAGNOSIS_NOTE_MAX) {
      list.appendChild(el("li", "diagnosis-notes__item",
        "참고 사항 " + (notes.length - DIAGNOSIS_NOTE_MAX) + "건은 아래 실제 수집 근거에서 확인하세요."));
    }
    node.appendChild(list);
  }

  function fleetObservation(value) {
    if (typeof value === "number" && Number.isFinite(value)) {
      try { return new Date(value * 1000).toISOString(); } catch (ignore) { return "시각 확인 불가"; }
    }
    return diagnosisText(value) || "시각 확인 불가";
  }
  function fleetRows(node, title, rows, emptyText) {
    rows = asArray(rows).filter(isObj);
    node.appendChild(el("h4", "block__subhead", title + " (" + rows.length + ")"));
    if (!rows.length) { node.appendChild(el("p", "nodata", emptyText)); return; }
    var wrap = el("div", "tablewrap diagnosis-fleet");
    wrap.setAttribute("tabindex", "0"); wrap.setAttribute("role", "region"); wrap.setAttribute("aria-label", title);
    var table = el("table", "table");
    var thead = el("thead"), head = el("tr");
    ["서버", "DB 엔진", "측정값", "관측 시각", "판정·추가 확인"].forEach(function (title) {
      var th = el("th", null, title); th.setAttribute("scope", "col"); head.appendChild(th);
    });
    thead.appendChild(head); table.appendChild(thead);
    var body = el("tbody");
    rows.forEach(function (row) {
      var tr = el("tr");
      var unit = {percent:"%",per_second:"건/초 (5분 평균)",percent_of_one_core:"% (코어 1개 기준)"}[row.unit] || dash(row.unit);
      var value = typeof row.value === "number" && Number.isFinite(row.value) ? String(row.value) + " " + unit : "판정 불가";
      var state = {ok:"측정값 확인",missing:"데이터 없음",stale:"오래된 데이터",down:"수집 중단",ambiguous_series:"대상 계열 불명확",metric_unsupported:"지표 미지원",identifier_unmapped:"인스턴스 연결 없음",query_failed:"조회 실패",skipped_limit:"조회 상한으로 미검사",deadline:"시간 상한으로 미검사",engine_filtered:"엔진 범위 제외",not_in_diagnosis_config:"진단 미연결"}[row.status] || dash(row.status);
      var noteText = [state, diagnosisText(row.reason), diagnosisNoteList(row.notes).join(" · "), diagnosisText(row.recommendation)].filter(Boolean).join(" · ");
      [dash(row.target_id || row.id), policyEngineLabel(row.engine), value, fleetObservation(row.observed_at), noteText].forEach(function (text) { tr.appendChild(el("td", null, text)); });
      body.appendChild(tr);
    });
    table.appendChild(body); wrap.appendChild(table); node.appendChild(wrap);
  }
  function renderFleetDiagnosis(node, result) {
    if (result.status === "clarification_needed") {
      var clarification = isObj(result.clarification) ? result.clarification : {};
      node.appendChild(note(diagnosisText(clarification.message) || "질문 조건을 명확히 해 주세요. 조건을 추측해 실행하지 않았습니다.", "warn"));
      var examples = el("ul", "diagnosis-notes");
      asArray(clarification.supported).filter(isObj).forEach(function (item) { examples.appendChild(el("li", null, diagnosisText(item.example_question) || diagnosisText(item.title))); });
      node.appendChild(examples); return;
    }
    var interpreted = isObj(result.criteria) ? result.criteria : {};
    var coverage = isObj(result.coverage) ? result.coverage : {};
    var counts = isObj(result.counts) ? result.counts : {};
    node.appendChild(el("h4", "block__subhead", "해석한 검색 조건"));
    node.appendChild(el("p", null, [dash(interpreted.title), dash(interpreted.operator), dash(interpreted.threshold), dash(interpreted.unit)].join(" ")));
    if (interpreted.semantic) { node.appendChild(el("p", "hint", diagnosisText(interpreted.semantic))); }
    node.appendChild(el("p", null, "등록 모집단 " + dash(coverage.inventory_total) + "개 · 진단 연결 " + dash(coverage.registered_targets)
      + "개 · 미연결 " + asArray(coverage.unregistered).length + "개 · 검사 " + dash(counts.evaluated) + "개"));
    if (coverage.complete !== true) { node.appendChild(note("전체 모집단 또는 수집 근거 확인이 완료되지 않았습니다. 아래 판정 불가·미연결 서버를 제외하고 정상이라고 해석하지 마세요.", "warn")); }
    if (counts.truncated) { node.appendChild(note("조회 상한으로 일부 서버를 검사하지 못했습니다. 결과는 전체 서버 검사 완료가 아닙니다.", "warn")); }
    node.appendChild(note("조건에 맞는 서버는 조치 검토 후보입니다. CPU 임계값 초과만으로 장애나 튜닝 필요를 단정하지 않으며, 실제 조치 전 원인과 영향 확인이 필요합니다.", null));
    fleetRows(node, "조건 충족 서버", result.candidates, "확인된 수집 근거에서 조건을 충족한 서버가 없습니다. 판정 불가 목록도 확인하세요.");
    fleetRows(node, "판정 불가·미검사 서버", result.undetermined, "백엔드가 보고한 판정 불가 서버가 없습니다. 모집단 확인 상태는 별도입니다.");
    fleetRows(node, "조건 적용 제외 서버", result.excluded, "백엔드가 보고한 조건 적용 제외 서버가 없습니다.");
    if (asArray(coverage.unregistered).length) { fleetRows(node, "관리 대상 중 진단 미연결", coverage.unregistered, ""); }
    var rest = el("details");
    rest.appendChild(el("summary", null, "조건 미충족 서버 (" + asArray(result.not_candidates).length + ")"));
    fleetRows(rest, "조건 미충족", result.not_candidates, "확인된 조건 미충족 서버가 없습니다."); node.appendChild(rest);
    var summary = isObj(result.summary) ? result.summary : {};
    node.appendChild(el("h4", "block__subhead", "AI 검토 의견"));
    node.appendChild(el("pre", "diagnosis-answer", diagnosisText(summary.answer) || diagnosisText(result.answer) || diagnosisText(summary.reason) || "AI 요약이 없습니다. 위 조건 판정과 근거를 확인하세요."));
    node.appendChild(el("p", "hint", summary.model_called === true ? "모델 요약 호출됨. 서버 분류와 수치 비교는 고정 조건으로 계산했습니다." : "모델 요약 호출 성공은 확인되지 않았습니다. 조건 검색과 AI 호출 상태는 별개입니다."));
  }
  function renderDiagnosisRecord(node, entry) {
    clear(node);
    if (!isObj(entry)) { return; }
    var result = isObj(entry.result) ? entry.result : {};
    node.appendChild(el("h3", "block__subhead", (result.scope === "fleet" ? "전체 서버 진단" : dash(entry.target_id)) + " · " + dash(entry.at)));
    node.appendChild(el("p", null, "상태: " + dash(result.status) + " · 읽기 전용"));
    node.appendChild(el("p", null, entry.question));
    if (result.scope === "fleet") { renderFleetDiagnosis(node, result); }
    else {
      var answer = el("pre", "diagnosis-answer", diagnosisAnswerText(result));
      node.appendChild(answer);
    }
    renderDiagnosisNotes(node, result.notes);
    var details = el("details");
    details.appendChild(el("summary", null, "실제 수집 근거와 호출 사용량"));
    details.appendChild(el("pre", "diagnosis-evidence", JSON.stringify(result.scope === "fleet" ? result : {evidence:result.evidence, usage:result.usage, source:result.source}, null, 2)));
    node.appendChild(details);
  }
  function diagnosisScopeState() {
    var data = app.state && isObj(app.state.diagnosis) ? app.state.diagnosis : {};
    var fleet = $("diagnosis-scope").value === "fleet";
    var engine = $("diagnosis-engine").value || "all";
    var targets = asArray(data.targets);
    var count = targets.filter(function (t) { return engine === "all" || t.engine === engine; }).length;
    show($("diagnosis-target-field"), !fleet);
    show($("diagnosis-engine-field"), fleet);
    $("diagnosis-target").required = !fleet;
    $("diagnosis-target").disabled = fleet || app.diagnosisBusy;
    $("diagnosis-scope").disabled = app.diagnosisBusy;
    $("diagnosis-engine").disabled = app.diagnosisBusy;
    $("diagnosis-example-cpu").disabled = app.diagnosisBusy;
    $("diagnosis-example-slow").disabled = app.diagnosisBusy;
    $("diagnosis-coverage").textContent = fleet
      ? "진단 연결에 등록된 " + targets.length + "개 중 선택 엔진 " + count + "개가 조회 범위입니다. 미연결 서버까지 검사한 것으로 보지 않습니다. CPU는 연결된 RDS 인스턴스의 최근 5분 평균 사용률이며, 슬로 쿼리는 최근 5분 평균 초당 발생률입니다. 조건 충족만으로 조치 필요를 단정하지 않습니다."
      : "선택한 서버의 최신 수집 근거로 분석합니다. 질문 예시 버튼은 전체 서버 범위와 질문을 설정하며 자동 실행하지 않습니다.";
    $("diagnosis-submit").textContent = fleet ? "전체 서버 조건 분석" : "현재 상태 분석";
    $("diagnosis-submit").disabled = app.diagnosisBusy || !data.configured || !canRefresh() || (fleet ? count === 0 : !$("diagnosis-target").value);
  }
  function renderDiagnosis() {
    if (!$("diagnosis-target")) { return; }
    var data = app.state && isObj(app.state.diagnosis) ? app.state.diagnosis : {};
    var select = $("diagnosis-target"), previous = select.value;
    clear(select);
    asArray(data.targets).forEach(function (target) {
      var option = el("option", null, target.id + " · " + policyEngineLabel(target.engine));
      option.value = target.id; select.appendChild(option);
    });
    if (asArray(data.targets).some(function (t) { return t.id === previous; })) { select.value = previous; }
    var engines = ["mysql", "postgresql", "redis", "sqlserver", "oracle", "dynamodb"];
    asArray(data.targets).forEach(function (t) { if (engines.indexOf(t.engine) < 0) { engines.push(t.engine); } });
    var picker = $("diagnosis-engine"), selectedEngine = picker.value || "all";
    clear(picker);
    ["all"].concat(engines).forEach(function (engine) {
      var count = asArray(data.targets).filter(function (t) { return engine === "all" || t.engine === engine; }).length;
      var option = el("option", null, (engine === "all" ? "전체 엔진" : policyEngineLabel(engine)) + " (" + count + ")");
      option.value = engine; picker.appendChild(option);
    });
    picker.value = selectedEngine;
    $("diagnosis-status").textContent = data.configured
      ? "분석 연결 설정됨. 실행 결과로 데이터 수집 및 모델 호출 성공을 확인하세요."
      : "진단 연결 미설정. 추가 적용 스크립트의 상태 점검 결과를 확인하세요.";
    diagnosisScopeState();
    var history = clear($("diagnosis-history"));
    asArray(data.history).forEach(function (entry) {
      var detail = el("details");
      var title = isObj(entry.result) && entry.result.scope === "fleet" ? "전체 서버" : dash(entry.target_id);
      detail.appendChild(el("summary", null, dash(entry.at) + " · " + title));
      var body = el("div"); renderDiagnosisRecord(body,entry);detail.appendChild(body);history.appendChild(detail);
    });
    if (!history.childNodes.length) { history.appendChild(el("p", "nodata", "기록된 진단이 없습니다.")); }
  }
  function wireDiagnosis() {
    var form = $("diagnosis-form");
    if (!form) { return; }
    $("diagnosis-scope").addEventListener("change", diagnosisScopeState);
    $("diagnosis-engine").addEventListener("change", diagnosisScopeState);
    $("diagnosis-target").addEventListener("change", diagnosisScopeState);
    function example(engine, question) {
      if (app.diagnosisBusy) { return; }
      $("diagnosis-scope").value = "fleet";
      $("diagnosis-engine").value = engine;
      $("diagnosis-question").value = question;
      diagnosisScopeState();
      $("diagnosis-question").focus();
    }
    $("diagnosis-example-cpu").addEventListener("click", function () {
      example("all", "지금 CPU 사용량이 30% 넘는 서버 중에서 조치를 검토해 볼 만한 서버와 근거를 알려줘.");
    });
    $("diagnosis-example-slow").addEventListener("click", function () {
      example("mysql", "MySQL 서버 중에서 slow query가 초당 1개 이상 발생하는 곳이 있나? 최근 5분 평균 발생률과 추가 확인 사항을 알려줘.");
    });
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      if (app.diagnosisBusy || !canRefresh()) { return; }
      var target = $("diagnosis-target").value, question = $("diagnosis-question").value.trim();
      var fleet = $("diagnosis-scope").value === "fleet";
      if ((!fleet && !target) || !question) { setFormMsg("diagnosis-msg","error","대상 범위와 질문을 입력하세요.");return; }
      var payload = fleet ? {scope:"fleet",engine:$("diagnosis-engine").value || "all",question:question}
        : {target_id:target,question:question};
      app.diagnosisBusy = true;
      diagnosisScopeState();
      clear($("diagnosis-result"));
      setFormMsg("diagnosis-msg","busy","등록 범위의 수집 데이터를 확인하고 분석 중입니다. 중복 요청하지 마세요.");
      api.post("/api/diagnoses",payload).then(function (response) {
        if (!session.user) { return; }
        renderDiagnosisRecord($("diagnosis-result"),response.diagnosis);
        setFormMsg("diagnosis-msg","ok","요청이 종료되었습니다. 아래 결과 상태와 실제 근거를 확인하세요.");
        return reload();
      }).catch(function (error) {
        setFormMsg("diagnosis-msg","error",errorText(error));
      }).finally(function () { app.diagnosisBusy = false; renderDiagnosis(); });
    });
  }

  /* ---------- 전체 렌더 ---------- */

  function renderAll() {
    renderTopbar();
    renderOverview();
    renderTargets();
    renderIntervals();
    renderScripts();
    renderSettings();
    renderPolicies();
    renderActivities();
    renderExecutions();
    renderDiagnosis();
    renderChanges();
    renderConnections();
    renderGrafanaView();
    renderPlatformHealth();
    var revision = typeof app.state.revision === "number" ? String(app.state.revision) : "-";
    Array.prototype.forEach.call(document.querySelectorAll(".rev-badge"), function (node) {
      node.textContent = revision;
    });
    app.approvals.loaded = false;
    if (app.pane === "executions") { loadApprovals(); }
  }

  function reload() {
    return api.state().then(function (data) {
      app.state = data;
      setGlobalError(null);
      renderAll();
      return data;
    }, function (error) {
      if (error.status === 401) { toLogin("세션이 만료되었습니다. 다시 로그인하세요."); }
      else { setGlobalError(error); }
      throw error;
    });
  }

  /* ---------- 화면 전환 ---------- */

  function toLogin(message) {
    session.user = null;
    session.csrf = "";
    session.liveEnabled = false;
    session.liveWrites = false;
    app.state = null;
    app.grafanaRequest += 1;
    app.platformHealth = { data: null, busy: false, request: app.platformHealth.request + 1, error: "" };
    clear($("grafana-link-result"));
    clear($("platform-health-findings"));
    clear($("platform-health-items"));
    clear($("platform-health-status"));
    app.activityRequest += 1;
    clear($("activity-detail"));
    clear($("activity-list"));
    clear($("diagnosis-result"));
    clear($("diagnosis-history"));
    document.body.setAttribute("data-view", "login");
    show($("boot-pane"), false);
    show($("shell"), false);
    show($("login-pane"), true);
    show($("login-retry"), false);
    show($("boot-retry"), false);
    if (message) {
      var box = $("login-msg");
      box.className = "msg msg--error";
      box.textContent = message;
      show(box, true);
    }
    var username = $("login-username");
    if (username) { username.focus(); }
  }

  function toConsole() {
    document.body.setAttribute("data-view", "console");
    show($("boot-pane"), false);
    show($("login-pane"), false);
    show($("boot-retry"), false);
    show($("login-retry"), false);
    show($("shell"), true);
    setPane(paneFromHash());
  }

  function adoptSession(data) {
    session.user = isObj(data.user) ? data.user : null;
    session.csrf = typeof data.csrf_token === "string" ? data.csrf_token : "";
    session.liveEnabled = data.live_enabled === true;
  }

  /* ---------- 이벤트 배선 ---------- */

  function wire() {
    wireDiagnosis();
    wireActivities();
    $("platform-health-reload").addEventListener("click", loadPlatformHealth);
    $("grafana-link-request").addEventListener("click", requestGrafanaLink);
    $("grafana-dashboard").addEventListener("change", function () { app.grafanaRequest += 1; clear($("grafana-link-result")); });
    $("grafana-target").addEventListener("change", function () { app.grafanaRequest += 1; clear($("grafana-link-result")); });
    $("grafana-period").addEventListener("change", function () { app.grafanaRequest += 1; clear($("grafana-link-result")); });
    $("policy-engine").addEventListener("change", filterPolicyEngine);
    $("login-form").addEventListener("submit", function (event) {
      event.preventDefault();
      var username = $("login-username").value.trim();
      var password = $("login-password").value;
      var box = $("login-msg");
      if (!username || !password) {
        box.className = "msg msg--error";
        box.textContent = "사용자 ID와 비밀번호를 모두 입력하세요.";
        show(box, true);
        return;
      }
      box.className = "msg msg--busy";
      box.textContent = "인증 중…";
      show(box, true);
      $("login-submit").disabled = true;
      api.login({ username: username, password: password }).then(function (data) {
        $("login-submit").disabled = false;
        adoptSession(data);
        $("login-password").value = "";
        show(box, false);
        return reload().then(toConsole, function (error) {
          box.className = "msg msg--error";
          box.textContent = "로그인은 성공했지만 서버 상태를 읽지 못했습니다: " + errorText(error)
            + " 서버 로그를 확인한 뒤 아래 버튼으로 다시 시도하세요.";
          show(box, true);
          show($("login-retry"), true);
        });
      }, function (error) {
        $("login-submit").disabled = false;
        box.className = "msg msg--error";
        box.textContent = errorText(error);
        show(box, true);
        $("login-password").value = "";
        $("login-password").focus();
      });
    });

    $("btn-logout").addEventListener("click", function () {
      api.logout().then(function () { toLogin("로그아웃했습니다."); }, function (error) {
        if (error.status === 401) { toLogin("세션이 이미 종료되었습니다."); }
        else { setGlobalError(error); }
      });
    });

    $("btn-reload").addEventListener("click", function () {
      var button = $("btn-reload");
      button.disabled = true;
      announce("상태를 다시 읽습니다.");
      reload().then(function () {
        button.disabled = false;
        announce("상태를 다시 읽었습니다.");
      }, function () { button.disabled = false; });
    });

    window.addEventListener("hashchange", function () {
      if (document.body.getAttribute("data-view") === "console") { setPane(paneFromHash()); }
    });

    $("boot-retry").addEventListener("click", function () {
      var button = $("boot-retry");
      button.disabled = true;
      $("boot-sub").textContent = "상태를 다시 읽는 중…";
      reload().then(function () {
        button.disabled = false;
        show(button, false);
        toConsole();
      }, function (error) {
        button.disabled = false;
        $("boot-sub").textContent = errorText(error);
      });
    });

    $("login-retry").addEventListener("click", function () {
      var button = $("login-retry");
      button.disabled = true;
      reload().then(function () {
        button.disabled = false;
        show(button, false);
        show($("login-msg"), false);
        toConsole();
      }, function (error) {
        button.disabled = false;
        var box = $("login-msg");
        box.className = "msg msg--error";
        box.textContent = errorText(error);
        show(box, true);
      });
    });

    $("exec-filter").addEventListener("change", renderExecutions);
    $("btn-approvals-reload").addEventListener("click", loadApprovals);

    $("s-path").addEventListener("change", function () {
      app.scriptDirty = false;
      loadScriptIntoEditor($("s-path").value, true);
      clear($("script-diff"));
      setFormMsg("script-msg", "ok", "");
    });
    $("s-content").addEventListener("input", function () { app.scriptDirty = true; });
    $("s-revert").addEventListener("click", function () {
      app.scriptDirty = false;
      loadScriptIntoEditor($("s-path").value, true);
      clear($("script-diff"));
      setFormMsg("script-msg", "ok", "서버 내용으로 되돌렸습니다. 아직 제출하지 않았습니다.");
    });
    $("set-revert").addEventListener("click", function () {
      renderSettings();
      setFormMsg("settings-msg", "ok", "입력을 서버 값으로 초기화했습니다.");
    });

    wireDraftForm({
      formId: "target-register-form", msgId: "target-register-msg", section: "targets",
      build: function () {
        var id = $("t-id").value.trim();
        var host = $("t-host").value.trim();
        var secret = $("t-secret").value.trim();
        if (!id) { throw new Error("대상 ID를 입력하세요."); }
        if (!host) { throw new Error("호스트를 입력하세요."); }
        if (!secret) { throw new Error("시크릿 이름을 입력하세요."); }
        var port = Number($("t-port").value);
        if (!Number.isInteger(port) || port < 1 || port > 65535) {
          throw new Error("포트는 1~65535 사이의 정수여야 합니다.");
        }
        return {
          reason: $("t-reason").value,
          payload: {
            operation: "register",
            target: {
              id: id, engine: $("t-engine").value, host: host, port: port,
              database: $("t-database").value.trim(), secret_name: secret, grade: $("t-grade").value
            }
          }
        };
      },
      after: function (form) { form.reset(); }
    });

    wireDraftForm({
      formId: "target-remove-form", msgId: "target-remove-msg", section: "targets",
      build: function () {
        var id = $("t-remove-id").value;
        if (!id) { throw new Error("해제할 대상을 선택하세요."); }
        /* service.py 는 set(payload) != {"operation","id"} 이면 invalid_target_operation 으로 거부한다.
           키를 더 보내도, target 으로 보내도 실패하므로 정확히 두 키만 보낸다. */
        return { reason: $("t-remove-reason").value, payload: { operation: "remove", id: id } };
      },
      after: function () { $("t-remove-reason").value = ""; }
    });

    wireDraftForm({
      formId: "intervals-form", msgId: "intervals-msg", section: "intervals",
      build: function () {
        var timezone = $("i-daily-tz").value.trim();
        var time = $("i-daily-time").value.trim();
        if ($("i-daily-enabled").checked) {
          if (!/^\d{2}:\d{2}$/.test(time)) { throw new Error("일일 실행 시각을 HH:MM 형식으로 입력하세요."); }
          if (!timezone) { throw new Error("일일 수집을 사용하려면 타임존을 입력하세요."); }
        }
        return {
          reason: $("i-reason").value,
          payload: {
            realtime: intField("i-realtime", "실시간 주기"),
            standard: intField("i-standard", "표준 주기"),
            deep: intField("i-deep", "심층 주기"),
            daily: { enabled: $("i-daily-enabled").checked, time: time, timezone: timezone }
          }
        };
      },
      after: function () { $("i-reason").value = ""; }
    });

    $("script-form").addEventListener("submit", function (event) {
      event.preventDefault();
      var path = $("s-path").value;
      var reason = $("s-reason").value.trim();
      if (!path) { setFormMsg("script-msg", "error", "편집할 파일을 선택하세요."); return; }
      if (!reason) { setFormMsg("script-msg", "error", "변경 사유는 필수입니다."); return; }
      var current = findScript(path);
      if (current && typeof current.content === "string" && current.content === $("s-content").value) {
        setFormMsg("script-msg", "error", "서버 내용과 동일합니다. 변경할 내용을 입력하세요.");
        return;
      }
      if (typeof app.state.revision !== "number") {
        setFormMsg("script-msg", "error", "현재 리비전을 알 수 없습니다. 상태를 다시 읽으세요.");
        return;
      }
      setFormMsg("script-msg", "busy", "서버 검증 중…");
      var keepContent = $("s-content").value;
      api.draft({
        section: "scripts",
        payload: { path: path, content: keepContent },
        base_revision: app.state.revision,
        reason: reason
      }).then(function (data) {
        var change = isObj(data) && isObj(data.change) ? data.change : {};
        var diffBox = clear($("script-diff"));
        diffBox.appendChild(el("h3", "block__subhead", "초안 " + dash(change.id) + " 차이"));
        var body = el("div");
        renderDiff(body, change.diff);
        diffBox.appendChild(body);
        setFormMsg("script-msg", "ok", "초안 " + dash(change.id) + " 생성 (" + dash(change.status)
          + "). 파일은 아직 변경되지 않았습니다.");
        $("s-reason").value = "";
        reload().then(function () {
          app.scriptDirty = true;
          $("s-path").value = path;
          loadScriptIntoEditor(path, false);
          $("s-content").value = keepContent;
        }, function () { /* 재조회 실패는 상단 전역 오류로 표시된다 */ });
      }, function (error) {
        setFormMsg("script-msg", "error", errorText(error));
        if (error.status === 409) { reload(); }
      });
    });

    $("settings-form").addEventListener("submit", function (event) {
      event.preventDefault();
      var changed = collectChangedSettings();
      if (!Object.keys(changed).length) {
        setFormMsg("settings-msg", "error", "변경된 항목이 없습니다.");
        return;
      }
      var reason = $("set-reason").value.trim();
      if (!reason) { setFormMsg("settings-msg", "error", "변경 사유는 필수입니다."); return; }
      setFormMsg("settings-msg", "busy", "서버 검증 중…");
      submitDraft("settings", { values: changed }, reason).then(function (text) {
        setFormMsg("settings-msg", "ok", text);
        $("set-reason").value = "";
      }, function (error) {
        setFormMsg("settings-msg", "error", errorText(error));
        if (error.status === 409) { reload(); }
      });
    });

    wireDraftForm({
      formId: "connections-form", msgId: "connections-msg", section: "connections",
      build: function () {
        return {
          reason: $("c-reason").value,
          payload: {
            grafana_url: $("c-grafana").value.trim(),
            grafana_dashboards: parseDashboards($("c-dashboards").value),
            aws_region: $("c-region").value.trim(),
            agentcore_url: $("c-agentcore").value.trim(),
            cloudwatch_url: $("c-cloudwatch").value.trim(),
            prometheus_url: $("c-prometheus").value.trim()
          }
        };
      },
      after: function () { $("c-reason").value = ""; }
    });
  }

  /* 세션은 살아 있지만 상태 조회가 실패한 경우. 빈 화면으로 멈추지 않고 복구 경로를 보여준다. */
  function toBootError(title, error) {
    document.body.setAttribute("data-view", "boot");
    show($("login-pane"), false);
    show($("shell"), false);
    show($("boot-pane"), true);
    $("boot-text").textContent = title;
    $("boot-sub").textContent = errorText(error);
    show($("boot-retry"), true);
  }

  function boot() {
    wire();
    api.session().then(function (data) {
      adoptSession(data);
      return reload().then(toConsole, function (error) {
        if (error.status === 401) { toLogin("세션이 만료되었습니다. 다시 로그인하세요."); }
        else { toBootError("세션은 유효하지만 서버 상태를 읽지 못했습니다.", error); }
      });
    }, function (error) {
      if (error.status === 401) { toLogin(null); }
      else { toBootError("콘솔 서버 상태를 확인할 수 없습니다.", error); }
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else { boot(); }

  /* 정적 테스트에서 참조하는 내부 함수만 노출한다. */
  window.__dbopsConsole = {
    safeUrl: safeUrl,
    safeApiPath: safeApiPath,
    dash: dash,
    setFormMsg: setFormMsg,
    policyFieldId: policyFieldId,
    settingKind: settingKind,
    settingControl: settingControl,
    readControl: readControl,
    settingSet: settingSet,
    settingDisplay: settingDisplay,
    sameSetting: sameSetting,
    renderDiff: renderDiff,
    renderDiagnosisRecord: renderDiagnosisRecord,
    parseDashboards: parseDashboards,
    labels: { exec: EXEC_STATUS, change: CHANGE_STATUS, live: LIVE_STATUS, data: DATA_STATUS, mode: MODE_LABEL }
  };
})();
