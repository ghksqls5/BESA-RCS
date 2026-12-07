-- 경로 선(Virtual Track) 옵션: 엄격 추종 여부 + 주행 속도 (2026-12-03)
ALTER TABLE map_lines ADD COLUMN IF NOT EXISTS drive_strict TINYINT(1) NOT NULL DEFAULT 0 AFTER control_points;
ALTER TABLE map_lines ADD COLUMN IF NOT EXISTS run_speed FLOAT NULL AFTER drive_strict;
