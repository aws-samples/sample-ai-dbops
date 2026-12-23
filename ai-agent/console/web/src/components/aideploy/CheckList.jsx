// 사전 요건 점검 목록. 오류가 맨 위. 입력 값에 묶인 점검은 그 값을 고치는 단계로 가는 링크를 단다.
// 점검 제목과 설명은 서버가 쓴 한국어 문장을 그대로 보여 준다 (코드를 번역하지 않는다).
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Table from "@cloudscape-design/components/table";
import { SEVERITY, checkSummary, sortChecks, stepForField, stepLinkLabel } from "../../ai-deploy-model.js";
import { t } from "../../i18n.js";

export default function CheckList({ checks, onField, empty = t("점검 결과가 없습니다.") }) {
  const rows = sortChecks(checks);
  return (
    <SpaceBetween size="xs">
      <Box color="text-body-secondary">{checkSummary(rows)}</Box>
      <Table variant="embedded" wrapLines items={rows} trackBy={(c) => `${c.id}:${c.field || ""}:${c.detail || ""}`} empty={empty}
        columnDefinitions={[
          { id: "severity", header: t("결과"), width: 110, minWidth: 100,
            cell: (c) => { const s = SEVERITY[c.severity] || SEVERITY.info; return <StatusIndicator type={s.type}>{s.label}</StatusIndicator>; } },
          { id: "title", header: t("점검"), width: 260, minWidth: 180, cell: (c) => <><Box variant="span" color="text-body-secondary">{c.id}</Box> {c.title}</> },
          { id: "detail", header: t("확인 내용"), cell: (c) => (
            <SpaceBetween size="xxs">
              <Box>{c.detail || "-"}</Box>
              {onField && stepForField(c.field) !== null &&
                <Button variant="inline-link" ariaLabel={`${c.id} ${stepLinkLabel(c.field)}`} onClick={() => onField(c.field)}>{stepLinkLabel(c.field)}</Button>}
            </SpaceBetween>
          ) },
        ]} />
    </SpaceBetween>
  );
}
