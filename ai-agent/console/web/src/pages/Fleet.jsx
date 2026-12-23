// 대상 DB: 현재 역할(writer/reader), 수집 상태 경고, 최근 조사
import { useEffect, useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Badge from "@cloudscape-design/components/badge";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Cards from "@cloudscape-design/components/cards";
import Header from "@cloudscape-design/components/header";
import Link from "@cloudscape-design/components/link";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import { api } from "../api.js";
import { ENGINE_LABEL, fmtShortTime, shortTarget, statusOf } from "../format.js";
import { t } from "../i18n.js";

export default function Fleet() {
  const [items, setItems] = useState(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    const ac = new AbortController();
    setLoading(true); setError("");
    api("/api/fleet", {signal:ac.signal})
      .then((d) => { if (!ac.signal.aborted) setItems(d); })
      .catch((e) => { if (!ac.signal.aborted) setError(e.message); })
      .finally(() => { if (!ac.signal.aborted) setLoading(false); });
    return () => ac.abort();
  }, [revision]);

  return (
    <SpaceBetween size="m">
    {error && <Alert type="error" header={t("대상 DB를 불러오지 못했습니다")}
      action={<Button onClick={() => setRevision((v) => v + 1)}>{t("다시 시도")}</Button>}>
      {error === "unauthorized" ? t("콘솔 실행 시 출력된 인증 URL로 이 탭을 열어주세요. 주소만 복사한 새 탭에는 인증이 전달되지 않습니다.") : error}
      {items && t(" 마지막으로 조회한 목록이며 현재 상태로 판단하지 마세요.")}
    </Alert>}
    <Cards
      loading={loading}
      loadingText={t("불러오는 중")}
      items={items || []}
      header={<Header variant="h1" counter={items ? `(${items.length})` : ""} actions={<Button iconName="refresh" loading={loading} onClick={() => setRevision((v) => v + 1)}>{t("새로고침")}</Button>} description={(items || []).some((c) => c.listed)
        ? t("이 콘솔이 모니터링하는 DB 가운데 에이전트가 조사할 수 있는 DB · 모니터링 대상이 바뀌면 따라갑니다 · 이름을 누르면 실시간 상태")
        : t("AI 스택 배포에서 정한 접두사로 시작하는, 에이전트가 조사할 수 있는 DB · 이름을 누르면 실시간 상태")}>{t("대상 DB")}</Header>}
      cardDefinition={{
        header: (c) => <Link fontSize="heading-m" href={`#/fleet/${c.target_id}`}>{shortTarget(c.target_id)}</Link>,
        sections: [
          { id: "engine", header: t("엔진"), content: (c) => ENGINE_LABEL[c.engine] || c.engine },
          { id: "live", content: (c) => <Link href={`#/fleet/${c.target_id}`}>{t("실시간 상태 보기 →")}</Link> },
          { id: "status", header: t("상태"), content: (c) => <StatusIndicator type={c.status === "available" ? "success" : "warning"}>{c.status || "-"}</StatusIndicator> },
          {
            id: "roles", header: t("역할"),
            content: (c) => c.kind === "cluster"
              ? <Box variant="code">writer {c.writer || "-"}<br />reader {(c.readers || []).join(", ") || "-"}</Box>
              : <Box color="text-body-secondary">{c.kind === "replication_group" ? "replication group" : c.role === "replica" ? t("읽기 복제본") : "single instance"}</Box>,
          },
          {
            // 모니터링하는 DB 를 조사하는 배포에서만 보인다 (visibleSections): 대상마다 조사 방식이 다르다
            id: "scope", header: t("조사 방식"),
            content: (c) => <><Box>{c.direct_sql ? t("DB 직접 조회 · AWS 지표 · 로그") : t("AWS 지표 · 로그")}</Box>
              {(c.notes || []).map((note) => <Box key={note} variant="small" color="text-body-secondary">{note}</Box>)}</>,
          },
          {
            id: "warn", header: t("수집 상태"),
            content: (c) => c.warnings.length
              ? <SpaceBetween direction="horizontal" size="xxs">{c.warnings.map((w) => <Badge key={w} color="severity-medium">{w}</Badge>)}</SpaceBetween>
              : <StatusIndicator type="success">{t("경고 없음")}</StatusIndicator>,
          },
          {
            id: "latest", header: t("최근 조사"),
            content: (c) => c.latest
              ? <Link href={`#/incident/${c.latest.incident_id}`}><StatusIndicator type={statusOf(c.latest.status).type}>{statusOf(c.latest.status).label}</StatusIndicator> {fmtShortTime(c.latest.started_at)}</Link>
              : <Box color="text-body-secondary">{t("없음")}</Box>,
          },
        ],
      }}
      visibleSections={["engine", "live", "status", "roles", ...((items || []).some((c) => c.listed) ? ["scope"] : []), "warn", "latest"]}
      cardsPerRow={[{ cards: 1 }, { minWidth: 700, cards: 2 }, { minWidth: 1200, cards: 4 }]}
      empty={<Box textAlign="center">{error ? t("조회 실패로 목록을 표시할 수 없습니다") : t("대상이 없습니다")}</Box>}
    />
    </SpaceBetween>
  );
}
