"""POI 램프(경광등+부저) 설정 라우터

램프 목록은 DB(lamp_configs) 기준 — HeidiSQL 등에서 직접 행을 넣고 빼도 된다.
램프 서버(server/)가 새 보드(besa-lampN)를 발견하면 램프 N번 행을 자동 추가하고,
IP가 비어 있으면 발견된 IP로 채운다. 온라인 여부는 램프 서버 응답으로 판단.

엔드포인트:
  GET  /api/lamps                 — 등록된 램프 + 보드 온라인 상태 + 선택 가능한 포인트
  GET  /api/lamps/registry        — 램프 서버용 등록 목록 (보드 이름 + IP). 램프 서버가 10초마다 읽어 IP로 직접 접속
  PUT  /api/lamps/{lamp_no}       — 램프 설정 변경 (연결 포인트 / 보드 / IP / MAC / 채널 / 사용 여부)
  POST /api/lamps/{lamp_no}/test  — 램프 수동 켜기/끄기 (설치 확인용)
"""
import re
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.lamp import LampConfig
from app.models.map import MapPOI
from app.services import lamp_service

router = APIRouter(prefix="/api/lamps", tags=["POI 램프"])


class LampOut(BaseModel):
    lamp_no: int
    board_name: str
    ip_address: Optional[str] = None
    discovered_address: Optional[str] = Field(None, description="램프 서버가 실제로 발견한 IP (DB 값과 다르면 확인 필요)")
    mac_address: Optional[str] = None
    channel: int
    poi_id: Optional[int] = None
    poi_name: Optional[str] = None
    is_enabled: bool
    online: Optional[bool] = Field(None, description="보드 연결 여부 (램프 서버 응답 없으면 null)")
    board_error: Optional[str] = Field(None, description="램프 서버가 보드 연결을 끊은 이유 (예: IP가 다른 보드를 가리킴)")


class LampPOIOut(BaseModel):
    id: int
    name: str


class LampListOut(BaseModel):
    lamp_api_url: str
    lamp_server_online: bool
    lamps: list[LampOut]
    pois: list[LampPOIOut]


class LampUpdate(BaseModel):
    poi_id: Optional[int] = None
    board_name: Optional[str] = Field(None, min_length=1, max_length=50)
    ip_address: Optional[str] = Field(None, max_length=50)
    mac_address: Optional[str] = Field(None, max_length=17, description="AA:BB:CC:DD:EE:FF (- 구분도 허용, 빈 값 = 지움)")
    channel: Optional[int] = Field(None, ge=0, le=2, description="0 = 1·2번 동시")
    is_enabled: Optional[bool] = None


class LampTestIn(BaseModel):
    on: bool


class LampRegistryItem(BaseModel):
    lamp_no: int
    board_name: str
    ip_address: Optional[str] = None
    is_enabled: bool


def _get_lamp(db: Session, lamp_no: int) -> LampConfig:
    lamp = db.query(LampConfig).filter(LampConfig.lamp_no == lamp_no).first()
    if not lamp:
        raise HTTPException(404, f"램프 {lamp_no}번이 DB(lamp_configs)에 없습니다")
    return lamp


def _normalize_mac(value: Optional[str]) -> Optional[str]:
    """10-51-db-45-c7-94 / 1051DB45C794 → 10:51:DB:45:C7:94. 빈 값이면 None."""
    digits = re.sub(r"[^0-9A-Fa-f]", "", value or "")
    if not digits:
        return None
    if len(digits) != 12:
        raise HTTPException(400, f"MAC 주소 형식이 아닙니다: {value}")
    return ":".join(digits[i:i + 2] for i in range(0, 12, 2)).upper()


