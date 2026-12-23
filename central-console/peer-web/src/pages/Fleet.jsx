// 대상 DB: 현재 역할(writer/reader), 수집 상태 경고, 최근 조사
import { useEffect, useState } from "react";
import Badge from "@cloudscape-design/components/badge";
import Box from "@cloudscape-design/components/box";
import Cards from "@cloudscape-design/components/cards";
import Header from "@cloudscape-design/components/header";
import Link from "@cloudscape-design/components/link";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import { api } from "../api.js";
import { ENGINE_LABEL, fmtShortTime, shortTarget, statusOf } from "../format.js";
import { t } from "../i18n.js";

export default function Fleet({ notify }) {
  const [items, setItems] = useState(null);
  useEffect(() => { api("/api/fleet").then(setItems).catch((e) => notify("error", e.message)); }, [notify]);

  return (
    <Cards
      loading={!items}
      loadingText={t("불러오는 중")}
      items={items || []}
      header={<Header variant="h1" counter={items ? `(${items.length})` : ""} description={t("AI 스택 배포에서 정한 접두사로 시작하는, 에이전트가 조사할 수 있는 DB · 이름을 누르면 실시간 상태")}>{t("대상 DB")}</Header>}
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
              : <Box color="text-body-secondary">{c.kind === "replication_group" ? "replication group" : "single instance"}</Box>,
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
      cardsPerRow={[{ cards: 1 }, { minWidth: 700, cards: 2 }, { minWidth: 1200, cards: 4 }]}
      empty={<Box textAlign="center">{t("대상이 없습니다")}</Box>}
    />
  );
}
