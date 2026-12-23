// 조치 계정의 권한 범위 경고. 마법사 1단계(조치 계정을 만들 DB 를 고르는 곳)와 배포 미리보기(DB 계정과 권한)에 같은 문장을 쓴다.
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import SpaceBetween from "@cloudscape-design/components/space-between";
import { ACTION_SCOPE_WARNING } from "../../ai-deploy-model.js";

export default function ActionScopeWarning() {
  return (
    <Alert type="warning" header={ACTION_SCOPE_WARNING.header}>
      <SpaceBetween size="xxs">
        {ACTION_SCOPE_WARNING.lines.map((line) => <Box key={line}>{line}</Box>)}
      </SpaceBetween>
    </Alert>
  );
}