def _lamp_out(lamp: LampConfig, poi_names: dict[int, str], boards: Optional[dict]) -> LampOut:
    online = None
    board = (boards or {}).get(lamp.board_name, {})
    if boards is not None:
        online = bool(board.get("online"))
    return LampOut(
        lamp_no=lamp.lamp_no,
        board_name=lamp.board_name,
        ip_address=lamp.ip_address,
        discovered_address=board.get("address"),
        mac_address=lamp.mac_address,
        channel=lamp.channel,
        poi_id=lamp.poi_id,
        poi_name=poi_names.get(lamp.poi_id) if lamp.poi_id else None,
        is_enabled=bool(lamp.is_enabled),
        online=online,
        board_error=board.get("error"),
    )


def _poi_names(db: Session, ids: set[int]) -> dict[int, str]:
    if not ids:
        return {}
    return {p.id: p.name for p in db.query(MapPOI).filter(MapPOI.id.in_(ids)).all()}


@router.get("", response_model=LampListOut)
def list_lamps(db: Session = Depends(get_db)):
    from app.routers.dispatch import _current_area_active_pois

    boards = lamp_service.fetch_boards()
    if boards is not None:
        lamp_service.sync_discovered(db, lamp_service.present_boards(boards))
    lamps = db.query(LampConfig).order_by(LampConfig.lamp_no).all()

    # 선택지는 콘솔과 같은 '현재 맵의 작업 포인트'. 이미 연결된 포인트가 목록에 없으면(다른 맵 등) 이름만 보충
    pois = [LampPOIOut(id=p.id, name=p.name) for p in _current_area_active_pois(db)]
    names = {p.id: p.name for p in pois}
    names.update(_poi_names(db, {l.poi_id for l in lamps if l.poi_id and l.poi_id not in names}))
    return LampListOut(
        lamp_api_url=lamp_service.LAMP_API_URL,
        lamp_server_online=boards is not None,
        lamps=[_lamp_out(l, names, boards) for l in lamps],
        pois=pois,
    )


@router.get("/registry", response_model=list[LampRegistryItem])
def lamp_registry(db: Session = Depends(get_db)):
    """램프 서버가 읽어 가는 등록 목록 — DB에 넣은 램프가 램프 서버에 자동 반영되는 경로."""
    return [
        LampRegistryItem(lamp_no=l.lamp_no, board_name=l.board_name, ip_address=l.ip_address, is_enabled=bool(l.is_enabled))
        for l in db.query(LampConfig).order_by(LampConfig.lamp_no).all()
    ]


@router.put("/{lamp_no}", response_model=LampOut)
def update_lamp(lamp_no: int, body: LampUpdate, db: Session = Depends(get_db)):
    lamp = _get_lamp(db, lamp_no)
    fields = body.model_fields_set
    if "poi_id" in fields:
        if body.poi_id is not None and not db.query(MapPOI.id).filter(MapPOI.id == body.poi_id).first():
            raise HTTPException(404, f"포인트 {body.poi_id} 가 없습니다")
        lamp.poi_id = body.poi_id
    if "board_name" in fields and body.board_name:
        lamp.board_name = body.board_name.strip()
    if "ip_address" in fields:
        lamp.ip_address = (body.ip_address or "").strip() or None
    if "mac_address" in fields:
        lamp.mac_address = _normalize_mac(body.mac_address)
    if "channel" in fields and body.channel is not None:
        lamp.channel = body.channel
    if "is_enabled" in fields and body.is_enabled is not None:
        lamp.is_enabled = body.is_enabled
    db.commit()
    db.refresh(lamp)
    return _lamp_out(lamp, _poi_names(db, {lamp.poi_id} if lamp.poi_id else set()), lamp_service.fetch_boards())


@router.post("/{lamp_no}/test")
def test_lamp(lamp_no: int, body: LampTestIn, db: Session = Depends(get_db)):
    lamp = _get_lamp(db, lamp_no)
    result = lamp_service.set_relay(lamp.board_name, lamp.channel, body.on)
    if not result["ok"]:
        raise HTTPException(502, result["detail"])
    return {"lamp_no": lamp_no, "on": body.on, **result}
