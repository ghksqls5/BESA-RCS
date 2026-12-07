"use client";

import { useCallback, useEffect, useState } from "react";
import { apiFetch } from "@/lib/api";

interface Lamp {
  lamp_no: number;
  board_name: string;
  ip_address: string | null;
  discovered_address: string | null;
  mac_address: string | null;
  channel: number;
  poi_id: number | null;
  poi_name: string | null;
  is_enabled: boolean;
  online: boolean | null;
  board_error: string | null;
}

interface LampList {
  lamp_api_url: string;
  lamp_server_online: boolean;
  lamps: Lamp[];
  pois: { id: number; name: string }[];
}

const STATUS_POLL_MS = 5000;

// 프로젝트명은 BESA. 보드 펌웨어가 아직 'vesa-lampN' 이름만 허용해서 보드·DB 의 실제 이름은 vesa 로
// 남아 있음 → 화면 표시만 besa 로 바꾼다 (통신·DB 는 실제 이름 그대로).
const displayBoardName = (name: string) => name.replace(/vesa-lamp/g, "besa-lamp");

const cell: React.CSSProperties = {
  padding: "10px 12px",
  borderBottom: "1px solid var(--border-color)",
  fontSize: 13,
  textAlign: "left",
};

const button: React.CSSProperties = {
  padding: "6px 12px",
  background: "transparent",
  color: "var(--text-primary)",
  border: "1px solid var(--border-color)",
  borderRadius: 6,
  cursor: "pointer",
  fontSize: 12,
};

