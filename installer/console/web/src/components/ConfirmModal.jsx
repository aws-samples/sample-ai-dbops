import React, { useState } from "react";
import Modal from "@cloudscape-design/components/modal";
import Box from "@cloudscape-design/components/box";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Button from "@cloudscape-design/components/button";
import FormField from "@cloudscape-design/components/form-field";
import Input from "@cloudscape-design/components/input";
import Alert from "@cloudscape-design/components/alert";
import { t } from "../i18n.js";

// 되돌리기 어려운 작업: 프로젝트 이름을 다시 입력해야 실행 (서버도 같은 값을 검사한다)
export default function ConfirmModal({ visible, title, project, children, actionLabel = t("실행"), danger, onCancel, onConfirm }) {
  const [text, setText] = useState("");
  const ok = text === project;
  return (
    <Modal
      visible={visible}
      onDismiss={() => { setText(""); onCancel(); }}
      header={title}
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button variant="link" onClick={() => { setText(""); onCancel(); }}>{t("취소")}</Button>
            <Button variant="primary" disabled={!ok} onClick={() => { setText(""); onConfirm(project); }}>{actionLabel}</Button>
          </SpaceBetween>
        </Box>
      }
    >
      <SpaceBetween size="m">
        {danger && <Alert type="warning">{danger}</Alert>}
        {children}
        <FormField label={t("확인을 위해 프로젝트 이름 \"{0}\"을 입력하세요", [project])}>
          <Input value={text} onChange={({ detail }) => setText(detail.value)} placeholder={t("위 문구를 그대로 입력")} />
        </FormField>
      </SpaceBetween>
    </Modal>
  );
}
