// 되돌리기 어려운 작업(배포·제거·가져오기)의 확인 창. 정해진 문구를 그대로 입력해야 실행 버튼이 켜진다.
// 서버도 같은 문구를 검사한다. 설치 화면의 ConfirmModal 은 "프로젝트 이름" 문구가 고정이라 따로 둔다.
import { useEffect, useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import FormField from "@cloudscape-design/components/form-field";
import Input from "@cloudscape-design/components/input";
import Modal from "@cloudscape-design/components/modal";
import SpaceBetween from "@cloudscape-design/components/space-between";
import { confirmMatches } from "../../ai-deploy-model.js";
import { t } from "../../i18n.js";

export function ConfirmBody({ danger, children, expected, subject = t("환경 이름"), placeholder, text, onText }) {
  return (
    <SpaceBetween size="m">
      {Boolean(danger) && <Alert type="warning">{danger}</Alert>}
      {children}
      <FormField label={t("확인을 위해 {0} {1} 을 입력하세요", [subject, expected || ""])}
        constraintText={t("대소문자와 띄어쓰기까지 같아야 합니다.")}>
        <Input value={text} onChange={({ detail }) => onText(detail.value)} placeholder={placeholder || t("위 문구를 그대로 입력")}
          ariaLabel={t("확인 문구")} autoComplete={false} spellcheck={false} />
      </FormField>
    </SpaceBetween>
  );
}

export function ConfirmFooter({ text, expected, actionLabel = t("실행"), loading = false, onCancel, onConfirm }) {
  return (
    <Box float="right">
      <SpaceBetween direction="horizontal" size="xs">
        <Button variant="link" disabled={loading} onClick={onCancel}>{t("닫기")}</Button>
        <Button variant="primary" loading={loading} disabled={!confirmMatches(text, expected)} onClick={() => onConfirm(text)}>{actionLabel}</Button>
      </SpaceBetween>
    </Box>
  );
}

export default function TypedConfirmModal({ visible, title, expected, subject, danger, children, actionLabel, loading = false,
  initialText = "", placeholder, onCancel, onConfirm }) {
  const [text, setText] = useState(initialText);
  // 창을 닫으면 입력을 지운다: 다음에 열 때 이전 입력으로 버튼이 켜져 있으면 안 된다
  useEffect(() => { if (!visible) setText(initialText); }, [visible, initialText]);
  return (
    <Modal visible={visible} header={title} onDismiss={() => { if (!loading) onCancel(); }}
      footer={<ConfirmFooter text={text} expected={expected} actionLabel={actionLabel} loading={loading} onCancel={onCancel} onConfirm={onConfirm} />}>
      <ConfirmBody danger={danger} expected={expected} subject={subject} placeholder={placeholder} text={text} onText={setText}>{children}</ConfirmBody>
    </Modal>
  );
}
