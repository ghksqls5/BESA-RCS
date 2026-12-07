"use client";

import { useState } from "react";
import type { LineEditPopupProps, LineDirection } from "@/lib/types/map";

const directions: { value: LineDirection; label: string; icon: string }[] = [
  { value: "forward", label: "A \u2192 B (정방향)", icon: "\u2192" },
  { value: "backward", label: "B \u2192 A (역방향)", icon: "\u2190" },
  { value: "bidirectional", label: "A \u2194 B (양방향)", icon: "\u2194" },
];

export function LineEditPopup({
  line,
  fromPoiName,
  toPoiName,
  onUpdate,
  onDelete,
  onClose,
}: LineEditPopupProps) {
  const [direction, setDirection] = useState<LineDirection>(line.direction);
  const [strict, setStrict] = useState<boolean>(!!line.strict);
  const [speed, setSpeed] = useState<string>(line.runSpeed ? String(line.runSpeed) : "");

  const handleConfirm = () => {
    const v = parseFloat(speed);
    const runSpeed = Number.isFinite(v) && v > 0 ? Math.min(1.5, Math.max(0.1, v)) : null;
    onUpdate(line.id, { direction, strict, runSpeed });
    onClose();
  };

  return (
    <div className="poi-edit-overlay" onClick={onClose}>
      <div className="poi-edit-panel" onClick={(e) => e.stopPropagation()}>
        <h3 className="poi-edit-panel__title">라인 편집</h3>

        <div className="poi-edit-panel__body">
          {/* From / To (read-only) */}
          <div className="poi-edit-panel__field">
            <label className="poi-edit-panel__label">시작점</label>
            <input
              className="poi-edit-panel__input poi-edit-panel__input--readonly"
              value={fromPoiName}
              readOnly
            />
          </div>

          <div className="poi-edit-panel__field">
            <label className="poi-edit-panel__label">끝점</label>
            <input
              className="poi-edit-panel__input poi-edit-panel__input--readonly"
              value={toPoiName}
              readOnly
            />
          </div>

          {/* Line Type (read-only) */}
          <div className="poi-edit-panel__field">
            <label className="poi-edit-panel__label">유형</label>
            <input
              className="poi-edit-panel__input poi-edit-panel__input--readonly"
              value={line.lineType === "curve" ? "곡선" : "직선"}
              readOnly
            />
          </div>

          {/* Direction */}
          <div className="poi-edit-panel__section">
            <span className="poi-edit-panel__section-title">방향</span>
            <div className="poi-edit-panel__radio-group">
              {directions.map((d) => (
                <label key={d.value} className="poi-edit-panel__radio">
                  <input
                    type="radio"
                    name="lineDirection"
                    value={d.value}
                    checked={direction === d.value}
                    onChange={() => setDirection(d.value)}
                  />
                  <span>{d.icon} {d.label}</span>
                </label>
              ))}
            </div>
          </div>

          {/* 로봇 주행 방식 (동기화 시 로봇 경로 선으로 전송) */}
          <div className="poi-edit-panel__section">
            <span className="poi-edit-panel__section-title">주행 방식</span>
            <div className="poi-edit-panel__radio-group">
              <label className="poi-edit-panel__radio">
                <input type="radio" name="lineStrict" checked={!strict} onChange={() => setStrict(false)} />
                <span>선 우선 (장애물 있으면 비켜 감)</span>
              </label>
              <label className="poi-edit-panel__radio">
                <input type="radio" name="lineStrict" checked={strict} onChange={() => setStrict(true)} />
                <span>선만 엄격히 (비켜 가지 않고 멈춤)</span>
              </label>
            </div>
          </div>

          <div className="poi-edit-panel__field">
            <label className="poi-edit-panel__label">속도 (m/s, 0.1~1.5 · 비우면 기본)</label>
            <input
              className="poi-edit-panel__input"
              type="number"
              step="0.1"
              min="0.1"
              max="1.5"
              placeholder="기본"
              value={speed}
              onChange={(e) => setSpeed(e.target.value)}
            />
          </div>
        </div>

        {/* Actions */}
        <div className="poi-edit-panel__actions">
          <button
            className="poi-edit-panel__btn poi-edit-panel__btn--delete"
            onClick={() => onDelete(line.id)}
          >
            삭제
          </button>
          <button
            className="poi-edit-panel__btn poi-edit-panel__btn--confirm"
            onClick={handleConfirm}
          >
            확인
          </button>
        </div>
      </div>
    </div>
  );
}
