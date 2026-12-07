"use client";

import { useEffect, useRef, useState } from "react";

const API = process.env.NEXT_PUBLIC_API_URL || "";

const POLL_MS = 1000;  // 도착을 빨리 띄우기 위해 1초 (백엔드 이동 완료 확인은 0.5초)
const AUTO_CLOSE_MS = 5000;  // 관제 화면은 상주 인원이 없으므로 짧게
const MAX_VISIBLE = 3;

// 이 상태로 바뀌면 "그 위치에 도착"으로 본다
const ARRIVED = new Set(["awaiting_next", "awaiting_confirm"]);

type DispatchSession = {
  id: number;
  robot_name: string | null;
  status: string;
  current_poi_id: number | null;
  current_poi_name: string | null;
  target_poi_id: number | null;
  target_poi_name: string | null;
  lamp_poi_id: number | null;
};

type Notice = {
  key: string;
  sessionId: number;
  poiId: string;
  robotName: string;
  poiName: string;
  at: Date;
};

function s_lit(sessions: DispatchSession[], n: Notice): boolean {
  const s = sessions.find((x) => x.id === n.sessionId);
  return !!s && s.lamp_poi_id != null && String(s.lamp_poi_id) === n.poiId;
}

/**
 * 관제 맵 위 도착 알림.
 * - /api/dispatch/status 를 폴링해 세션이 새 위치에 "도착" 상태로 바뀌는 순간만 알린다
 * - 페이지를 처음 열 때 이미 도착해 있던 로봇은 알리지 않음 (첫 폴링은 기준값만 저장)
 * - 닫힘: [확인] / 5초 경과 / 태블릿 [도착 확인](램프 꺼짐) / 로봇이 그 위치를 떠남 — 먼저 일어나는 것
 */
export function ArrivalNotice() {
  const [notices, setNotices] = useState<Notice[]>([]);
  const lastArrival = useRef<Map<number, string> | null>(null); // session id -> "poi_id" (도착 상태일 때)
  const timers = useRef<Map<string, ReturnType<typeof setTimeout>>>(new Map());
  const open = useRef<Notice[]>([]);            // 폴링 콜백에서 현재 알림 목록 참조용
  const lampSeen = useRef<Set<string>>(new Set()); // 램프 켜진 걸 본 알림 — 이후 꺼지면 [도착 확인]된 것
  const notified = useRef<Map<number, string>>(new Map()); // session id -> 이미 알린 poi (같은 도착 중복 방지)

  const dismiss = (key: string) => {
    open.current = open.current.filter((n) => n.key !== key);
    setNotices(open.current);
    const t = timers.current.get(key);
    if (t) clearTimeout(t);
    timers.current.delete(key);
    lampSeen.current.delete(key);
  };

  useEffect(() => {
    let cancelled = false;

    const poll = async () => {
      let sessions: DispatchSession[];
      try {
        const res = await fetch(`${API}/api/dispatch/status`);
        if (!res.ok) return;
        const data = await res.json();
        sessions = Array.isArray(data?.sessions) ? data.sessions : [];
      } catch {
        return;
      }
      if (cancelled) return;

      // 도착 = 도착 상태(awaiting_*) 이거나, 아직 정렬 중(moving)이지만 목적지 램프가 이미 켜진 조기 도착
      const current = new Map<number, string>();
      for (const s of sessions) {
        if (ARRIVED.has(s.status) && s.current_poi_id != null) current.set(s.id, String(s.current_poi_id));
        else if (s.status === "moving" && s.lamp_poi_id != null && s.lamp_poi_id === s.target_poi_id)
          current.set(s.id, String(s.lamp_poi_id));
      }
      // 그 위치를 떠난(또는 세션 종료) 경우에만 다시 알릴 수 있게 기록 해제
      for (const [id, poi] of [...notified.current]) {
        const s = sessions.find((x) => x.id === id);
        if (!s || (String(s.current_poi_id) !== poi && String(s.target_poi_id) !== poi)) notified.current.delete(id);
      }

      const previous = lastArrival.current;
      lastArrival.current = current;
      if (previous === null) return; // 첫 폴링 — 기준값만

      // 열린 알림 정리 — 로봇이 떠났거나, 태블릿 [도착 확인]으로 램프가 꺼졌으면 닫음
      const byId = new Map(sessions.map((s) => [s.id, s]));
      for (const n of [...open.current]) {
        const s = byId.get(n.sessionId);
        if (!s || current.get(n.sessionId) !== n.poiId) { dismiss(n.key); continue; }
        const lit = s.lamp_poi_id != null && String(s.lamp_poi_id) === n.poiId;
        if (lit) lampSeen.current.add(n.key);
        else if (lampSeen.current.has(n.key)) dismiss(n.key);
      }

      const fresh: Notice[] = [];
      for (const s of sessions) {
        const poi = current.get(s.id);
        if (poi !== undefined && previous.get(s.id) !== poi && notified.current.get(s.id) !== poi) {
          notified.current.set(s.id, poi);
          fresh.push({
            key: `${s.id}:${poi}:${Date.now()}`,
            sessionId: s.id,
            poiId: poi,
            robotName: s.robot_name || `로봇 #${s.id}`,
            poiName: (String(s.current_poi_id) === poi ? s.current_poi_name : s.target_poi_name) || `위치 #${poi}`,
            at: new Date(),
          });
        }
      }
      if (fresh.length === 0) return;

      const kept = [...open.current, ...fresh];
      for (const n of kept.slice(0, Math.max(0, kept.length - MAX_VISIBLE))) dismiss(n.key);
      open.current = kept.slice(-MAX_VISIBLE);
      setNotices(open.current);
      for (const n of fresh) {
        if (s_lit(sessions, n)) lampSeen.current.add(n.key);
        timers.current.set(n.key, setTimeout(() => dismiss(n.key), AUTO_CLOSE_MS));
      }
    };

    poll();
    const interval = setInterval(poll, POLL_MS);
    return () => {
      cancelled = true;
      clearInterval(interval);
      timers.current.forEach((t) => clearTimeout(t));
      timers.current.clear();
    };
  }, []);

  if (notices.length === 0) return null;

  return (
    <div className="arrival-notice-layer" role="status" aria-live="polite">
      {notices.map((n) => (
        <div key={n.key} className="arrival-notice">
          <div className="arrival-notice__icon" aria-hidden>🔔</div>
          <div className="arrival-notice__body">
            <div className="arrival-notice__title">
              <b>{n.poiName}</b> 도착
            </div>
            <div className="arrival-notice__meta">
              {n.robotName} · {n.at.toLocaleTimeString("ko-KR", { hour: "2-digit", minute: "2-digit", second: "2-digit" })}
            </div>
          </div>
          <button type="button" className="arrival-notice__ok" onClick={() => dismiss(n.key)}>
            확인
          </button>
        </div>
      ))}
    </div>
  );
}