export function LampSettingsTab() {
  const [data, setData] = useState<LampList | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [busy, setBusy] = useState<number | null>(null);

  const load = useCallback(async () => {
    try {
      setData(await apiFetch<LampList>("/api/lamps"));
      setError(null);
    } catch (e: any) {
      setError(`불러오기 실패: ${e?.message || e}`);
    }
  }, []);

  useEffect(() => {
    load();
    const timer = setInterval(load, STATUS_POLL_MS);
    return () => clearInterval(timer);
  }, [load]);

  const flash = (text: string) => {
    setMessage(text);
    setTimeout(() => setMessage(null), 2500);
  };

  const changePoi = async (lamp: Lamp, value: string) => {
    const poiId = value === "" ? null : Number(value);
    setBusy(lamp.lamp_no);
    try {
      await apiFetch(`/api/lamps/${lamp.lamp_no}`, {
        method: "PUT",
        body: JSON.stringify({ poi_id: poiId }),
      });
      await load();
      flash(`램프 ${lamp.lamp_no}번 저장됨`);
    } catch (e: any) {
      setError(`저장 실패: ${e?.message || e}`);
    } finally {
      setBusy(null);
    }
  };

  const toggleEnabled = async (lamp: Lamp) => {
    setBusy(lamp.lamp_no);
    try {
      await apiFetch(`/api/lamps/${lamp.lamp_no}`, {
        method: "PUT",
        body: JSON.stringify({ is_enabled: !lamp.is_enabled }),
      });
      await load();
    } catch (e: any) {
      setError(`저장 실패: ${e?.message || e}`);
    } finally {
      setBusy(null);
    }
  };

  const test = async (lamp: Lamp, on: boolean) => {
    setBusy(lamp.lamp_no);
    try {
      const res = await apiFetch<{ applied: boolean }>(`/api/lamps/${lamp.lamp_no}/test`, {
        method: "POST",
        body: JSON.stringify({ on }),
      });
      flash(
        res.applied
          ? `램프 ${lamp.lamp_no}번 ${on ? "켜짐" : "꺼짐"}`
          : `램프 ${lamp.lamp_no}번 보드가 오프라인 — 연결되면 적용됩니다`
      );
      setError(null);
    } catch (e: any) {
      setError(`램프 ${lamp.lamp_no}번 ${on ? "켜기" : "끄기"} 실패: ${e?.message || e}`);
    } finally {
      setBusy(null);
    }
  };

  // 같은 포인트에 연결된 램프가 여럿이면 표시 (둘 다 켜짐 — 의도인지 확인용)
  const poiCount = new Map<number, number>();
  data?.lamps.forEach((l) => l.poi_id && poiCount.set(l.poi_id, (poiCount.get(l.poi_id) ?? 0) + 1));

  return (
    <div style={{ padding: 24, maxWidth: 900 }}>
      <h3 style={{ marginTop: 0 }}>램프 설정</h3>
      <p style={{ color: "var(--text-muted)", fontSize: 13, marginBottom: 16 }}>
        로봇이 연결된 포인트에 도착하면 그 램프(경광등+부저)가 켜지고, 로봇이 떠나면 꺼집니다.
        <br />
        목록은 DB(lamp_configs)에 등록된 램프입니다. 램프 서버가 새 보드(besa-lampN)를 발견하면 N번 램프로 자동 등록됩니다.
      </p>

      {data && (
        <div style={{ fontSize: 13, marginBottom: 12 }}>
          램프 서버 ({data.lamp_api_url}):{" "}
          {data.lamp_server_online ? (
            <span style={{ color: "var(--color-success, #4caf50)" }}>연결됨</span>
          ) : (
            <span style={{ color: "var(--color-error, #e94560)" }}>
              연결 안 됨 — server 폴더의 램프 서버가 실행 중인지 확인하세요
            </span>
          )}
        </div>
      )}

      <table style={{ width: "100%", borderCollapse: "collapse" }}>
        <thead>
          <tr style={{ color: "var(--text-muted)" }}>
            <th style={cell}>램프</th>
            <th style={cell}>보드</th>
            <th style={cell}>IP</th>
            <th style={cell}>상태</th>
            <th style={cell}>연결 포인트</th>
            <th style={cell}>사용</th>
            <th style={cell}>테스트</th>
          </tr>
        </thead>
        <tbody>
          {data?.lamps.map((lamp) => {
            const missingPoi = lamp.poi_id != null && !data.pois.some((p) => p.id === lamp.poi_id);
            const shared = lamp.poi_id != null && (poiCount.get(lamp.poi_id) ?? 0) > 1;
            // 보드가 오프라인이면 자동으로 흐리게 + 연결 포인트·사용·테스트 모두 잠금
            const offline = lamp.online === false;
            const ipMismatch =
              !!lamp.ip_address && !!lamp.discovered_address && lamp.ip_address !== lamp.discovered_address;
            return (
              <tr key={lamp.lamp_no} style={{ opacity: lamp.is_enabled && !offline ? 1 : 0.45 }}>
                <td style={{ ...cell, fontWeight: 600 }}>{lamp.lamp_no}번 램프</td>
                <td style={cell} title={lamp.board_name.startsWith("vesa-") ? `보드 내부 이름: ${lamp.board_name} (펌웨어 변경 전)` : undefined}>
                  {displayBoardName(lamp.board_name)}
                </td>
                <td style={cell}>
                  {lamp.ip_address ?? lamp.discovered_address ?? <span style={{ color: "var(--text-muted)" }}>-</span>}
                  {lamp.mac_address && (
                    <div style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 4, fontFamily: "monospace" }}>
                      {lamp.mac_address}
                    </div>
                  )}
                  {ipMismatch && (
                    <div style={{ fontSize: 11, color: "var(--color-error, #e94560)", marginTop: 4 }}>
                      실제 연결 IP: {lamp.discovered_address} — DB 값 확인 필요
                    </div>
                  )}
                </td>
                <td style={cell}>
                  {lamp.online == null ? (
                    <span style={{ color: "var(--text-muted)" }}>-</span>
                  ) : lamp.online ? (
                    <span style={{ color: "var(--color-success, #4caf50)" }}>● 온라인</span>
                  ) : (
                    <span style={{ color: "var(--color-error, #e94560)" }}>● 오프라인</span>
                  )}
                  {lamp.board_error && (
                    <div style={{ fontSize: 11, color: "var(--color-error, #e94560)", marginTop: 4 }}>
                      연결 차단: {displayBoardName(lamp.board_error)} — DB의 IP를 확인하세요
                    </div>
                  )}
                </td>
                <td style={cell}>
                  <select
                    value={lamp.poi_id ?? ""}
                    disabled={busy === lamp.lamp_no || offline}
                    title={offline ? "보드가 오프라인이라 변경할 수 없습니다" : undefined}
                    onChange={(e) => changePoi(lamp, e.target.value)}
                    style={{
                      padding: "6px 8px", fontSize: 13, minWidth: 160, cursor: offline ? "not-allowed" : "pointer",
                      background: "var(--bg-surface-2)", color: "var(--text-primary)",
                      border: "1px solid var(--border-color)", borderRadius: 6,
                    }}
                  >
                    <option value="">(연결 안 함)</option>
                    {missingPoi && (
                      <option value={lamp.poi_id!}>{lamp.poi_name ?? `#${lamp.poi_id}`} (현재 맵에 없음)</option>
                    )}
                    {data.pois.map((p) => (
                      <option key={p.id} value={p.id}>{p.name}</option>
                    ))}
                  </select>
                  {shared && (
                    <div style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 4 }}>
                      다른 램프와 같은 포인트 — 함께 켜집니다
                    </div>
                  )}
                </td>
                <td style={cell}>
                  <input
                    type="checkbox"
                    checked={lamp.is_enabled}
                    disabled={busy === lamp.lamp_no || offline}
                    title={offline ? "보드가 오프라인이라 변경할 수 없습니다" : undefined}
                    onChange={() => toggleEnabled(lamp)}
                  />
                </td>
                <td style={cell}>
                  <div style={{ display: "flex", gap: 6 }}>
                    <button
                      style={{ ...button, cursor: offline ? "not-allowed" : "pointer" }}
                      disabled={busy === lamp.lamp_no || offline}
                      title={offline ? "보드가 오프라인이라 테스트할 수 없습니다" : undefined}
                      onClick={() => test(lamp, true)}
                    >
                      켜기
                    </button>
                    <button
                      style={{ ...button, cursor: offline ? "not-allowed" : "pointer" }}
                      disabled={busy === lamp.lamp_no || offline}
                      title={offline ? "보드가 오프라인이라 테스트할 수 없습니다" : undefined}
                      onClick={() => test(lamp, false)}
                    >
                      끄기
                    </button>
                  </div>
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>

      {data && data.lamps.length === 0 && (
        <p style={{ color: "var(--text-muted)", fontSize: 13, marginTop: 12 }}>
          등록된 램프가 없습니다. 램프 보드 전원과 램프 서버와 같은 네트워크인지 확인하거나, DB(lamp_configs)에 직접 등록하세요.
        </p>
      )}
      {data && data.lamps.length > 0 && data.pois.length === 0 && (
        <p style={{ color: "var(--text-muted)", fontSize: 13, marginTop: 12 }}>
          선택할 포인트가 없습니다. 맵 관리에서 맵을 [메인 적용]하고 작업 포인트(랙 위치)를 등록하세요.
        </p>
      )}
      <div style={{ minHeight: 20, marginTop: 12, fontSize: 13 }}>
        {message && <span style={{ color: "var(--color-success, #4caf50)" }}>{message}</span>}
        {error && <span style={{ color: "var(--color-error, #e94560)" }}>{error}</span>}
      </div>
    </div>
  );
}
