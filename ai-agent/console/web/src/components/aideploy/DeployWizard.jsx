// AI 스택 배포 마법사 (4단계). 단계를 옮길 때마다 초안을 서버에 저장한다 (설치 마법사와 같은 방식).
// 브라우저는 조회 목록에서 고른 이름과 ID 만 보낸다: 비밀번호·시크릿 값·ARN·호스트 이름을 넣는 칸은 없다.
// 마지막 단계에서 서버가 사전 요건을 점검하고 만들어질 것을 모두 보여 준다. 오류 점검이 하나라도 있으면 배포 버튼이 꺼진다.
import { useEffect, useRef, useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import AttributeEditor from "@cloudscape-design/components/attribute-editor";
import Autosuggest from "@cloudscape-design/components/autosuggest";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Checkbox from "@cloudscape-design/components/checkbox";
import ColumnLayout from "@cloudscape-design/components/column-layout";
import Container from "@cloudscape-design/components/container";
import ExpandableSection from "@cloudscape-design/components/expandable-section";
import FormField from "@cloudscape-design/components/form-field";
import Header from "@cloudscape-design/components/header";
import Input from "@cloudscape-design/components/input";
import Multiselect from "@cloudscape-design/components/multiselect";
import RadioGroup from "@cloudscape-design/components/radio-group";
import Select from "@cloudscape-design/components/select";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import Textarea from "@cloudscape-design/components/textarea";
import Tiles from "@cloudscape-design/components/tiles";
import Toggle from "@cloudscape-design/components/toggle";
import Wizard from "@cloudscape-design/components/wizard";
import { clearFieldErrors } from "@installer-ui/field-errors.js";
import { api } from "../../api.js";
import {
  AI_DEPLOY_API, AI_DEPLOY_HREF, AMP_NONE, ENGINES, ENGINE_TITLE, ENGINE_UNUSED, ENGINE_UNUSED_LABEL, INFRA_MODE_LABEL, LABEL_MODES, REVIEW_STEP,
  WIZARD_STEPS, adoptDerived, ampOptions, enabledEngines, engineEnabled, setEngine,
  applyInventoryDefaults, databaseOptions, defaultSubnets, errorText, errorsForStep, fieldError, forcedAmpId, inventoryPath, isBlocked,
  isLocked, metricsMirrors, WIZARD_LABEL_MODE,
  isTypedSecret, jobHref, listedDatabases, networkPath, normalizeErrors, parseRoleNames, prefixMatches, roleNamesError, secretOptions, setPath, stepForField,
  stepLevelErrors, stepLinkLabel, subnetOptions, switchMode, typedSecretNotice,
  TARGET_SOURCE, TARGET_SOURCE_LABEL, actionDatabases, lambdaVpc, monitoringOf, switchTargetSource, usesMonitoring,
  MAX_MORE_ACTION_DBS, actionDatabaseIds, moreActionCandidates, moreActionRows, moreActionSecretOptions, pruneMoreActionRows, setMoreActionRows,
  SERVICE_HREF, SERVICE_TEXT, maxServices, serviceAvailability, serviceEnvironmentOptions, serviceOptions, switchServiceEnvironment,
  toggleServiceInvestigation,
} from "../../ai-deploy-model.js";
import { navigate } from "../../shell-model.js";
import ActionScopeWarning from "./ActionScopeWarning.jsx";
import CheckList from "./CheckList.jsx";
import PlanPreview, { MonitoredTargetsTable } from "./PlanPreview.jsx";
import TypedConfirmModal from "./TypedConfirmModal.jsx";
import { t as tr } from "../../i18n.js";
import { tx as trx } from "../../i18n-jsx.js";

const pick = (options, value) => options.find((o) => o.value === value) || null;
const LOCKED_TEXT = tr("이미 만들어진 스택이 있어 바꿀 수 없습니다. 바꾸려면 제거한 뒤 새로 배포하세요.");

// 그 단계의 오류 가운데 어느 입력란에도 붙지 않는 것 (고른 DB 가 한 VPC 에 없다, 공통 접두사가 없다, 쓰는 엔진이 없다 …).
// 이 오류가 보이지 않으면 운영자는 이유를 모른 채 그 단계에 갇힌다.
function StepErrors({ errors, step }) {
  const found = stepLevelErrors(errors, step);
  if (!found.length) return null;
  return (
    <Alert type="error" header={tr("이 단계의 선택으로는 배포할 수 없습니다")}>
      <SpaceBetween size="xxs">{found.map((e) => <Box key={`${e.field}:${e.message}`}>{e.message}</Box>)}</SpaceBetween>
    </Alert>
  );
}

// ───────────────────────── 1단계: 대상 DB ─────────────────────────

function EngineFields({ engine, draft, derived, errors, inventory, loading, onDatabase, onChange }) {
  const candidates = inventory?.master_secret_candidates?.[engine] || [];
  const used = engineEnabled(draft, engine);
  const monitoring = usesMonitoring(draft);
  // 맨 위의 "사용 안 함": 이 엔진의 DB 가 없거나 AI 스택에 쓰지 않을 때 고른다. 그 엔진의 계정 · 시크릿 · Export 를 만들지 않는다.
  // 모니터링하는 DB 를 조사하는 배포에서는 "조치 계정을 만들 DB" 다: 모니터링하는 DB 가운데 조치할 수 있는 것만 나온다
  const dbOptions = [{ value: ENGINE_UNUSED, label: ENGINE_UNUSED_LABEL,
    description: monitoring ? tr("이 엔진의 DB 에는 조치하지 않습니다 (진단만)") : tr("이 엔진은 AI 스택에 넣지 않습니다") },
    ...databaseOptions(monitoring ? actionDatabases(inventory, engine) : inventory?.databases?.[engine])];
  const secrets = secretOptions(candidates);
  const secret = draft.master_secrets?.[engine] || "";
  const typed = isTypedSecret(secret, candidates);
  const dbLocked = isLocked(derived, "databases");
  const secretLocked = isLocked(derived, "master_secrets");
  return (
    <ColumnLayout columns={2}>
      <FormField label={`${ENGINE_TITLE[engine]} DB`} errorText={fieldError(errors, `databases.${engine}`) || fieldError(errors, `engines.${engine}`)}
        description={dbLocked ? LOCKED_TEXT : monitoring ? tr("조치 계정을 만들 DB 입니다. 조치하지 않으려면 '사용 안 함'으로 둡니다.")
          : tr("쓰지 않는 엔진은 '사용 안 함'을 고릅니다. 선택할 수 없는 DB는 이유와 함께 흐리게 표시됩니다.")}>
        <Select options={dbOptions} selectedOption={pick(dbOptions, used ? draft.databases?.[engine] : ENGINE_UNUSED)} disabled={dbLocked}
          statusType={inventory ? "finished" : "loading"} loadingText={tr("DB 목록을 불러오는 중")} placeholder={tr("DB 선택")}
          empty={monitoring ? tr("모니터링하는 DB 가운데 조치할 수 있는 이 엔진의 DB 가 없습니다") : tr("이 엔진의 DB를 찾지 못했습니다")} ariaLabel={`${ENGINE_TITLE[engine]} DB`}
          onChange={({ detail }) => onDatabase(engine, detail.selectedOption.value)} />
      </FormField>
      {/* 모니터링하는 DB 를 조사하는 배포에서 '사용 안 함'은 엔진을 안 쓰는 것이 아니라 조치 계정만 만들지 않는 것이다 (진단은 한다) */}
      {!used && (
        <FormField label={tr("{0} 마스터 시크릿", [ENGINE_TITLE[engine]])}
          description={monitoring ? tr("이 엔진의 DB에는 조치 계정을 만들지 않으므로 고르지 않습니다.") : tr("이 엔진을 쓰지 않으므로 고르지 않습니다.")}>
          <Select options={[]} selectedOption={null} disabled placeholder={ENGINE_UNUSED_LABEL} ariaLabel={tr("{0} 마스터 시크릿", [ENGINE_TITLE[engine]])}
            onChange={() => {}} />
        </FormField>
      )}
      {used && <FormField label={tr("{0} 마스터 시크릿", [ENGINE_TITLE[engine]])} errorText={fieldError(errors, `master_secrets.${engine}`)}
        description={secretLocked ? LOCKED_TEXT : tr("마스터 시크릿 후보만 보여 줍니다. 이름만 고르며 값은 읽지 않습니다.")}>
        <SpaceBetween size="xs">
          <Select options={secrets} selectedOption={typed ? null : pick(secrets, secret)} disabled={secretLocked || !draft.databases?.[engine]}
            statusType={loading ? "loading" : "finished"} loadingText={tr("시크릿 후보를 찾는 중")}
            placeholder={typed ? tr("직접 입력한 이름을 씁니다") : draft.databases?.[engine] ? tr("시크릿 선택") : tr("DB를 먼저 고르세요")}
            empty={tr("후보가 없습니다. 아래에서 이름을 직접 입력하세요")} ariaLabel={tr("{0} 마스터 시크릿", [ENGINE_TITLE[engine]])}
            onChange={({ detail }) => onChange(`master_secrets.${engine}`, detail.selectedOption.value)} />
          <ExpandableSection headerText={tr("다른 시크릿 이름 직접 입력")} defaultExpanded={typed}>
            <SpaceBetween size="xs">
              <Input value={typed ? secret : ""} readOnly={secretLocked} placeholder={tr("시크릿 이름 (ARN이 아닌 이름)")} spellcheck={false} autoComplete={false}
                ariaLabel={tr("{0} 마스터 시크릿 이름 직접 입력", [ENGINE_TITLE[engine]])}
                onChange={({ detail }) => onChange(`master_secrets.${engine}`, detail.value.trim())} />
              <Box variant="small" color="text-body-secondary">
                {tr("직접 입력한 시크릿은 부트스트랩 Lambda 역할이 읽을 수 있게 됩니다. 이 DB의 마스터 계정 시크릿이 맞는지 확인하세요.")}
              </Box>
              {typed && <Alert type="warning">{typedSecretNotice(secret)}</Alert>}
            </SpaceBetween>
          </ExpandableSection>
        </SpaceBetween>
      </FormField>}
    </ColumnLayout>
  );
}

// 같은 엔진의 DB 를 더 조치 대상으로. 엔진마다 고른 DB 가 있을 때만 더할 수 있다. 고른 것이 없으면 접혀 있다
export function MoreActionDatabases({ draft, errors, inventory, onChange }) {
  const rows = moreActionRows(draft);
  const error = fieldError(errors, "more_action_dbs");
  const free = moreActionCandidates(inventory, draft);
  const full = rows.length >= MAX_MORE_ACTION_DBS;
  const save = (next) => onChange("more_action_dbs", setMoreActionRows({}, next).more_action_dbs);
  const secretsOf = (engine) => inventory?.master_secret_candidates?.[engine] || [];
  const update = (index, change) => save(rows.map((item, at) => (at === index ? { ...item, ...change } : item)));
  const add = () => {
    const db = free[0];
    if (db) save([...rows, { database: db.identifier, master_secret: "" }]);      // 시크릿은 미리 채우지 않는다 (엔진마다 고른 DB 의 것일 수 있다)
  };
  // 더 고를 수 없는 이유 (추가 버튼 아래)
  const hint = full ? tr("{0}개까지 더할 수 있습니다.", [MAX_MORE_ACTION_DBS])
    : free.length ? null
      : rows.length ? tr("모니터링하는 DB 가운데 더 고를 수 있는 DB 를 모두 골랐습니다.")
        : tr("더 고를 수 있는 DB 가 없습니다. 위에서 그 엔진의 DB 를 먼저 고르세요. 같은 엔진의 다른 DB 는 설치 · 배포에서 모니터링에 등록해야 여기에 나옵니다.");
  return (
    <ExpandableSection headerText={tr("같은 엔진의 DB 더 추가 (선택){0}", [rows.length ? tr(" · {0}개 고름", [rows.length]) : ""])}
      defaultExpanded={rows.length > 0 || Boolean(error)}>
      <SpaceBetween size="m">
        <Box variant="small" color="text-body-secondary">
          {trx("위에서 엔진마다 고른 DB 말고, 같은 엔진의 다른 DB 에도 읽기 전용 계정과 조치 계정을 만듭니다 ({0}개까지). 계정 이름과 권한은 같고 비밀번호는 DB 마다 다릅니다. 마스터 시크릿은 그 DB 의 것을 목록에서 고르거나 이름을 직접 입력합니다 (RDS 가 관리하는 시크릿도 이름을 입력하면 됩니다). 여기서 고른 DB 는 배포한 뒤에도 더하거나 뺄 수 있습니다. 목록에서 빼면 그 DB 는 진단만 합니다. 계정과 계정 시크릿은 AI 스택을 제거할 때까지 남고, 다시 더하면 그대로 씁니다.", [MAX_MORE_ACTION_DBS])}
        </Box>
        {/* fieldError 는 오류가 없으면 빈 문자열을 준다: 그대로 두면 SpaceBetween 의 자식으로 빈 글자가 들어간다 */}
        {error ? <Alert type="error">{error}</Alert> : null}
        <AttributeEditor items={rows} addButtonText={tr("DB 추가")} removeButtonText={tr("빼기")} disableAddButton={!free.length || full}
          removeButtonAriaLabel={(row) => tr("{0} 빼기", [row.database || tr("추가 DB")])} empty={tr("더 고른 DB 가 없습니다.")} additionalInfo={hint}
          onAddButtonClick={add} onRemoveButtonClick={({ detail }) => save(rows.filter((_, at) => at !== detail.itemIndex))}
          definition={[
            { label: tr("추가 DB"),
              control: (row, index) => {
                const candidates = moreActionCandidates(inventory, draft, index);
                // 엔진을 설명 앞에 적는다: 한 목록에 두 엔진의 DB 가 함께 나온다
                const options = databaseOptions(candidates).map((option) => {
                  const db = candidates.find((item) => item.identifier === option.value);
                  return { ...option, description: [ENGINE_TITLE[db?.engine], option.description].filter(Boolean).join(" · ") };
                });
                return (
                  <Select options={options} selectedOption={pick(options, row.database)} placeholder={tr("DB 선택")} ariaLabel={tr("추가 DB {0}", [index + 1])}
                    triggerVariant="option" expandToViewport empty={tr("더 고를 수 있는 DB 가 없습니다")}
                    statusType={inventory ? "finished" : "loading"} loadingText={tr("DB 목록을 불러오는 중")}
                    onChange={({ detail }) => update(index, { database: detail.selectedOption.value, master_secret: "" })} />
                );
              } },
            { label: tr("그 DB 의 마스터 시크릿"),
              control: (row, index) => {
                const engine = moreActionCandidates(inventory, draft, index).find((db) => db.identifier === row.database)?.engine;
                return (
                  <Autosuggest value={row.master_secret} options={moreActionSecretOptions(secretsOf(engine))} placeholder={tr("시크릿 이름 (ARN이 아닌 이름)")}
                    ariaLabel={tr("추가 DB {0} 마스터 시크릿", [index + 1])} enteredTextLabel={(value) => tr("직접 입력: {0}", [value])} expandToViewport
                    empty={tr("후보가 없습니다. 이름을 직접 입력하세요")}
                    onChange={({ detail }) => update(index, { master_secret: detail.value.trim() })} />
                );
              } },
          ]} />
      </SpaceBetween>
    </ExpandableSection>
  );
}

// 조사 대상을 정하는 곳. 이 콘솔에 연결된 모니터링 설치가 있을 때만 고를 수 있다 (없으면 접두사 방식뿐이다)
function TargetSourceField({ draft, derived, errors, inventory, onSource }) {
  const found = monitoringOf(inventory);
  const monitoring = usesMonitoring(draft);
  if (found.status !== "ok" && !monitoring) return null;
  // 모니터링 대상 방식으로 배포한 스택은 접두사 방식으로 되돌릴 수 없다 (서버가 막는다).
  //   접두사 방식의 스택은 바꿀 수 있다: 같은 스택에 대상 목록을 더하는 전환이다.
  const fixed = derived?.target_source_locked === true;
  return (
    <Container header={<Header variant="h2" description={tr("AI 가 무엇을 조사할지 정합니다.")}>{tr("조사 대상을 정하는 방법")}</Header>}>
      <FormField errorText={fieldError(errors, "target_source")}
        description={fixed ? LOCKED_TEXT : undefined}>
        <Tiles value={draft.target_source || TARGET_SOURCE.prefix} readOnly={fixed} ariaLabel={tr("조사 대상을 정하는 방법")}
          onChange={({ detail }) => onSource(detail.value)} items={[
            { value: TARGET_SOURCE.monitoring, label: TARGET_SOURCE_LABEL.monitoring, disabled: !found.usable && !monitoring,
              description: found.usable ? tr("설치 · 배포에서 모니터링에 등록한 DB {0}개를 조사합니다. 모니터링 대상을 더하거나 빼면 다시 배포하지 않아도 따라갑니다. Aurora 와 RDS 를 함께 쓸 수 있습니다.", [found.targets.length])
                : (found.reason || tr("이 콘솔이 모니터링하는 DB 가 없습니다.")) },
            { value: TARGET_SOURCE.prefix, label: TARGET_SOURCE_LABEL.prefix,
              description: tr("엔진마다 DB 하나를 고르고, 이름이 같은 접두사로 시작하는 DB 를 조사합니다.") },
          ]} />
      </FormField>
    </Container>
  );
}

function MonitoredDatabaseStep({ draft, derived, errors, inventory, loading, onDatabase, onChange, onSource }) {
  const found = monitoringOf(inventory);
  const usersLocked = isLocked(derived, "db_users");
  const engines = enabledEngines(draft);
  const actions = actionDatabaseIds(draft);
  return (
    <SpaceBetween size="l">
      <Alert type="info">
        {tr("AI 는 이 콘솔이 모니터링하는 DB 를 조사합니다. 진단은 모니터링 계정으로 하므로 여기서 따로 고를 것이 없습니다. 승인된 조치까지 실행하려면 아래에서 조치 계정을 만들 DB 와 그 DB 의 마스터 시크릿을 고르세요 (선택).")}
      </Alert>
      <StepErrors errors={errors} step={0} />
      <TargetSourceField draft={draft} derived={derived} errors={errors} inventory={inventory} onSource={onSource} />
      <Container header={<Header variant="h2" counter={`(${found.targets.length})`}
        description={tr("설치 · 배포에서 모니터링에 등록한 DB 입니다. 목록을 바꾸려면 설치 · 배포에서 모니터링 대상을 더하거나 빼세요.")}>{tr("조사 대상")}</Header>}>
        {inventory ? <MonitoredTargetsTable targets={found.targets} excluded={found.excluded} actions={actions} />
          : <Box><Spinner /> {tr("모니터링하는 DB 를 확인하는 중입니다.")}</Box>}
      </Container>
      <Container header={<Header variant="h2" description={tr("고른 DB 에 읽기 전용 계정과 조치 계정을 만듭니다. 엔진마다 하나까지 고를 수 있고, 고르지 않은 DB 는 진단만 합니다. 읽기 복제본과 PostgreSQL 17 미만은 고를 수 없습니다.")}>{tr("조치 계정을 만들 DB (선택)")}</Header>}>
        <SpaceBetween size="l">
          <ActionScopeWarning />
          {/* SQL Server 에는 조치 계정이 없다: 접두사 방식에서 넘어온 배포가 이미 고른 경우에만 보여 준다 */}
          {ENGINES.filter((engine) => engine !== "sqlserver" || engines.includes(engine)).map((engine) => <EngineFields key={engine} engine={engine}
            draft={draft} derived={derived} errors={errors} inventory={inventory} loading={loading} onDatabase={onDatabase} onChange={onChange} />)}
          <MoreActionDatabases draft={draft} errors={errors} inventory={inventory} onChange={onChange} />
        </SpaceBetween>
      </Container>
      {engines.length > 0 && (
        <Container header={<Header variant="h2" description={tr("부트스트랩 Lambda가 위에서 고른 DB 에 같은 이름으로 만듭니다 (SQL Server에는 읽기 전용 계정만). 이전 제거에서 남은 계정 이름은 다시 쓸 수 없습니다.")}>{tr("DB 계정 이름")}</Header>}>
          <ColumnLayout columns={2}>
            <FormField label={tr("읽기 전용 계정")} errorText={fieldError(errors, "db_users.readonly")} description={usersLocked ? LOCKED_TEXT : tr("조치 계정을 만든 DB 의 진단 조회에 씁니다.")}>
              <Input value={draft.db_users?.readonly || ""} readOnly={usersLocked} spellcheck={false} autoComplete={false} ariaLabel={tr("읽기 전용 계정")}
                onChange={({ detail }) => onChange("db_users.readonly", detail.value.trim())} />
            </FormField>
            <FormField label={tr("조치 계정")} errorText={fieldError(errors, "db_users.action")} description={usersLocked ? LOCKED_TEXT : tr("승인된 조치를 실행할 때 씁니다.")}>
              <Input value={draft.db_users?.action || ""} readOnly={usersLocked} spellcheck={false} autoComplete={false} ariaLabel={tr("조치 계정")}
                onChange={({ detail }) => onChange("db_users.action", detail.value.trim())} />
            </FormField>
          </ColumnLayout>
        </Container>
      )}
    </SpaceBetween>
  );
}

function DatabaseStep({ draft, derived, errors, inventory, loading, onDatabase, onChange, onMode, onSource }) {
  if (usesMonitoring(draft)) {
    return <MonitoredDatabaseStep draft={draft} derived={derived} errors={errors} inventory={inventory} loading={loading}
      onDatabase={onDatabase} onChange={onChange} onSource={onSource} />;
  }
  const locked = isLocked(derived, "infra_mode");
  const existing = inventory?.prefixes?.existing || derived?.existing_prefixes || [];
  const prefixOptions = [...new Set([...existing, ...(draft.infra_mode === "existing" && draft.infra_prefix ? [draft.infra_prefix] : [])])]
    .map((p) => ({ value: p, label: p }));
  const engines = enabledEngines(draft);
  const matches = prefixMatches(inventory, draft.infra_prefix, engines);
  const usersLocked = isLocked(derived, "db_users");
  const exportCount = 2 + engines.length;       // 네트워크 둘 + 쓰는 엔진의 endpoint
  return (
    <SpaceBetween size="l">
      <Alert type="info">
        {tr("쓰는 엔진만 고릅니다. 쓰지 않는 엔진은 DB에서 '사용 안 함'을 고르세요. 엔진은 하나 이상 필요합니다. 마스터 시크릿의 값은 콘솔이 읽지 않습니다. 부트스트랩 Lambda만 읽습니다.")}
      </Alert>
      <StepErrors errors={errors} step={0} />
      <TargetSourceField draft={draft} derived={derived} errors={errors} inventory={inventory} onSource={onSource} />
      <Container header={<Header variant="h2" description={tr("쓰는 엔진마다 DB 하나와 그 DB의 마스터 계정 시크릿을 고릅니다.")}>{tr("대상 DB와 마스터 시크릿")}</Header>}>
        <SpaceBetween size="l">
          <ActionScopeWarning />
          {ENGINES.map((engine) => <EngineFields key={engine} engine={engine} draft={draft} derived={derived} errors={errors}
            inventory={inventory} loading={loading} onDatabase={onDatabase} onChange={onChange} />)}
        </SpaceBetween>
      </Container>
      <Container header={<Header variant="h2" description={tr("AI 스택은 VPC, 프라이빗 서브넷, 고른 DB의 endpoint를 CloudFormation Export 이름으로 찾습니다.")}>{tr("기반 Export와 접두사")}</Header>}>
        <SpaceBetween size="m">
          <FormField label={tr("Export를 마련하는 방법")} errorText={fieldError(errors, "infra_mode")} description={locked ? LOCKED_TEXT : undefined}>
            <Tiles value={draft.infra_mode || null} readOnly={locked} onChange={({ detail }) => onMode(detail.value)} items={[
              { value: "existing", label: INFRA_MODE_LABEL.existing, disabled: !locked && existing.length === 0,
                description: existing.length ? tr("고른 DB와 값이 일치하는 기존 Export {0}개를 그대로 씁니다.", [exportCount]) : tr("고른 DB와 일치하는 기존 Export 세트가 없습니다.") },
              { value: "published", label: INFRA_MODE_LABEL.published,
                description: tr("이 콘솔의 배포 스택이 고른 값으로 Export {0}개를 새로 게시합니다. 서브넷은 다음 단계에서 고릅니다.", [exportCount]) },
            ]} />
          </FormField>
          <FormField label={tr("DB 접두사")} errorText={fieldError(errors, "infra_prefix")}
            description={tr("고른 DB 식별자가 모두 이 접두사로 시작해야 합니다. 이 접두사로 시작하는, 쓰는 엔진의 DB와 캐시가 모두 조사 대상에 들어갑니다.")}>
            {draft.infra_mode === "existing"
              ? <Select options={prefixOptions} selectedOption={pick(prefixOptions, draft.infra_prefix)} disabled={locked} placeholder={tr("접두사 선택")}
                empty={tr("쓸 수 있는 기존 Export 접두사가 없습니다")} ariaLabel={tr("DB 접두사")} onChange={({ detail }) => onChange("infra_prefix", detail.selectedOption.value)} />
              : <Input value={draft.infra_prefix || ""} readOnly={locked} spellcheck={false} autoComplete={false} ariaLabel={tr("DB 접두사")}
                placeholder={tr("예: example-db")} onChange={({ detail }) => onChange("infra_prefix", detail.value.trim())} />}
          </FormField>
          <div>
            <Box variant="awsui-key-label">{tr("이 접두사로 시작하는 DB")}</Box>
            {matches.length ? <ul className="md-list">{matches.map((m) => <li key={`${m.engine}:${m.identifier}`}>{m.identifier} ({ENGINE_TITLE[m.engine]})</li>)}</ul>
              : <Box color="text-body-secondary">{draft.infra_prefix ? tr("조회 목록에서 이 접두사로 시작하는 DB를 찾지 못했습니다.") : tr("접두사를 정하면 표시됩니다.")}</Box>}
            <Box variant="small" color="text-body-secondary">{tr("Valkey 같은 나머지 리소스까지 포함한 전체 목록은 검토 단계의 미리보기에 나옵니다.")}</Box>
          </div>
        </SpaceBetween>
      </Container>
      <Container header={<Header variant="h2" description={tr("부트스트랩 Lambda가 고른 엔진에 같은 이름으로 만듭니다 (SQL Server에는 읽기 전용 계정만). 이전 제거에서 남은 계정 이름은 다시 쓸 수 없습니다.")}>{tr("DB 계정 이름")}</Header>}>
        <ColumnLayout columns={2}>
          <FormField label={tr("읽기 전용 계정")} errorText={fieldError(errors, "db_users.readonly")} description={usersLocked ? LOCKED_TEXT : tr("진단 조회에 씁니다.")}>
            <Input value={draft.db_users?.readonly || ""} readOnly={usersLocked} spellcheck={false} autoComplete={false} ariaLabel={tr("읽기 전용 계정")}
              onChange={({ detail }) => onChange("db_users.readonly", detail.value.trim())} />
          </FormField>
          <FormField label={tr("조치 계정")} errorText={fieldError(errors, "db_users.action")} description={usersLocked ? LOCKED_TEXT : tr("승인된 조치를 실행할 때 씁니다.")}>
            <Input value={draft.db_users?.action || ""} readOnly={usersLocked} spellcheck={false} autoComplete={false} ariaLabel={tr("조치 계정")}
              onChange={({ detail }) => onChange("db_users.action", detail.value.trim())} />
          </FormField>
        </ColumnLayout>
      </Container>
    </SpaceBetween>
  );
}

// ───────────────────────── 2단계: 네트워크 · 지표 ─────────────────────────

function NetworkStep({ draft, derived, errors, inventory, network, networkError, onChange }) {
  const { vpcId, mixed } = lambdaVpc(inventory, draft);
  const published = draft.infra_mode === "published";
  const subnets = subnetOptions(network);
  const chosen = draft.network?.subnet_ids || [];
  const locked = isLocked(derived, "network");
  const amp = ampOptions(inventory?.amp_workspaces);
  const forced = derived?.amp_forced === true;
  // 강제되는 워크스페이스는 초안의 값이 비어 있어도 실제로 쓰일 것을 보여 준다
  const ampId = (forced && forcedAmpId(inventory, draft.infra_prefix)) || draft.metrics?.amp_workspace_id || "";
  const mirrors = metricsMirrors(inventory);
  const mirror = mirrors.find((w) => w.id === ampId);
  // 지표 미러가 (강제로든 선택으로든) 정해졌는데 라벨 방식이 기본값 그대로면 설치 마법사 수집기 방식으로 맞춘다.
  // 운영자가 인스턴스별 라벨을 직접 고른 경우는 건드리지 않는다.
  const labelMode = draft.metrics?.label_mode || "cluster_endpoint";
  useEffect(() => {
    if (mirror && labelMode === "cluster_endpoint") onChange("metrics.label_mode", WIZARD_LABEL_MODE);
  }, [mirror?.id]); // eslint-disable-line react-hooks/exhaustive-deps
  // 기존 Export 방식: 서버가 Export 에서 읽은 서브넷 (마지막으로 저장한 방식·접두사가 지금 화면의 것과 같을 때만 믿는다)
  const exported = !published && derived?.infra_mode === "existing" && derived.infra_prefix === draft.infra_prefix
    ? derived.subnet_ids || [] : [];
  const subnetError = fieldError(errors, "network");
  return (
    <SpaceBetween size="l">
      <StepErrors errors={errors} step={1} />
      <Container header={<Header variant="h2" description={tr("부트스트랩·진단·조치 Lambda가 이 서브넷에서 DB에 접속합니다. 콘솔은 서브넷, 경로, 보안 그룹을 바꾸지 않습니다.")}>{tr("Lambda 서브넷")}</Header>}>
        <SpaceBetween size="m">
          {mixed && <Alert type="error">{tr("고른 DB가 서로 다른 VPC에 있습니다. 같은 VPC에 있는 DB를 골라야 합니다.")}</Alert>}
          {networkError && <Alert type="error" header={tr("서브넷 목록을 불러오지 못했습니다")}>{errorText(networkError)}</Alert>}
          <ColumnLayout columns={2} variant="text-grid">
            <div><Box variant="awsui-key-label">DB VPC</Box><Box>{vpcId || tr("DB를 고르면 표시됩니다")}</Box></div>
            <div><Box variant="awsui-key-label">VPC CIDR</Box><Box>{(network?.vpc?.cidrs || []).join(", ") || "-"}</Box></div>
          </ColumnLayout>
          {published ? (
            <FormField label={tr("서브넷")} errorText={subnetError}
              description={locked ? LOCKED_TEXT : tr("NAT 기본 경로가 있는 프라이빗 서브넷을 1~6개 고릅니다. 서로 다른 가용 영역의 서브넷 둘 이상을 권장합니다.")}>
              <Multiselect options={subnets} selectedOptions={subnets.filter((o) => chosen.includes(o.value))} disabled={locked}
                statusType={network || !vpcId ? "finished" : "loading"} loadingText={tr("서브넷을 불러오는 중")} placeholder={tr("서브넷 선택")}
                empty={tr("이 VPC에서 서브넷을 찾지 못했습니다")} ariaLabel={tr("Lambda 서브넷")}
                onChange={({ detail }) => onChange("network.subnet_ids", detail.selectedOptions.map((o) => o.value))} />
            </FormField>
          ) : (
            <SpaceBetween size="xs">
              <div>
                <Box variant="awsui-key-label">{tr("서브넷")}</Box>
                <Box>{trx("기존 Export {0}-PrivateSubnets 의 프라이빗 서브넷을 그대로 씁니다 (여기서 고르지 않습니다).", [draft.infra_prefix || tr("<접두사>")])}</Box>
                {exported.length > 0
                  ? <ul className="md-list">{exported.map((id) => <li key={id}>{id}</li>)}</ul>
                  : <Box variant="small" color="text-body-secondary">{tr("실제로 쓰이는 서브넷 ID는 검토 단계의 미리보기에 나옵니다.")}</Box>}
              </div>
              {/* 여기서는 고칠 입력란이 없다: Export 의 서브넷이 맞지 않으면 그 이유를 그대로 보여 준다 */}
              {subnetError && <Alert type="error" header={tr("이 Export 의 서브넷으로는 배포할 수 없습니다")}>
                {trx("{0} 기반 Export 를 고치거나, 1단계에서 '이 콘솔이 Export 게시'를 골라 서브넷을 직접 고르세요.", [subnetError])}
              </Alert>}
            </SpaceBetween>
          )}
        </SpaceBetween>
      </Container>
      <Container header={<Header variant="h2" description={tr("진단 Lambda와 콘솔은 Amazon Managed Service for Prometheus(AMP)에서만 지표를 읽습니다.")}>{tr("지표")}</Header>}>
        <SpaceBetween size="m">
          <FormField label={tr("AMP 워크스페이스")} errorText={fieldError(errors, "metrics.amp_workspace_id")}
            description={forced && mirror ? tr("설치 마법사가 EKS {0}의 지표 미러로 만든 워크스페이스가 있어 그 워크스페이스를 씁니다 (바꿀 수 없음).", [mirror.mirror_of])
              : forced ? tr("별칭이 DB 접두사로 시작하는 워크스페이스가 있어 그 워크스페이스를 씁니다 (바꿀 수 없음).")
              : mirrors.length > 1 ? tr("설치 마법사의 지표 미러 워크스페이스가 둘 이상입니다. 이 배포가 쓸 워크스페이스를 고르세요.")
              : tr("별칭이 DB 접두사로 시작하는 워크스페이스가 없습니다. 쓰지 않거나 다른 워크스페이스를 고를 수 있습니다.")}>
            <Select options={amp} selectedOption={pick(amp, ampId) || AMP_NONE} disabled={forced}
              statusType={inventory ? "finished" : "loading"} ariaLabel={tr("AMP 워크스페이스")}
              onChange={({ detail }) => {
                onChange("metrics.amp_workspace_id", detail.selectedOption.value);
                // 지표 미러에 들어오는 지표는 설치 마법사 수집기의 것이다: 라벨 방식도 함께 맞춘다
                if (mirrors.some((w) => w.id === detail.selectedOption.value)) onChange("metrics.label_mode", WIZARD_LABEL_MODE);
              }} />
          </FormField>
          {mirror && labelMode !== WIZARD_LABEL_MODE && (
            <Alert type="warning">{tr("이 워크스페이스는 설치 마법사 수집기의 지표를 받습니다. 지표 라벨 방식을 \"설치 마법사 수집기 (식별자 그대로)\"로 고르지 않으면 상태 점검과 조사가 지표를 찾지 못합니다.")}</Alert>)}
          {!forced && (ampId
            ? <Alert type="warning">{tr("고른 워크스페이스는 진단 Lambda에만 연결됩니다. 콘솔의 실시간 상태와 차트 화면은 비어 있습니다.")}</Alert>
            : <Alert type="info">{tr("AMP 없이 배포하면 PromQL 상태 점검과 AMP 도구가 데이터를 돌려주지 않습니다. 배포는 그대로 진행됩니다.")}</Alert>)}
          <FormField label={tr("지표 라벨 방식")} errorText={fieldError(errors, "metrics.label_mode")}>
            <RadioGroup value={draft.metrics?.label_mode || "cluster_endpoint"} items={LABEL_MODES}
              onChange={({ detail }) => onChange("metrics.label_mode", detail.value)} />
          </FormField>
          <FormField label={tr("Valkey job 이름")} errorText={fieldError(errors, "metrics.redis_job")}
            description={tr("AMP에 수집되는 Valkey/Redis exporter의 job 라벨입니다.")}>
            <Input value={draft.metrics?.redis_job || ""} spellcheck={false} autoComplete={false} ariaLabel={tr("Valkey job 이름")}
              onChange={({ detail }) => onChange("metrics.redis_job", detail.value.trim())} />
          </FormField>
        </SpaceBetween>
      </Container>
    </SpaceBetween>
  );
}

// ───────────────────────── 3단계: 승인 · 알림 ─────────────────────────

// 서비스 조사 (선택). 스위치·환경·서비스 세 값만 다룬다: 무엇을 고를 수 있는지는 서버가 준 목록(inventory.app_services)이 정한다
export function ServiceInvestigation({ draft, derived, errors, inventory, onReplace }) {
  const chosen = draft.app_services || { enabled: false, environment: "", services: [] };
  const enabled = chosen.enabled === true;
  const availability = serviceAvailability(inventory);
  const environments = serviceEnvironmentOptions(inventory);
  const services = serviceOptions(inventory, chosen.environment);
  const limit = maxServices(inventory);
  const owned = inventory?.app_services?.stack === "owned";
  return (
    <Container header={<Header variant="h2" description={SERVICE_TEXT.description}>{tr("서비스 조사 (선택)")}</Header>}>
      <SpaceBetween size="m">
        <FormField errorText={fieldError(errors, "app_services.enabled")}>
          <Toggle checked={enabled} disabled={!enabled && !availability.available}
            onChange={({ detail }) => onReplace(toggleServiceInvestigation(draft, detail.checked, inventory))}>{tr("서비스 조사 사용")}</Toggle>
        </FormField>
        {!availability.available && availability.reason && (
          <Alert type="info" header={tr("지금은 켤 수 없습니다")}>
            <SpaceBetween size="xs">
              <Box>{availability.reason}</Box>
              {availability.links && (
                <SpaceBetween direction="horizontal" size="xs">
                  <Button href={SERVICE_HREF.addons}>{tr("애드온 설치 열기")}</Button>
                  <Button href={SERVICE_HREF.apps}>{tr("앱 등록 열기")}</Button>
                </SpaceBetween>
              )}
            </SpaceBetween>
          </Alert>
        )}
        {!enabled && owned && <Alert type="warning">{SERVICE_TEXT.removing}</Alert>}
        {enabled && (
          <ColumnLayout columns={2}>
            <FormField label={tr("환경 (네임스페이스)")} errorText={fieldError(errors, "app_services.environment")}
              description={tr("조사할 서비스가 있는 네임스페이스 하나를 고릅니다.")}
              constraintText={inventory?.app_services?.cluster ? tr("클러스터 {0}", [inventory.app_services.cluster]) : undefined}>
              <Select selectedOption={pick(environments, chosen.environment)} options={environments} placeholder={tr("환경 선택")}
                empty={tr("보고된 서비스가 없습니다")} ariaLabel={tr("서비스 조사 환경")}
                onChange={({ detail }) => onReplace(switchServiceEnvironment(draft, detail.selectedOption.value, inventory))} />
            </FormField>
            <FormField label={tr("조사할 서비스")} errorText={fieldError(errors, "app_services.services")}
              description={tr("Application Signals 에 보고된 서비스 가운데 조사 대상으로 넣을 것을 고릅니다.")}
              constraintText={tr("{0}개까지. 이름에 점이나 밑줄이 있는 서비스는 조사 대상으로 쓸 수 없어 목록에 없습니다.", [limit])}>
              <Multiselect selectedOptions={services.filter((o) => (chosen.services || []).includes(o.value))} options={services}
                placeholder={tr("서비스 선택")} empty={tr("이 환경에 보고된 서비스가 없습니다")} ariaLabel={tr("조사할 서비스")} keepOpen
                onChange={({ detail }) => onReplace({ ...draft, app_services: { ...chosen,
                  services: detail.selectedOptions.map((o) => o.value).slice(0, limit) } })} />
            </FormField>
          </ColumnLayout>
        )}
        {enabled && derived?.app_services_mode === "deploy" && (
          <Box variant="small" color="text-body-secondary">
            {tr("배포 중에 도구를 직접 불러 점검합니다 (고른 서비스 조회, 범위 밖 요청 거절, 결과에 계정 ID·사설 주소가 남지 않는지). 점검을 통과하지 못하면 Gateway 에 붙이지 않고 배포를 멈춥니다.")}
          </Box>
        )}
      </SpaceBetween>
    </Container>
  );
}

function ApprovalStep({ draft, derived, errors, inventory, mode, onChange, onReplace }) {
  const approval = inventory?.defaults?.approval || {};
  const names = draft.approval?.iam_role_names || [];
  const [rolesText, setRolesText] = useState(names.join("\n"));
  const alarmOn = draft.alarm_trigger === "ENABLED";
  return (
    <SpaceBetween size="l">
      <StepErrors errors={errors} step={2} />
      <Container header={<Header variant="h2" description={tr("에이전트가 제안한 조치는 승인을 받아야 실행됩니다.")}>{tr("조치 승인")}</Header>}>
        <SpaceBetween size="m">
          <div>
            <Box variant="awsui-key-label">{tr("승인자 그룹 (Cognito)")}</Box>
            <Box>{approval.cognito ? approval.approver_group || "-" : tr("이 콘솔은 Cognito 로그인을 쓰지 않습니다")}</Box>
            <Box variant="small" color="text-body-secondary">{tr("콘솔의 설정에서 가져온 값이며 여기서 바꾸지 않습니다.")}</Box>
          </div>
          <FormField label={mode === "local" ? tr("IAM 승인 역할 이름") : tr("IAM 승인 역할 이름 (선택)")}
            errorText={roleNamesError(names) || fieldError(errors, "approval")}
            description={mode === "local" ? tr("한 줄에 하나, 5개까지. 로컬 실행에서는 승인할 IAM 역할이 하나 이상 필요합니다.")
              : tr("한 줄에 하나, 5개까지. 비워 두면 IAM 자격 증명으로 승인하는 경로는 닫히고 Cognito 승인자 그룹으로만 승인합니다.")}
            constraintText={tr("역할의 ARN이 아닌 이름을 넣습니다. 쉼표가 들어간 이름은 받지 않습니다. 콘솔 호스트 역할은 넣을 수 없습니다.")}>
            <Textarea value={rolesText} rows={3} spellcheck={false} ariaLabel={tr("IAM 승인 역할 이름")}
              onChange={({ detail }) => { setRolesText(detail.value); onChange("approval.iam_role_names", parseRoleNames(detail.value)); }} />
          </FormField>
        </SpaceBetween>
      </Container>
      <Container header={<Header variant="h2">{tr("알람 자동 시작 · 알림")}</Header>}>
        <SpaceBetween size="m">
          <FormField errorText={fieldError(errors, "alarm_trigger")}
            description={tr("켜면 CloudWatch 알람이 울릴 때 조사가 자동으로 시작됩니다. 기본값은 꺼짐입니다.")}>
            <Toggle checked={alarmOn} onChange={({ detail }) => onChange("alarm_trigger", detail.checked ? "ENABLED" : "DISABLED")}>{tr("알람 자동 시작")}</Toggle>
          </FormField>
          {alarmOn && <Alert type="warning">
            {tr("알람이 울릴 때마다 조사가 시작되어 모델 사용 요금이 발생합니다. 다른 환경의 알람 자동 시작 규칙이 켜져 있으면 알람 하나에 조사가 두 번 시작될 수 있습니다.")}
          </Alert>}
          <Box variant="small" color="text-body-secondary">{tr("AI 스택을 제거하려면 알람 자동 시작이 꺼져 있어야 합니다. 켠 뒤에 제거하려면 먼저 끄고 다시 배포하세요.")}</Box>
          <FormField label={tr("알림 이메일 (선택)")} errorText={fieldError(errors, "notify_email")}
            description={tr("조사 결과 알림을 받을 주소입니다. 구독 확인 메일을 승인해야 합니다.")}
            constraintText={tr("한 번 설정한 주소는 이 화면에서 지울 수 없습니다 (비워 두면 기존 값을 유지합니다).")}>
            <Input value={draft.notify_email || ""} type="email" spellcheck={false} ariaLabel={tr("알림 이메일")}
              onChange={({ detail }) => onChange("notify_email", detail.value.trim())} />
          </FormField>
        </SpaceBetween>
      </Container>
      <ServiceInvestigation draft={draft} derived={derived} errors={errors} inventory={inventory} onReplace={onReplace} />
      <Container>
        <SpaceBetween size="m">
          <Box>{tr("모델과 기본 등급은 고정 템플릿의 기본값을 씁니다.")}</Box>
          <ExpandableSection headerText={tr("고급")} defaultExpanded={draft.rerun_db_bootstrap === true}>
            <FormField errorText={fieldError(errors, "rerun_db_bootstrap")}>
              <Checkbox checked={draft.rerun_db_bootstrap === true} onChange={({ detail }) => onChange("rerun_db_bootstrap", detail.checked)}
                description={tr("이번 실행에서 DB 계정 만들기와 권한 부여를 한 번 더 수행합니다. 계정이 지워졌거나 권한이 바뀌었을 때 씁니다.")}>
                {tr("DB 계정 부트스트랩 다시 실행")}
              </Checkbox>
            </FormField>
          </ExpandableSection>
        </SpaceBetween>
      </Container>
    </SpaceBetween>
  );
}

// ───────────────────────── 4단계: 검토 및 배포 ─────────────────────────

export function ReviewStep({ review, errors, onField, onReload }) {
  const envelope = review?.envelope;
  const blocked = isBlocked(envelope);
  return (
    <SpaceBetween size="l">
      {(errors || []).length > 0 && (
        <Alert type="error" header={tr("고칠 입력 {0}개", [errors.length])}>
          <SpaceBetween size="xxs">
            <Box>{tr("입력 오류가 있으면 미리보기를 만들 수 없습니다. 해당 단계에서 고친 뒤 다시 오세요.")}</Box>
            {errors.map((e) => (
              <Box key={`${e.field}:${e.message}`}>
                {e.field && <><b>{e.field}</b>: </>}{e.message}{" "}
                {stepForField(e.field) !== null && <Button variant="inline-link" onClick={() => onField(e.field)}>{stepLinkLabel(e.field)}</Button>}
              </Box>
            ))}
          </SpaceBetween>
        </Alert>
      )}
      {review?.loading && <Box padding="l"><Spinner /> {tr("사전 요건을 점검하고 미리보기를 만드는 중입니다.")}</Box>}
      {review?.error && <Alert type="error" header={tr("미리보기를 만들지 못했습니다")} action={<Button onClick={onReload}>{tr("다시 시도")}</Button>}>{errorText(review.error)}</Alert>}
      {envelope && (
        <Alert type={blocked ? "error" : "success"} header={blocked ? tr("지금은 배포할 수 없습니다") : tr("배포할 수 있습니다")}>
          {blocked ? tr("오류로 표시된 점검을 모두 해결해야 배포 버튼이 켜집니다. 고친 뒤 '다시 점검'을 누르세요.")
            : tr("아래 미리보기가 이번 배포에서 만들어지거나 바뀌는 전부입니다. 확인한 뒤 '배포'를 누르고 환경 이름을 입력하세요.")}
        </Alert>
      )}
      {envelope && (
        <Container header={<Header variant="h2" description={tr("배포를 시작하기 직전에 서버가 같은 점검을 한 번 더 합니다.")}
          actions={<Button iconName="refresh" onClick={onReload}>{tr("다시 점검")}</Button>}>{tr("사전 요건 점검")}</Header>}>
          <CheckList checks={envelope.checks} onField={onField} />
        </Container>
      )}
      {envelope && <PlanPreview plan={envelope.plan} />}
    </SpaceBetween>
  );
}

// ───────────────────────── 마법사 틀 ─────────────────────────

// 받은 값만 그린다 (조회·저장·배포 요청은 아래 DeployWizard 가 맡는다)
export function WizardView({ step, draft, derived, errors = [], inventory, inventoryLoading = false, network, networkError = null, review, mode = "web",
  busy = false, onChange, onReplace = () => {}, onDatabase, onMode, onSource = () => {}, onNavigate, onCancel, onDeploy, onReloadReview, onField }) {
  const blocked = isBlocked(review?.envelope) || errors.length > 0;
  const steps = [
    <DatabaseStep draft={draft} derived={derived} errors={errors} inventory={inventory} loading={inventoryLoading}
      onDatabase={onDatabase} onChange={onChange} onMode={onMode} onSource={onSource} />,
    <NetworkStep draft={draft} derived={derived} errors={errors} inventory={inventory} network={network} networkError={networkError} onChange={onChange} />,
    <ApprovalStep draft={draft} derived={derived} errors={errors} inventory={inventory} mode={mode} onChange={onChange}
      onReplace={onReplace} />,
    <ReviewStep review={review} errors={errors} onField={onField} onReload={onReloadReview} />,
  ];
  return (
    <Wizard
      i18nStrings={{ stepNumberLabel: (n) => tr("{0}단계", [n]), collapsedStepsLabel: (n, t) => tr("{0}단계 중 {1}단계", [t, n]),
        cancelButton: tr("나가기"), previousButton: tr("이전"), nextButton: tr("다음"), optional: tr("선택"),
        navigationAriaLabel: tr("배포 마법사 단계") }}
      submitButtonText={tr("배포")}
      activeStepIndex={step}
      isLoadingNextStep={busy}
      onNavigate={({ detail }) => onNavigate(detail.requestedStepIndex)}
      onCancel={onCancel}
      onSubmit={onDeploy}
      // 마지막 단계의 배포 버튼은 오류 점검이 있는 동안 꺼 둔다 (기본 제출 버튼은 끌 수 없다)
      customPrimaryActions={step === REVIEW_STEP ? (
        <SpaceBetween direction="horizontal" size="xs">
          <Button variant="link" disabled={busy} onClick={onCancel}>{tr("나가기")}</Button>
          <Button disabled={busy} onClick={() => onNavigate(REVIEW_STEP - 1)}>{tr("이전")}</Button>
          <Button variant="primary" loading={busy} disabled={blocked || Boolean(review?.loading)}
            disabledReason={blocked && !review?.loading ? tr("오류로 표시된 점검과 입력 오류를 먼저 해결하세요.") : undefined} onClick={onDeploy}>{tr("배포")}</Button>
        </SpaceBetween>
      ) : undefined}
      steps={WIZARD_STEPS.map((s, i) => ({
        title: s.title, description: (usesMonitoring(draft) && s.monitoring) || s.description, content: steps[i],
        errorText: i < REVIEW_STEP && i === step && errorsForStep(errors, i).length ? tr("이 단계에 표시된 입력 오류를 고쳐야 다음 단계로 갈 수 있습니다.") : undefined,
      }))}
    />
  );
}

export default function DeployWizard({ status, notify, initialStep = 0, onChanged }) {
  const [draft, setDraft] = useState(null);
  const [derived, setDerived] = useState(null);
  const [errors, setErrors] = useState([]);
  const [inventory, setInventory] = useState(null);
  const [inventoryLoading, setInventoryLoading] = useState(false);
  const [network, setNetwork] = useState(null);
  const [networkError, setNetworkError] = useState(null);
  const [loadError, setLoadError] = useState(null);
  const [step, setStep] = useState(initialStep);
  const [busy, setBusy] = useState(false);
  const [review, setReview] = useState({ envelope: null, loading: false, error: null });
  const [confirmOpen, setConfirmOpen] = useState(false);
  const inventoryRequest = useRef(0);
  const subnetsTouched = useRef(false);
  const derivedRef = useRef(null);
  derivedRef.current = derived;
  // 배포를 막는 조건: 미리보기가 없거나 점검 중이거나, 오류 점검이나 입력 오류가 남아 있다
  const blocked = review.loading || isBlocked(review.envelope) || errors.length > 0;

  const save = async (value) => {
    const saved = await api(AI_DEPLOY_API.draft, { method: "POST", body: { draft: value } });
    const found = normalizeErrors(saved.errors);
    setErrors(found);
    if (saved.derived) setDerived(saved.derived);
    if (saved.draft) setDraft(adoptDerived(saved.draft, saved.derived));
    return { ...saved, errors: found };
  };

  const loadPlan = async () => {
    setReview({ envelope: null, loading: true, error: null });
    try { setReview({ envelope: await api(AI_DEPLOY_API.plan), loading: false, error: null }); }
    catch (e) { setReview({ envelope: null, loading: false, error: e }); }
  };

  // 단계를 옮길 때마다 저장한다. 앞으로 갈 때 지금 단계에 입력 오류가 있으면 머문다.
  const go = async (target, value = draft, from = step) => {
    setBusy(true);
    try {
      const saved = await save(value);
      // 오류는 입력란 아래와 단계 머리의 안내로 보인다 (알림으로 띄우면 고친 뒤에도 남는다)
      if (target > from && errorsForStep(saved.errors, from).length) return;
      setStep(target);
      if (target !== REVIEW_STEP) return;
      if ((saved.errors || []).length) setReview({ envelope: null, loading: false, error: null });
      else await loadPlan();
    } catch (e) { notify("error", errorText(e)); } finally { setBusy(false); }
  };

  useEffect(() => {
    let alive = true;
    (async () => {
      try {
        const stored = await api(AI_DEPLOY_API.draft);
        let found;
        // 고른 DB 에 맞는 후보를 받는다. 저장된 DB 가 더는 목록에 없으면(400) 질의 없이 다시 읽는다.
        try { found = await api(inventoryPath(stored.draft?.databases, enabledEngines(stored.draft))); }
        catch (e) { if (e.code !== "bad_request") throw e; found = await api(AI_DEPLOY_API.inventory); }
        if (!alive) return;
        const value = applyInventoryDefaults(adoptDerived(stored.draft, stored.derived), found, stored.derived);
        setDerived(stored.derived || null);
        setErrors(normalizeErrors(stored.errors));
        setInventory(found);
        setDraft(value);
        if (initialStep === REVIEW_STEP) go(REVIEW_STEP, value, REVIEW_STEP);      // "다시 실행": 저장된 입력으로 바로 점검한다
      } catch (e) { if (alive) setLoadError(e); }
    })();
    return () => { alive = false; };
  }, []);

  // 고른 DB 의 VPC 가 정해지면 그 VPC 의 서브넷을 읽는다
  const { vpcId } = lambdaVpc(inventory, draft);
  useEffect(() => {
    const path = networkPath(vpcId);
    setNetwork(null);
    setNetworkError(null);
    if (!path) return undefined;
    let alive = true;
    api(path).then((found) => { if (alive) setNetwork(found); }).catch((e) => { if (alive) setNetworkError(e); });
    return () => { alive = false; };
  }, [vpcId]);

  // 게시 방식에서 서브넷을 아직 고르지 않았으면 NAT 경로가 있는 프라이빗 서브넷을 골라 둔다 (직접 비운 뒤에는 다시 채우지 않는다)
  const infraMode = draft?.infra_mode;
  const subnetCount = (draft?.network?.subnet_ids || []).length;
  useEffect(() => {
    if (!network || infraMode !== "published" || subnetCount || subnetsTouched.current || isLocked(derivedRef.current, "network")) return;
    const ids = defaultSubnets(network, inventory);
    if (ids.length) setDraft((d) => setPath(d, "network.subnet_ids", ids));
  }, [network, inventory, infraMode, subnetCount]);

  const change = (path, value) => {
    if (path === "network.subnet_ids") subnetsTouched.current = true;
    setDraft((d) => setPath(d, path, value));
    setErrors((items) => clearFieldErrors(items, path));
  };

  // 서비스 조사: 스위치·환경·서비스가 함께 바뀌므로 초안을 통째로 바꾼다
  const replaceServices = (next) => {
    setDraft(next);
    setErrors((items) => clearFieldErrors(items, "app_services"));
  };

  // DB 를 바꾸면 그 엔진의 시크릿, 접두사, 서브넷 선택은 새 DB 에 맞게 다시 정한다.
  // "사용 안 함" 을 고르면 그 엔진을 끄고 (DB 와 시크릿을 비운다), DB 를 고르면 그 엔진을 다시 쓴다
  const changeDatabase = async (engine, identifier) => {
    const unused = identifier === ENGINE_UNUSED;
    let next = setEngine(draft, engine, !unused);
    next = setPath(next, `databases.${engine}`, unused ? "" : identifier);
    next = setPath(next, `master_secrets.${engine}`, "");
    next = pruneMoreActionRows(next, inventory);        // 그 엔진을 끄거나 같은 DB 를 고르면 "더 고른 DB" 에서 뺀다
    if (!isLocked(derivedRef.current, "infra_mode") && !usesMonitoring(next)) {
      next = { ...next, infra_mode: "", infra_prefix: "", network: { ...next.network, subnet_ids: [] } };
      subnetsTouched.current = false;
    }
    setDraft(next);
    setErrors((items) => clearFieldErrors(items, "engines", `databases.${engine}`, `master_secrets.${engine}`, "infra_mode", "infra_prefix", "network"));
    const request = ++inventoryRequest.current;
    setInventoryLoading(true);
    try {
      const found = await api(inventoryPath(listedDatabases(inventory, next.databases), enabledEngines(next)));
      if (request !== inventoryRequest.current) return;
      setInventory(found);
      setDraft((d) => applyInventoryDefaults(d, found, derivedRef.current));
    } catch (e) { if (request === inventoryRequest.current) notify("error", errorText(e)); }
    finally { if (request === inventoryRequest.current) setInventoryLoading(false); }
  };

  // 조사 대상을 정하는 곳을 바꾼다 (모니터링하는 DB ↔ 접두사). 스택이 없으면 엔진 · 접두사 · 서브넷을 그 방식의 기본값으로 되돌린다
  const changeTargetSource = (source) => {
    subnetsTouched.current = false;
    setDraft((d) => applyInventoryDefaults(switchTargetSource(d, source, inventory, derivedRef.current), inventory, derivedRef.current));
    setErrors((items) => clearFieldErrors(items, "target_source", "engines", "databases", "master_secrets", "infra_mode", "infra_prefix", "network"));
  };

  const changeMode = (mode) => {
    subnetsTouched.current = false;
    // 기존 Export 방식에서는 서브넷을 고르지 않는다 (Export 의 서브넷을 쓴다)
    setDraft((d) => { const next = switchMode(d, mode, inventory); return mode === "existing" ? setPath(next, "network.subnet_ids", []) : next; });
    setErrors((items) => clearFieldErrors(items, "infra_mode", "infra_prefix", "network"));
  };

  const deploy = async (confirm) => {
    setConfirmOpen(false);
    if (blocked) return;          // 점검을 통과한 미리보기가 있을 때만 보낸다 (서버도 같은 점검을 다시 한다)
    setBusy(true);
    try {
      const started = await api(AI_DEPLOY_API.deploy, { method: "POST", body: { confirm, digest: review.envelope.digest } });
      onChanged?.();
      navigate(jobHref(started.job_id));
    } catch (e) {
      notify("error", errorText(e));
      // 계획이 바뀌었거나 점검에 걸렸으면 새 미리보기와 점검 결과를 보여 준다
      if (["plan_changed", "preflight_failed"].includes(e.code)) await loadPlan();
      if (["job_running", "state_conflict"].includes(e.code)) onChanged?.();
    } finally { setBusy(false); }
  };

  const leave = async () => {
    setBusy(true);
    try { await save(draft); navigate(AI_DEPLOY_HREF.status); }
    catch (e) { notify("error", tr("초안을 저장하지 못했습니다. {0}", [errorText(e)])); }
    finally { setBusy(false); }
  };

  if (loadError) {
    return <Alert type="error" header={tr("배포 마법사를 열지 못했습니다")} action={<Button href={AI_DEPLOY_HREF.status}>{tr("배포 상태")}</Button>}>{errorText(loadError)}</Alert>;
  }
  if (!draft) return <Box padding="l"><Spinner /> {tr("저장된 초안과 DB 목록을 불러오는 중입니다.")}</Box>;
  const plan = review.envelope?.plan;
  return (
    <>
      <WizardView step={step} draft={draft} derived={derived} errors={errors} inventory={inventory} inventoryLoading={inventoryLoading}
        network={network} networkError={networkError} review={review} mode={status?.mode} busy={busy}
        onChange={change} onReplace={replaceServices} onDatabase={changeDatabase} onMode={changeMode} onSource={changeTargetSource}
        onNavigate={(target) => go(target)}
        onCancel={leave}
        onDeploy={() => { if (!blocked) setConfirmOpen(true); }} onReloadReview={() => go(REVIEW_STEP)} onField={(field) => go(stepForField(field) ?? step)} />
      <TypedConfirmModal visible={confirmOpen} title={tr("AI 스택 배포")} expected={plan?.confirm_text || ""} subject={tr("환경 이름")} actionLabel={tr("배포")}
        danger={plan?.target_source === TARGET_SOURCE.monitoring
          ? tr("IAM 역할, Lambda, AgentCore 리소스를 만들고, 조치 계정을 만들 DB 를 골랐다면 그 DB 에 계정을 만듭니다. 요금이 발생합니다. 미리보기의 내용을 확인했는지 다시 보세요.")
          : tr("고른 엔진의 DB에 계정을 만들고 IAM 역할, Lambda, AgentCore 리소스를 만듭니다. 요금이 발생합니다. 미리보기의 내용을 확인했는지 다시 보세요.")}
        onCancel={() => setConfirmOpen(false)} onConfirm={deploy}>
        {plan?.target_source === TARGET_SOURCE.monitoring
          ? <Box>{trx("환경 {0} · 스택 {1}개 · 조사 대상 {2}개 (모니터링하는 DB) · 조치 계정을 만드는 DB {3}개", [plan?.env_name, (plan?.stacks || []).length, (plan?.targets || []).length, (plan?.databases || []).length])}</Box>
          : <Box>{trx("환경 {0} · DB 접두사 {1} · 스택 {2}개 · 대상 DB {3}개", [plan?.env_name, plan?.infra_prefix, (plan?.stacks || []).length, (plan?.databases || []).length])}</Box>}
      </TypedConfirmModal>
    </>
  );
}
